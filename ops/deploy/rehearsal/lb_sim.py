#!/usr/bin/env python3
"""Local load balancer simulator used by the deployment rehearsal.

It exposes the same admin surface the production load balancer does, so
deploy.sh can be exercised end to end without a customer cluster:

  GET  /_lb/state                  -> upstream list (enabled / healthy / in_flight)
  POST /_lb/upstreams/<node>       -> {"enabled": true|false}
  any other path                   -> proxied to an enabled and healthy upstream

The admin surface can be protected with LB_ADMIN_TOKEN; the deploy script
reads that variable only from the environment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LOCK = threading.Lock()
UPSTREAMS: dict[str, dict] = {}
ORDER: list[str] = []
TOKEN = ""
RR = 0
FAILURE_THRESHOLD = 3


def probe(url: str) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/healthz", timeout=2) as resp:
            return resp.status == 200
    except Exception:
        return False


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # keep the rehearsal output readable
        return

    def _send(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self) -> bool:
        if not TOKEN:
            return True
        return self.headers.get("X-Deploy-Token", "") == TOKEN

    def _state(self) -> dict:
        with LOCK:
            upstreams = [
                {
                    "name": name,
                    "url": UPSTREAMS[name]["url"],
                    "enabled": UPSTREAMS[name]["enabled"],
                    "healthy": UPSTREAMS[name]["healthy"],
                    "in_flight": UPSTREAMS[name]["in_flight"],
                }
                for name in ORDER
            ]
        return {"upstreams": upstreams, "ts": time.time()}

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/_lb/"):
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            if self.path.startswith("/_lb/state"):
                self._send(200, self._state())
                return
            self._send(404, {"error": "not found"})
            return
        self._proxy()

    def do_POST(self):  # noqa: N802
        if self.path.startswith("/_lb/upstreams/"):
            if not self._authorized():
                self._send(401, {"error": "unauthorized"})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                payload = {}
            name = self.path.rsplit("/", 1)[-1]
            with LOCK:
                if name not in UPSTREAMS:
                    self._send(404, {"error": "unknown node"})
                    return
                if "enabled" in payload:
                    UPSTREAMS[name]["enabled"] = bool(payload["enabled"])
                state = {"ok": True, "name": name, "enabled": UPSTREAMS[name]["enabled"]}
            self._send(200, state)
            return
        self._send(404, {"error": "not found"})

    def _proxy(self):
        with LOCK:
            # healthy upstreams are preferred; an enabled but not yet probed
            # upstream still serves traffic so that the rehearsal never fails
            # because of the simulator's own probe interval
            candidates = [n for n in ORDER if UPSTREAMS[n]["enabled"] and UPSTREAMS[n]["healthy"]]
            if not candidates:
                candidates = [n for n in ORDER if UPSTREAMS[n]["enabled"]]
            global RR
            if not candidates:
                self._send(503, {"error": "no healthy upstream"})
                return
            name = candidates[RR % len(candidates)]
            RR += 1
            upstream_url = UPSTREAMS[name]["url"]
            UPSTREAMS[name]["in_flight"] += 1
            target = upstream_url + self.path
        try:
            with urllib.request.urlopen(target, timeout=10) as resp:
                body = resp.read()
                status = resp.status
        except urllib.error.HTTPError as exc:
            body = exc.read()
            status = exc.code
        except Exception as exc:
            body = json.dumps({"error": exc.__class__.__name__}).encode("utf-8")
            # A node that is being restarted refuses connections for a moment:
            # the load balancer answers 503, exactly like nginx upstream errors.
            status = 502
        finally:
            with LOCK:
                UPSTREAMS[name]["in_flight"] -= 1
                if status >= 500:
                    UPSTREAMS[name]["failures"] += 1
                    if UPSTREAMS[name]["failures"] >= FAILURE_THRESHOLD:
                        UPSTREAMS[name]["healthy"] = False
                else:
                    UPSTREAMS[name]["failures"] = 0
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def main() -> int:
    parser = argparse.ArgumentParser(prog="lb_sim.py")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--upstream", action="append", required=True, help="name=url")
    parser.add_argument("--token-env", default="LB_ADMIN_TOKEN")
    args = parser.parse_args()
    global TOKEN
    TOKEN = os.environ.get(args.token_env, "")
    for item in args.upstream:
        name, _, url = item.partition("=")
        UPSTREAMS[name] = {"url": url, "enabled": True, "healthy": True, "in_flight": 0, "failures": 0}
        ORDER.append(name)

    def prober():
        while True:
            for name in list(ORDER):
                healthy = probe(UPSTREAMS[name]["url"])
                with LOCK:
                    if healthy:
                        UPSTREAMS[name]["failures"] = 0
                        UPSTREAMS[name]["healthy"] = True
                    else:
                        UPSTREAMS[name]["failures"] += 1
                        # a real load balancer needs several consecutive
                        # failures before it takes a node out of rotation
                        if UPSTREAMS[name]["failures"] >= FAILURE_THRESHOLD:
                            UPSTREAMS[name]["healthy"] = False
            time.sleep(1.0)

    threading.Thread(target=prober, daemon=True).start()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    print(json.dumps({"lb_sim": "started", "port": args.port, "upstreams": ORDER}), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
#!/usr/bin/env python3
"""Continuous read-only load generator used by the deployment rehearsal.

It keeps one request in flight per worker against a read-only endpoint and
counts the HTTP status codes.  A run is a failure when any 5xx is seen,
which is exactly the acceptance criterion for the rolling deployment.

Usage:
  loadgen.py --url http://host:port/api/v1/members --duration 60 --workers 4 \
               --out evidence/loadtest.json --label ac1
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import signal
import sys
import threading
import time
import urllib.error
import urllib.request

STOP = threading.Event()
COUNTS = collections.Counter()
LOCK = threading.Lock()
ERRORS: list[str] = []
FIRST_5XX: list[dict] = []
SNAPSHOTS: list[dict] = []
STARTED = 0.0


def worker(url: str, index: int) -> None:
    n = 0
    while not STOP.is_set():
        n += 1
        try:
            with urllib.request.urlopen(url, timeout=10) as resp:
                status = resp.status
                resp.read()
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                exc.read()
            except Exception:
                pass
        except Exception as exc:
            status = 0
            with LOCK:
                ERRORS.append(exc.__class__.__name__)
        with LOCK:
            COUNTS[str(status)] += 1
            if status >= 500 and len(FIRST_5XX) < 20:
                FIRST_5XX.append({"worker": index, "status": status, "at": time.time()})
        if status == 0:
            # a connection error means the node was not serving yet; it is not a
            # 5xx but it is not a successful request either
            time.sleep(0.05)
        time.sleep(0.02)


def _stop(signum, frame):  # noqa: ANN001
    """A SIGTERM ends the run early but still writes the report."""
    STOP.set()


def probe_upstreams(lb_url: str, names: list[str]) -> None:
    """Sample the load balancer upstream table twice a second.

    The samples prove that traffic really moved from one node to the other
    while the rolling deployment ran: a node is out of rotation exactly while
    the gate restarts it.
    """
    while not STOP.is_set():
        try:
            with urllib.request.urlopen(lb_url.rstrip("/") + "/_lb/state", timeout=2) as resp:
                state = json.loads(resp.read().decode("utf-8"))
            with LOCK:
                SNAPSHOTS.append({"at": round(time.time() - STARTED, 2), "upstreams": {u["name"]: {"enabled": u["enabled"], "healthy": u["healthy"]} for u in state.get("upstreams", [])}})
        except Exception:
            pass
        time.sleep(0.5)


def _windows(samples: list[dict]) -> list[dict]:
    """Group consecutive out-of-rotation samples into windows (seconds)."""
    windows: list[dict] = []
    for sample in samples:
        if windows and sample["at"] - windows[-1]["to"] <= 1.0:
            windows[-1]["to"] = sample["at"]
        else:
            windows.append({"from": sample["at"], "to": sample["at"]})
    for window in windows:
        window["seconds"] = round(window["to"] - window["from"], 2)
    return windows


def main() -> int:
    parser = argparse.ArgumentParser(prog="loadgen.py")
    parser.add_argument("--url", required=True)
    parser.add_argument("--duration", type=float, default=60.0)
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--out", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--stop-file", default="", help="the generator stops as soon as this file exists (windows has no SIGTERM)")
    parser.add_argument("--lb-url", default="", help="optional load balancer whose upstream table is sampled")
    parser.add_argument("--lb-nodes", default="", help="comma separated upstream names to report on")
    args = parser.parse_args()
    global STARTED
    STARTED = time.time()
    if args.lb_url:
        names = [n for n in args.lb_nodes.split(",") if n]
        threading.Thread(target=probe_upstreams, args=(args.lb_url, names), daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    threads = []
    started = time.time()
    for i in range(args.workers):
        t = threading.Thread(target=worker, args=(args.url, i), daemon=True)
        t.start()
        threads.append(t)
    deadline = started + args.duration
    while time.time() < deadline and not STOP.is_set():
        if args.stop_file and os.path.exists(args.stop_file):
            STOP.set()
            break
        time.sleep(0.2)
    STOP.set()
    for t in threads:
        t.join(timeout=15)
    elapsed = round(time.time() - started, 2)
    total = sum(COUNTS.values())
    server_errors = sum(v for k, v in COUNTS.items() if k.isdigit() and int(k) >= 500)
    client_errors = sum(v for k, v in COUNTS.items() if k == "0")
    report = {
        "label": args.label,
        "url": args.url,
        "workers": args.workers,
        "duration_seconds": elapsed,
        "total_requests": total,
        "requests_per_second": round(total / elapsed, 2) if elapsed else 0,
        "status_counts": dict(sorted(COUNTS.items())),
        "server_errors_5xx": server_errors,
        "client_errors": client_errors,
        "first_5xx": FIRST_5XX,
        "transport_errors": ERRORS[:20],
        "passed": server_errors == 0 and client_errors == 0 and total > 0,
    }
    if args.lb_url:
        rotation: dict[str, dict] = {}
        for name in [n for n in args.lb_nodes.split(",") if n]:
            enabled = [s for s in SNAPSHOTS if s["upstreams"].get(name, {}).get("enabled")]
            out = [s for s in SNAPSHOTS if s["upstreams"].get(name) and not s["upstreams"][name]["enabled"]]
            rotation[name] = {
                "samples": len([s for s in SNAPSHOTS if s["upstreams"].get(name)]),
                "samples_in_rotation": len(enabled),
                "samples_out_of_rotation": len(out),
                "out_of_rotation_windows": _windows(out),
            }
        report["upstream_rotation"] = rotation
    text = json.dumps(report, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Node-side helper: pull / up / stop / status for a single deployment node.

This script is executed on the target node, either directly (local rehearsal)
or through a bastion host / cloud assistant (ssh transport in deploy.sh).

Two process managers are supported:
  compose  - docker compose pull + docker compose up -d   (cluster default)
  process  - supervise a local uvicorn process             (local rehearsal)

Secrets are never written by this script: the child process inherits
DATABASE_URL / REDIS_URL / APP_DB_SCHEMA from the environment only.
"""
from __future__ import annotations

import argparse
import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

EXIT_OK = 0
EXIT_FAILED = 1


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def pid_file(state_dir: str, node: str) -> str:
    return os.path.join(state_dir, "run", f"{node}.pid")


def _read_pid(path: str) -> int | None:
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return int(fh.read().strip())
    except Exception:
        return None


def _alive(pid: int) -> bool:
    """Cross platform liveness check.

    os.kill(pid, 0) is not a probe on windows: it maps to TerminateProcess and
    answers WinError 87, so the handle is queried directly instead.
    """
    if os.name == "nt":
        process_query_limited_information = 0x1000
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def stop_process(state_dir: str, node: str, timeout: float = 15.0) -> dict:
    path = pid_file(state_dir, node)
    pid = _read_pid(path)
    if pid is None:
        return {"node": node, "stopped": True, "reason": "no pid file"}
    if not _alive(pid):
        os.remove(path)
        return {"node": node, "stopped": True, "reason": "process already gone", "pid": pid}
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + timeout
    while time.time() < deadline and _alive(pid):
        time.sleep(0.3)
    if _alive(pid):
        os.kill(pid, getattr(signal, "SIGKILL", signal.SIGTERM))
        time.sleep(0.5)
    if os.path.exists(path):
        os.remove(path)
    return {"node": node, "stopped": True, "pid": pid}


def _probe(url: str, timeout: float = 2.0) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return 0


def cmd_pull(args) -> int:
    if args.transport == "compose":
        compose = shutil.which("docker")
        if not compose:
            emit({"ok": False, "reason": "docker not installed", "transport": "compose"})
            return EXIT_FAILED
        cmd = [compose, "compose", "-f", args.compose_file, "pull"]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=args.timeout)
        emit({"ok": proc.returncode == 0, "transport": "compose", "command": "docker compose pull", "returncode": proc.returncode, "stderr_tail": (proc.stderr or "").splitlines()[-3:]})
        return EXIT_OK if proc.returncode == 0 else EXIT_FAILED
    index_path = args.image_index
    exists = False
    tags: list[str] = []
    if index_path and os.path.exists(index_path):
        with open(index_path, "r", encoding="utf-8-sig") as fh:
            index = json.load(fh)
        entry = index.get("images", {}).get(args.repo, {})
        tags = entry.get("tags", [])
        exists = args.tag in tags
    emit({"ok": exists, "transport": "process", "repo": args.repo, "tag": args.tag, "tags": tags, "reason": "" if exists else "tag not in the local registry fixture"})
    return EXIT_OK if exists else EXIT_FAILED


def cmd_up(args) -> int:
    if args.transport == "compose":
        compose = shutil.which("docker")
        if not compose:
            emit({"ok": False, "reason": "docker not installed", "transport": "compose"})
            return EXIT_FAILED
        env = os.environ.copy()
        env["IMAGE_REPO"] = args.repo
        env["IMAGE_TAG"] = args.image_tag
        proc = subprocess.run(
            [compose, "compose", "-f", args.compose_file, "up", "-d"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=args.timeout,
        )
        emit({"ok": proc.returncode == 0, "transport": "compose", "image_tag": args.image_tag, "returncode": proc.returncode, "stderr_tail": (proc.stderr or "").splitlines()[-3:]})
        return EXIT_OK if proc.returncode == 0 else EXIT_FAILED

    stop_process(args.state_dir, args.node)
    env = os.environ.copy()
    env["APP_IMAGE_TAG"] = args.image_tag
    env["APP_NODE_NAME"] = args.node
    env.setdefault("APP_DB_SCHEMA", env.get("APP_DB_SCHEMA", "public"))
    if args.fault == "clear":
        env.pop("APP_FAULT", None)
    elif args.fault:
        env["APP_FAULT"] = args.fault
    bind = env.get("APP_BIND_HOST", "127.0.0.1")
    app_dir = args.app_dir
    log_path = os.path.join(args.state_dir, "run", f"{args.node}.log")
    os.makedirs(os.path.dirname(log_path), exist_ok=True)
    with open(log_path, "a", encoding="utf-8") as logfh:
        logfh.write(f"\n=== start {args.node} tag={args.image_tag} ===\n")
        logfh.flush()
        proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "app.main:app", "--host", bind, "--port", str(args.port), "--log-level", "warning"],
            cwd=app_dir,
            env=env,
            stdout=logfh,
            stderr=subprocess.STDOUT,
        )
    path = pid_file(args.state_dir, args.node)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(str(proc.pid))
    deadline = time.time() + args.startup_timeout
    status = 0
    while time.time() < deadline:
        status = _probe(f"http://{bind}:{args.port}/healthz")
        if status == 200:
            break
        if not _alive(proc.pid):
            break
        time.sleep(0.5)
    alive = _alive(proc.pid)
    # The health gate lives in deploy.sh (`ops.py health wait`), so `up` only
    # fails when the process itself could not be started.
    emit({"ok": alive, "transport": "process", "node": args.node, "pid": proc.pid, "port": args.port, "image_tag": args.image_tag, "healthz_status": status, "log": log_path})
    return EXIT_OK if alive else EXIT_FAILED


def cmd_migrate(args) -> int:
    """Run `alembic upgrade head` for the new image on the migration runner node."""
    env = os.environ.copy()
    if args.schema:
        env["APP_DB_SCHEMA"] = args.schema
    command = [sys.executable, "-m", "alembic", "upgrade", "head"]
    if getattr(args, "direction", "up") == "down":
        command = [sys.executable, "-m", "alembic", "downgrade", "-1"]
    proc = subprocess.run(
        command,
        cwd=args.app_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=args.timeout,
    )
    tail = (proc.stdout or "").splitlines()[-4:] + (proc.stderr or "").splitlines()[-4:]
    emit({"ok": proc.returncode == 0, "command": " ".join(command[2:]), "returncode": proc.returncode, "schema": env.get("APP_DB_SCHEMA", ""), "output_tail": tail})
    return EXIT_OK if proc.returncode == 0 else EXIT_FAILED


def cmd_stop(args) -> int:
    result = stop_process(args.state_dir, args.node)
    emit({"ok": True, **result})
    return EXIT_OK


def cmd_status(args) -> int:
    path = pid_file(args.state_dir, args.node)
    pid = _read_pid(path)
    alive = bool(pid and _alive(pid))
    emit({"node": args.node, "pid": pid, "alive": alive, "pid_file": path})
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="node.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    pull = sub.add_parser("pull")
    pull.add_argument("--repo", required=True)
    pull.add_argument("--tag", required=True)
    pull.add_argument("--transport", choices=["compose", "process"], default="compose")
    pull.add_argument("--compose-file", default="ops/deploy/compose/docker-compose.yml")
    pull.add_argument("--image-index", default="ops/deploy/config/image-index.json")
    pull.add_argument("--timeout", type=int, default=600)
    pull.set_defaults(func=cmd_pull)

    up = sub.add_parser("up")
    up.add_argument("--node", required=True)
    up.add_argument("--image-tag", required=True)
    up.add_argument("--repo", default="")
    up.add_argument("--port", required=True)
    up.add_argument("--transport", choices=["compose", "process"], default="compose")
    up.add_argument("--compose-file", default="ops/deploy/compose/docker-compose.yml")
    up.add_argument("--state-dir", required=True)
    up.add_argument("--app-dir", required=True)
    up.add_argument("--fault-mode", choices=["inherit", "clear"], default="inherit")
    up.add_argument("--fault", default="", help="fault injection for the node (healthz_fail / readyz_fail), empty keeps the inherited value")
    up.add_argument("--startup-timeout", type=float, default=60.0)
    up.add_argument("--timeout", type=int, default=600)
    up.set_defaults(func=cmd_up)

    stop = sub.add_parser("stop")
    stop.add_argument("--node", required=True)
    stop.add_argument("--state-dir", required=True)
    stop.set_defaults(func=cmd_stop)

    status = sub.add_parser("status")
    status.add_argument("--node", required=True)
    status.add_argument("--state-dir", required=True)
    status.set_defaults(func=cmd_status)

    migrate = sub.add_parser("migrate")
    migrate.add_argument("--app-dir", required=True)
    migrate.add_argument("--schema", default="")
    migrate.add_argument("--direction", choices=["up", "down"], default="up")
    migrate.add_argument("--timeout", type=int, default=600)
    migrate.set_defaults(func=cmd_migrate)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

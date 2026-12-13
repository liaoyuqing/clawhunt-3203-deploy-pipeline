#!/usr/bin/env python3
"""Deterministic helper CLI for the deploy gate.

Every subcommand is a small, testable unit that deploy.sh / rollback.sh call in
order.  Output is JSON on stdout, human diagnostics on stderr, and exit codes are
documented in ops/deploy/README.md.  No secret is ever printed: database URLs are
shown through mask_dsn() only.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

EXIT_OK = 0
EXIT_LOCK_HELD = 3
EXIT_IMAGE_MISSING = 4
EXIT_BACKUP_FAILED = 5
EXIT_MIGRATION_GUARD = 6
EXIT_HEALTH_FAILED = 7
EXIT_SMOKE_FAILED = 8
EXIT_CONFIG = 2


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def mask_dsn(url: str) -> str:
    """Never let a real DSN reach a log line."""
    if "://" not in url:
        return "***"
    scheme = url.split("://", 1)[0]
    return f"{scheme}://***@***:5433/***"


def normalize_dsn(url: str) -> str:
    """Percent-encode the characters of the userinfo part of a DSN.

    A password such as ``Pg#word`` breaks a libpq URI, because ``#`` ends the
    authority section.  Encoding only the userinfo keeps the rest of the URL
    untouched and lets an operator paste a password verbatim.
    """
    if "://" not in url or "@" not in url:
        return url
    scheme, rest = url.split("://", 1)
    authority, _, tail = rest.partition("/")
    if "@" not in authority:
        return url
    userinfo, _, host = authority.rpartition("@")
    safe = "".join(char if (char.isalnum() or char in "-._~!$&'()*+,;=:") else f"%{ord(char):02X}" for char in userinfo)
    path = "/" + tail if (tail or rest.endswith("/")) else ""
    return f"{scheme}://{safe}@{host}{path}"


def read_json(path: str) -> dict:
    with open(path, "r", encoding="utf-8-sig") as fh:
        return json.load(fh)


_PLACEHOLDER = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def expand_env(value):
    """Expand ${VAR} / ${VAR:-default} placeholders from the process environment.

    Target files keep placeholders instead of real hosts or credentials, so one
    file can be rendered for a local rehearsal or for a customer cluster
    without editing anything by hand.
    """
    if isinstance(value, str):
        def repl(match):
            name = match.group(1)
            default = match.group(2)
            if name in os.environ:
                return os.environ[name]
            if default is not None:
                return default
            return ""
        return _PLACEHOLDER.sub(repl, value)
    if isinstance(value, dict):
        return {key: expand_env(item) for key, item in value.items()}
    if isinstance(value, list):
        return [expand_env(item) for item in value]
    return value


# --------------------------------------------------------------------------- lock


def _redis(args):
    import redis

    return redis.Redis.from_url(args.redis_url, socket_connect_timeout=5, socket_timeout=5, decode_responses=True)


def cmd_lock(args) -> int:
    client = _redis(args)
    key = f"deploy:lock:{args.env}"
    if args.lock_cmd == "acquire":
        holder = {
            "holder": args.holder,
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": now_iso(),
            "deploy_id": args.deploy_id,
            "image_tag": args.image_tag,
            "ttl_seconds": args.ttl,
        }
        acquired = client.set(key, json.dumps(holder), nx=True, px=args.ttl * 1000)
        if not acquired:
            current_raw = client.get(key)
            try:
                current = json.loads(current_raw) if current_raw else {}
            except json.JSONDecodeError:
                current = {"holder": current_raw}
            emit({"acquired": False, "key": key, "holder": current})
            return EXIT_LOCK_HELD
        emit({"acquired": True, "key": key, "holder": holder, "ttl_seconds": args.ttl})
        return EXIT_OK
    if args.lock_cmd == "release":
        raw = client.get(key)
        if not raw:
            emit({"released": True, "reason": "lock already absent"})
            return EXIT_OK
        current = json.loads(raw)
        if current.get("holder") != args.holder:
            emit({"released": False, "reason": "lock owned by another holder", "holder": current})
            return EXIT_LOCK_HELD
        # A deployment may reuse the same actor account, so the holder name alone
        # is not proof of ownership: the caller can require its own deploy id too.
        if args.deploy_id and current.get("deploy_id") != args.deploy_id:
            emit({"released": False, "reason": "lock owned by another deployment", "holder": current})
            return EXIT_LOCK_HELD
        client.delete(key)
        emit({"released": True})
        return EXIT_OK
    raw = client.get(key)
    ttl = client.pttl(key)
    emit({"held": bool(raw), "holder": json.loads(raw) if raw else None, "ttl_ms": ttl})
    return EXIT_OK


# -------------------------------------------------------------------------- state

STATE_KEYS = (
    "env",
    "deploy_id",
    "previous_tag",
    "current_tag",
    "alembic_revision",
    "migration_reversible",
    "actor",
    "started_at",
    "updated_at",
    "result",
)


def cmd_state(args) -> int:
    if args.state_cmd == "show":
        path = os.path.join(args.dir, f"{args.env}.json")
        if not os.path.exists(path):
            emit({"missing": True, "path": path})
            return EXIT_OK
        emit(expand_env(read_json(path)))
        return EXIT_OK
    path = os.path.join(args.dir, f"{args.env}.json")
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    existing = read_json(path) if os.path.exists(path) else {}
    doc = dict(existing)
    doc["env"] = args.env
    doc["deploy_id"] = args.deploy_id
    doc["previous_tag"] = args.previous_tag
    doc["current_tag"] = args.current_tag
    doc["alembic_revision"] = args.alembic_revision
    doc["migration_reversible"] = str(args.migration_reversible).lower() == "true"
    doc["actor"] = args.actor
    if args.result:
        doc["result"] = args.result
    else:
        # a new deployment starts over: the result of the previous run must not
        # survive into the record of the deployment that is in progress
        doc["result"] = "in_progress"
    doc.setdefault("started_at", args.started_at or now_iso())
    if args.started_at:
        doc["started_at"] = args.started_at
    doc["updated_at"] = now_iso()
    if args.finished_at:
        doc["finished_at"] = args.finished_at
    if doc["result"] == "in_progress":
        # the record of a run that is still going must not carry the finish time
        # of the run before it
        doc.pop("finished_at", None)
    if args.rollback_tag is not None:
        doc["rollback_tag"] = args.rollback_tag or None
    if args.backup_ref:
        doc["backup"] = {"ref": args.backup_ref, "method": args.backup_method or "unknown"}
    if args.lock_ttl:
        doc["lock"] = {"holder": args.holder, "ttl_seconds": args.lock_ttl}
    missing = [k for k in STATE_KEYS if k not in doc]
    if missing:
        print("state document missing keys: " + ",".join(missing), file=sys.stderr)
        return EXIT_CONFIG
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    os.replace(tmp, path)
    emit({"written": path, "state": doc})
    return EXIT_OK


# -------------------------------------------------------------------------- image


def cmd_image(args) -> int:
    ref = f"{args.repo}:{args.tag}"
    if args.mode == "fixture":
        index = read_json(args.index)
        tags = index.get("images", {}).get(args.repo, {}).get("tags", [])
        exists = args.tag in tags
        emit({"exists": exists, "ref": ref, "source": "fixture", "index": args.index, "tags": tags})
        return EXIT_OK if exists else EXIT_IMAGE_MISSING
    proc = subprocess.run(
        ["docker", "manifest", "inspect", ref],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=args.timeout,
    )
    emit(
        {
            "exists": proc.returncode == 0,
            "ref": ref,
            "source": "docker-manifest",
            "stderr_tail": (proc.stderr or "").strip().splitlines()[-1:],
        }
    )
    return EXIT_OK if proc.returncode == 0 else EXIT_IMAGE_MISSING


# ---------------------------------------------------------------------- migration

DROP_PATTERN = re.compile(r"op\.(drop_column|drop_table|drop_index|drop_constraint|drop_schema)\b")
RISKY_ALTER = re.compile(r"op\.alter_column\([^)]*(type_=|nullable=)")
RAW_DDL_DROP = re.compile(r"(?i)\b(alter\s+table\s+\S+\s+drop|drop\s+(column|table|index))")


def _parse_script(path: str) -> dict:
    text = open(path, "r", encoding="utf-8").read()
    rev = re.search(r"^revision\s*=\s*[\"']([^\"']+)[\"']", text, re.M)
    down = re.search(r"^down_revision\s*=\s*(?:[\"']([^\"']+)[\"']|None)", text, re.M)
    up_body = ""
    down_body = ""
    m = re.search(r"def upgrade\(\)[^:]*:\n(.*?)(?=\ndef |\Z)", text, re.S)
    if m:
        up_body = m.group(1)
    m = re.search(r"def downgrade\(\)[^:]*:\n(.*?)(?=\ndef |\Z)", text, re.S)
    if m:
        down_body = m.group(1)
    return {
        "file": os.path.basename(path),
        "revision": rev.group(1) if rev else None,
        "down_revision": down.group(1) if down else None,
        "upgrade": up_body,
        "downgrade": down_body,
    }


def _pending_chain(scripts: dict, from_rev: str, to_rev: str) -> list[dict]:
    if not to_rev or to_rev not in scripts:
        return []
    chain: list[dict] = []
    cursor = to_rev
    seen: set[str] = set()
    while cursor and cursor != (from_rev or ""):
        if cursor in seen or cursor not in scripts:
            break
        seen.add(cursor)
        script = scripts[cursor]
        chain.append(script)
        cursor = script["down_revision"]
    return list(reversed(chain))


def cmd_migration(args) -> int:
    scripts: dict[str, dict] = {}
    for name in sorted(os.listdir(args.dir)):
        if not name.endswith(".py") or name.startswith("_"):
            continue
        script = _parse_script(os.path.join(args.dir, name))
        if script["revision"]:
            scripts[script["revision"]] = script
    pending = _pending_chain(scripts, args.from_rev or "", args.to_rev)
    violations = []
    for script in pending:
        for line_no, line in enumerate(script["upgrade"].splitlines(), 1):
            if DROP_PATTERN.search(line) or RAW_DDL_DROP.search(line):
                violations.append({"revision": script["revision"], "rule": "add-only", "line": line_no, "text": line.strip()})
            if RISKY_ALTER.search(line):
                violations.append({"revision": script["revision"], "rule": "safe-alter", "line": line_no, "text": line.strip()})
    reversible = all(script["downgrade"].strip() not in ("", "pass") for script in pending) if pending else True
    emit(
        {
            "from_rev": args.from_rev or None,
            "to_rev": args.to_rev,
            "pending": [s["revision"] for s in pending],
            "files": [s["file"] for s in pending],
            "add_only": not violations,
            "reversible": reversible,
            "violations": violations,
        }
    )
    return EXIT_MIGRATION_GUARD if violations else EXIT_OK


# ----------------------------------------------------------------------------- db


def _pg(args):
    import psycopg

    url = normalize_dsn(args.url.replace("postgresql+psycopg://", "postgresql://"))
    return psycopg.connect(url, connect_timeout=15)


def cmd_db(args) -> int:
    if args.db_cmd == "dsn":
        emit({"dsn": mask_dsn(args.url)})
        return EXIT_OK
    with _pg(args) as conn:
        row = conn.execute(
            "select table_name from information_schema.tables where table_schema = %s and table_name = 'alembic_version'",
            (args.schema,),
        ).fetchone()
        if not row:
            emit({"revision": None, "schema": args.schema})
            return EXIT_OK
        rev = conn.execute(f'select version_num from "{args.schema}".alembic_version').fetchone()
        emit({"revision": rev[0] if rev else None, "schema": args.schema})
    return EXIT_OK


# ------------------------------------------------------------------------- backup


def cmd_backup(args) -> int:
    if args.method == "pg-dump":
        binary = shutil.which(args.pg_dump_bin or "pg_dump")
        if not binary:
            print("pg_dump not found; use --method schema-snapshot", file=sys.stderr)
            return EXIT_BACKUP_FAILED
        os.makedirs(args.out_dir, exist_ok=True)
        stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        target = os.path.join(args.out_dir, f"backup-{args.env}-{stamp}.dump")
        url = normalize_dsn(args.url.replace("postgresql+psycopg://", "postgresql://"))
        proc = subprocess.run(
            [binary, "--format=custom", "--no-owner", "--schema", args.schema, "--file", target, url],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        emit({"method": "pg-dump", "ref": target, "ok": proc.returncode == 0, "stderr_tail": (proc.stderr or "").splitlines()[-2:]})
        return EXIT_OK if proc.returncode == 0 else EXIT_BACKUP_FAILED
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_schema = f"dg_bk_{args.env}_{stamp}".lower()[:63]
    os.makedirs(args.out_dir, exist_ok=True)
    manifest_path = os.path.join(args.out_dir, f"backup-{args.env}-{stamp}.json")
    tables: dict[str, int] = {}
    with _pg(args) as conn:
        conn.autocommit = True
        conn.execute(f'CREATE SCHEMA "{backup_schema}"')
        rows = conn.execute(
            "select table_name from information_schema.tables where table_schema = %s and table_type = 'BASE TABLE' order by table_name",
            (args.schema,),
        ).fetchall()
        for (table,) in rows:
            conn.execute(f'CREATE TABLE "{backup_schema}"."{table}" AS SELECT * FROM "{args.schema}"."{table}"')
            count = conn.execute(f'SELECT count(*) FROM "{backup_schema}"."{table}"').fetchone()[0]
            tables[table] = count
        verified = 0
        for table, expected in tables.items():
            actual = conn.execute(f'SELECT count(*) FROM "{args.schema}"."{table}"').fetchone()[0]
            if actual == expected:
                verified += 1
        manifest = {
            "env": args.env,
            "method": "schema-snapshot",
            "source_schema": args.schema,
            "backup_schema": backup_schema,
            "created_at": now_iso(),
            "tables": tables,
            "verified_tables": verified,
            "total_tables": len(tables),
        }
        with open(manifest_path, "w", encoding="utf-8") as fh:
            json.dump(manifest, fh, ensure_ascii=False, indent=2)
    emit({"ok": verified == len(tables), "method": "schema-snapshot", "ref": backup_schema, "manifest": manifest_path, "tables": tables, "verified_tables": verified})
    return EXIT_OK if verified == len(tables) else EXIT_BACKUP_FAILED


# ------------------------------------------------------------------------- health


def _get(url: str, timeout: float = 5.0) -> tuple[int, int]:
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read()
            return resp.status, len(body)
    except urllib.error.HTTPError as exc:
        return exc.code, 0
    except Exception:
        return 0, 0


def cmd_health(args) -> int:
    urls = [u for u in args.urls.split(",") if u]
    paths = [p for p in args.paths.split(",") if p]
    deadline = time.time() + args.timeout
    result = {"ok": False, "consecutive": args.consecutive, "interval_seconds": args.interval, "targets": []}
    for base in urls:
        streak = 0
        attempts = 0
        last = {}
        started = time.time()
        while time.time() < deadline:
            attempts += 1
            last = {path: _get(base + path)[0] for path in paths}
            if all(code == 200 for code in last.values()):
                streak += 1
            else:
                streak = 0
            if streak >= args.consecutive:
                break
            time.sleep(args.interval)
        ok = streak >= args.consecutive
        result["targets"].append({"url": base, "ok": ok, "attempts": attempts, "streak": streak, "last_status": last, "seconds": round(time.time() - started, 1)})
        if not ok:
            result["failed_url"] = base
            emit(result)
            return EXIT_HEALTH_FAILED
    result["ok"] = True
    emit(result)
    return EXIT_OK


# --------------------------------------------------------------------------- smoke


def cmd_smoke(args) -> int:
    config = read_json(args.config)
    endpoints = config.get("endpoints", [])
    problems = []
    if len(endpoints) != 5:
        problems.append(f"smoke config must list exactly 5 endpoints, got {len(endpoints)}")
    for item in endpoints:
        if str(item.get("method", "GET")).upper() not in ("GET", "HEAD"):
            problems.append(f"endpoint {item.get('name')} is not read-only")
        if not str(item.get("path", "")).startswith("/"):
            problems.append(f"endpoint {item.get('name')} path must start with /")
    if problems:
        emit({"ok": False, "config_errors": problems})
        return EXIT_CONFIG
    results = []
    for item in endpoints:
        url = args.base_url.rstrip("/") + item["path"]
        attempts = 0
        status, size = 0, 0
        while attempts <= args.retries:
            attempts += 1
            status, size = _get(url, timeout=args.timeout)
            if 200 <= status < 300:
                break
            time.sleep(args.retry_interval)
        results.append({"name": item["name"], "path": item["path"], "method": item.get("method", "GET"), "status": status, "ok": 200 <= status < 300, "attempts": attempts, "bytes": size})
    failed = [r for r in results if not r["ok"]]
    emit({"ok": not failed, "base_url": args.base_url, "endpoints": results, "failures": failed})
    return EXIT_OK if not failed else EXIT_SMOKE_FAILED


# ------------------------------------------------------------------------------ lb


def _admin(url: str, path: str, payload: dict | None = None, token: str | None = None):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url.rstrip("/") + path, data=data, method="POST" if data else "GET")
    req.add_header("Content-Type", "application/json")
    if token:
        req.add_header("X-Deploy-Token", token)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"lb admin error: HTTP {exc.code}")
    except Exception as exc:
        raise SystemExit(f"lb admin unreachable: {exc.__class__.__name__}")


def _token(args):
    return os.getenv(args.token_env) if args.token_env else None


def cmd_lb(args) -> int:
    token = _token(args)
    if args.lb_cmd == "state":
        emit(_admin(args.url, "/_lb/state", token=token))
        return EXIT_OK
    if args.lb_cmd == "set":
        emit(_admin(args.url, f"/_lb/upstreams/{args.node}", {"enabled": args.enabled == "true"}, token=token))
        return EXIT_OK
    if args.lb_cmd == "require-healthy":
        state = _admin(args.url, "/_lb/state", token=token)
        unhealthy = [u["name"] for u in state.get("upstreams", []) if not u.get("healthy")]
        emit({"ok": not unhealthy, "unhealthy": unhealthy, "upstreams": state.get("upstreams", [])})
        return EXIT_OK if not unhealthy else EXIT_HEALTH_FAILED
    # drain
    _admin(args.url, f"/_lb/upstreams/{args.node}", {"enabled": False}, token=token)
    started = time.time()
    time.sleep(args.drain_seconds)
    in_flight = None
    while time.time() - started < args.drain_seconds + args.max_wait:
        state = _admin(args.url, "/_lb/state", token=token)
        node = next((u for u in state.get("upstreams", []) if u["name"] == args.node), None)
        if node is None:
            emit({"ok": False, "reason": "unknown node", "node": args.node})
            return EXIT_CONFIG
        in_flight = node.get("in_flight", 0)
        if in_flight == 0:
            emit({"ok": True, "node": args.node, "drained": True, "drain_seconds": args.drain_seconds, "in_flight": 0, "waited_seconds": round(time.time() - started, 1)})
            return EXIT_OK
        time.sleep(1)
    emit({"ok": False, "node": args.node, "drained": False, "in_flight": in_flight, "waited_seconds": round(time.time() - started, 1)})
    return EXIT_HEALTH_FAILED


# -------------------------------------------------------------------------- notify


def cmd_notify(args) -> int:
    payload = {
        "env": args.env,
        "image_tag": args.tag,
        "result": args.result,
        "duration_seconds": args.duration,
    }
    if args.webhook_url:
        req = urllib.request.Request(args.webhook_url, data=json.dumps(payload).encode("utf-8"), method="POST")
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                status = resp.status
        except Exception as exc:
            emit({"sent": False, "payload": payload, "error": exc.__class__.__name__})
            return EXIT_OK
        emit({"sent": True, "status": status, "payload": payload})
        return EXIT_OK
    emit({"sent": False, "reason": "no webhook configured", "payload": payload})
    return EXIT_OK


# -------------------------------------------------------------------------- config


def _shell_quote(value: str) -> str:
    return "'" + str(value).replace("'", "'\\''") + "'"


def cmd_config(args) -> int:
    target_file = os.path.join(args.dir, "targets", f"{args.env}.json")
    config = expand_env(read_json(target_file))
    lines = []
    def put(name: str, value: str) -> None:
        # An environment variable that is already set always wins, so the same
        # target file can drive a cluster deployment and a local rehearsal.
        if name in os.environ:
            lines.append(f"# {name} is provided by the environment")
            return
        lines.append(f"{name}={_shell_quote(value)}")

    put("TARGET_ENV", config["env"])
    put("LB_BASE_URL", config["lb"]["base_url"])
    put("LB_TOKEN_ENV", config["lb"].get("admin_token_env", ""))
    put("IMAGE_REPO", config["image"]["repository"])
    put("REGISTRY_MODE", config["image"]["registry_mode"])
    put("FIXTURE_INDEX", config["image"].get("fixture_index", ""))
    nodes = config["nodes"]
    names = []
    for node in nodes:
        key = node["name"].replace("-", "_")
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key):
            print(f"invalid node name: {node['name']}", file=sys.stderr)
            return EXIT_CONFIG
        names.append(key)
        put(f"NODE_{key}_NAME", node["name"])
        put(f"NODE_{key}_URL", node["url"])
        put(f"NODE_{key}_TRANSPORT", node.get("transport", "local"))
        put(f"NODE_{key}_ACCESS", node.get("access", "local"))
        put(f"NODE_{key}_PORT", node.get("port", ""))
        put(f"NODE_{key}_SSH_TARGET", node.get("ssh_target", ""))
        put(f"NODE_{key}_APP_DIR", node.get("app_dir", ""))
        # Fault injection is caller supplied, never part of a target file. The
        # upper-case spelling is what an operator exports, the lower-case one is
        # what deploy.sh expands (NODE_<key>_FAULT), so accept both and always
        # emit the lower-case name the shell script actually reads.
        fault_value = os.environ.get(f"NODE_{key.upper()}_FAULT") or os.environ.get(f"NODE_{key}_FAULT") or ""
        lines.append(f"NODE_{key}_FAULT={_shell_quote(fault_value)}")
    put("NODES", " ".join(names))
    migration = config["migration"]
    put("DRAIN_SECONDS", migration["drain_seconds"])
    put("HEALTH_PATHS", ",".join(migration["health_paths"]))
    put("HEALTH_CONSECUTIVE", migration["health_consecutive"])
    put("HEALTH_INTERVAL", migration["health_interval_seconds"])
    put("HEALTH_TIMEOUT", migration["health_timeout_seconds"])
    runner_name = migration.get("runner") or nodes[0]["name"]
    runner_key = runner_name.replace("-", "_")
    put("MIGRATION_RUNNER", runner_key)
    put("SMOKE_CONFIG", config["smoke"]["config"])
    put("SMOKE_RETRIES", config["smoke"]["retries"])
    put("NOTIFY_WEBHOOK_ENV", config.get("notify", {}).get("webhook_env", ""))
    print("\n".join(lines))
    return EXIT_OK


# ---------------------------------------------------------------------------- main


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ops.py")
    sub = parser.add_subparsers(dest="group", required=True)

    lock = sub.add_parser("lock")
    lock_sub = lock.add_subparsers(dest="lock_cmd", required=True)
    for name in ("acquire", "release", "show"):
        p = lock_sub.add_parser(name)
        p.add_argument("--env", required=True)
        p.add_argument("--redis-url", required=True)
        if name != "show":
            p.add_argument("--holder", required=True)
            # optional ownership proof for release (and metadata for acquire)
            p.add_argument("--deploy-id", default="")
        if name == "acquire":
            p.add_argument("--ttl", type=int, default=1800)
            p.add_argument("--image-tag", default="")
    lock.set_defaults(func=cmd_lock)

    state = sub.add_parser("state")
    state_sub = state.add_subparsers(dest="state_cmd", required=True)
    show = state_sub.add_parser("show")
    show.add_argument("--dir", required=True)
    show.add_argument("--env", required=True)
    show.set_defaults(func=cmd_state)
    write = state_sub.add_parser("write")
    write.add_argument("--dir", required=True)
    write.add_argument("--env", required=True)
    write.add_argument("--deploy-id", required=True)
    write.add_argument("--previous-tag", default="")
    write.add_argument("--current-tag", default="")
    write.add_argument("--alembic-revision", default="")
    write.add_argument("--migration-reversible", default="false")
    write.add_argument("--actor", default="")
    write.add_argument("--result", default="")
    write.add_argument("--started-at", default="")
    write.add_argument("--finished-at", default="")
    write.add_argument("--rollback-tag", default="")
    write.add_argument("--backup-ref", default="")
    write.add_argument("--backup-method", default="")
    write.add_argument("--holder", default="")
    write.add_argument("--lock-ttl", type=int, default=0)
    write.set_defaults(func=cmd_state)

    image = sub.add_parser("image")
    image_sub = image.add_subparsers(dest="image_cmd", required=True)
    check = image_sub.add_parser("check")
    check.add_argument("--mode", choices=["fixture", "docker"], required=True)
    check.add_argument("--repo", required=True)
    check.add_argument("--tag", required=True)
    check.add_argument("--index", default="")
    check.add_argument("--timeout", type=int, default=120)
    check.set_defaults(func=cmd_image)

    migration = sub.add_parser("migration")
    migration_sub = migration.add_subparsers(dest="migration_cmd", required=True)
    mcheck = migration_sub.add_parser("check")
    mcheck.add_argument("--dir", required=True)
    mcheck.add_argument("--from-rev", default="")
    mcheck.add_argument("--to-rev", required=True)
    mcheck.set_defaults(func=cmd_migration)

    db = sub.add_parser("db")
    db_sub = db.add_subparsers(dest="db_cmd", required=True)
    for name in ("revision", "dsn"):
        p = db_sub.add_parser(name)
        p.add_argument("--url", required=True)
        if name == "revision":
            p.add_argument("--schema", required=True)
    db.set_defaults(func=cmd_db)

    backup = sub.add_parser("backup")
    backup_sub = backup.add_subparsers(dest="backup_cmd", required=True)
    snap = backup_sub.add_parser("snapshot")
    snap.add_argument("--url", required=True)
    snap.add_argument("--schema", required=True)
    snap.add_argument("--env", required=True)
    snap.add_argument("--out-dir", required=True)
    snap.add_argument("--method", choices=["schema-snapshot", "pg-dump"], default="schema-snapshot")
    snap.add_argument("--pg-dump-bin", default="pg_dump")
    snap.set_defaults(func=cmd_backup)

    health = sub.add_parser("health")
    health_sub = health.add_subparsers(dest="health_cmd", required=True)
    wait = health_sub.add_parser("wait")
    wait.add_argument("--urls", required=True)
    wait.add_argument("--paths", default="/healthz,/readyz")
    wait.add_argument("--consecutive", type=int, default=3)
    wait.add_argument("--interval", type=float, default=2.0)
    wait.add_argument("--timeout", type=float, default=90.0)
    wait.set_defaults(func=cmd_health)

    smoke = sub.add_parser("smoke")
    smoke_sub = smoke.add_subparsers(dest="smoke_cmd", required=True)
    run = smoke_sub.add_parser("run")
    run.add_argument("--base-url", required=True)
    run.add_argument("--config", required=True)
    run.add_argument("--retries", type=int, default=2)
    run.add_argument("--retry-interval", type=float, default=2.0)
    run.add_argument("--timeout", type=float, default=5.0)
    run.set_defaults(func=cmd_smoke)

    lb = sub.add_parser("lb")
    lb_sub = lb.add_subparsers(dest="lb_cmd", required=True)
    for name in ("state", "require-healthy"):
        p = lb_sub.add_parser(name)
        p.add_argument("--url", required=True)
        p.add_argument("--token-env", default="")
    setp = lb_sub.add_parser("set")
    setp.add_argument("--url", required=True)
    setp.add_argument("--node", required=True)
    setp.add_argument("--enabled", choices=["true", "false"], required=True)
    setp.add_argument("--token-env", default="")
    drain = lb_sub.add_parser("drain")
    drain.add_argument("--url", required=True)
    drain.add_argument("--node", required=True)
    drain.add_argument("--drain-seconds", type=float, default=30.0)
    drain.add_argument("--max-wait", type=float, default=15.0)
    drain.add_argument("--token-env", default="")
    lb.set_defaults(func=cmd_lb)

    notify = sub.add_parser("notify")
    notify.add_argument("--env", required=True)
    notify.add_argument("--tag", required=True)
    notify.add_argument("--result", required=True)
    notify.add_argument("--duration", type=int, required=True)
    notify.add_argument("--webhook-url", default="")
    notify.set_defaults(func=cmd_notify)

    config = sub.add_parser("config")
    config_sub = config.add_subparsers(dest="config_cmd", required=True)
    render = config_sub.add_parser("render-env")
    render.add_argument("--env", required=True)
    render.add_argument("--dir", required=True)
    render.set_defaults(func=cmd_config)

    return parser


def main() -> int:
    args = build_parser().parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

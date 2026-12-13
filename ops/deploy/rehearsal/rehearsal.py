#!/usr/bin/env python3
"""Local rehearsal of the deployment gate: it executes the four acceptance criteria.

The rehearsal never touches a customer cluster.  It creates a dedicated
database schema, brings up two local nodes (uvicorn processes) and a local
load balancer simulator, then drives ops/deploy/deploy.sh with real commands:

  AC1  two node rolling deployment under a continuous load test, no 5xx
  AC2  a second deployment exits at once and names the lock holder
  AC3  a failing health check stops the deployment and triggers the rollback
  AC4  a prod deployment waits for the approval

Every command, its output and its exit code are written to the evidence
directory.  No credential is written: the database and redis URLs are masked.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

REPO_ROOT = ""
EVIDENCE_DIR = ""
STATE_DIR = ""
LOG_DIR = ""
BASH = ""
PY = ""
SCHEMA = ""
SECRETS: list[str] = []
EVIDENCE: list[dict] = []
LB_PROC = None

NODE_A_PORT = 18081
NODE_B_PORT = 18082
LB_PORT = 18080
WEBHOOK_PORT = 18090
PKG_SNIPPET = (
    "import sys, fastapi, sqlalchemy, alembic, psycopg, redis, uvicorn; "
    "print(sys.version.split()[0]); "
    "print('fastapi', fastapi.__version__); "
    "print('sqlalchemy', sqlalchemy.__version__); "
    "print('alembic', alembic.__version__); "
    "print('psycopg', psycopg.__version__); "
    "print('redis', redis.__version__); "
    "print('uvicorn', uvicorn.__version__)"
)


def scrub(text: str) -> str:
    for secret in SECRETS:
        if secret:
            text = text.replace(secret, "***")
    text = re.sub(r"(postgresql(?:\+psycopg)?://)[^\s:/@]+:[^\s@/]+@[^\s/]+", r"\1***@***:5433/***", text)
    text = re.sub(r"(redis://)[^\s:/@]*:[^\s@/]+@[^\s/]+", r"\1***@***:6379/***", text)
    return text


def write_log(name: str, header: str, body: str, exit_code: int) -> str:
    path = os.path.join(EVIDENCE_DIR, name)
    content = header.rstrip() + "\n" + scrub(body).rstrip() + "\n\nEXIT_CODE=" + str(exit_code) + "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(content)
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
    EVIDENCE.append({"file": name, "bytes": len(content.encode("utf-8")), "sha256_16": digest, "exit_code": exit_code})
    print("[evidence] " + name + " bytes=" + str(len(content.encode("utf-8"))) + " exit=" + str(exit_code))
    return path


def find_bash() -> str:
    for candidate in ("bash", "/usr/bin/bash"):
        found = shutil.which(candidate)
        if found and "System32" not in found and "WindowsApps" not in found:
            return found
    for candidate in ("/bin/bash", "/usr/bin/bash"):
        if os.path.exists(candidate):
            return candidate
    raise SystemExit("no usable bash found; pass --bash")


def node_tag(port: int, env) -> str:
    """Read the image tag that a node actually serves (proves the rollback)."""
    code, out = run([PY, os.path.join("ops", "deploy", "rehearsal", "probe_tag.py"), "--port", str(port)], env)
    return out.strip().splitlines()[-1] if out.strip() else ""


def state_field(state_dir: str, env_name: str, key: str):
    path = os.path.join(state_dir, env_name + ".json")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh).get(key)
    except Exception:
        return None


def start_webhook(env) -> dict:
    """Local HTTP receiver standing in for the operations chat webhook."""
    records: list[dict] = []
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *arg):  # noqa: ANN001
            return

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length) if length else b"{}"
            try:
                records.append(json.loads(raw.decode("utf-8")))
            except Exception:
                records.append({"unparsed": raw.decode("utf-8", "replace")})
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

    server = ThreadingHTTPServer(("127.0.0.1", WEBHOOK_PORT), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return {"url": "http://127.0.0.1:" + str(WEBHOOK_PORT) + "/notify", "records": lambda: list(records), "server": server}


def run(cmd, env, timeout: int = 1800):
    proc = subprocess.run(
        cmd, cwd=REPO_ROOT, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def http_status(url: str, timeout: float = 3.0) -> int:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except Exception:
        return 0


def wait_http(url: str, want: int = 200, timeout: float = 90.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if http_status(url) == want:
            return True
        time.sleep(0.5)
    return False


def ops(*args: str):
    return [PY, os.path.join("ops", "deploy", "lib", "ops.py"), *args]


def node_cli(*args: str):
    return [PY, os.path.join("ops", "deploy", "lib", "node.py"), *args]


def deploy(*args: str):
    return [BASH, os.path.join("ops", "deploy", "deploy.sh"), *args]


def main() -> int:
    global REPO_ROOT, EVIDENCE_DIR, STATE_DIR, LOG_DIR, BASH, PY, SCHEMA, LB_PROC
    parser = argparse.ArgumentParser(prog="rehearsal.py")
    parser.add_argument("--repo-root", required=True)
    parser.add_argument("--evidence-dir", required=True)
    parser.add_argument("--python", required=True)
    parser.add_argument("--bash", default="")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--log-dir", required=True)
    parser.add_argument("--schema", required=True)
    args = parser.parse_args()

    REPO_ROOT = os.path.abspath(args.repo_root)
    EVIDENCE_DIR = os.path.abspath(args.evidence_dir)
    STATE_DIR = os.path.abspath(args.state_dir)
    LOG_DIR = os.path.abspath(args.log_dir)
    BASH = args.bash or find_bash()
    PY = args.python
    SCHEMA = args.schema
    os.makedirs(EVIDENCE_DIR, exist_ok=True)
    os.makedirs(STATE_DIR, exist_ok=True)
    os.makedirs(LOG_DIR, exist_ok=True)

    for name in ("DATABASE_URL", "REDIS_URL"):
        value = os.environ.get(name, "")
        if value and "://" in value:
            tail = value.split("://", 1)[1]
            if "@" in tail:
                creds = tail.split("@", 1)[0]
                if ":" in creds:
                    SECRETS.append(creds.split(":", 1)[1])

    env = os.environ.copy()
    env["DEPLOY_PYTHON"] = PY
    env["DEPLOY_POWER_SHELL"] = ""
    env["DEPLOY_STATE_DIR"] = STATE_DIR
    env["DEPLOY_LOG_DIR"] = LOG_DIR
    env.setdefault("DEPLOY_ACTOR", "release-bot")
    env["APP_DB_SCHEMA"] = SCHEMA
    env["TEST_LB_BASE_URL"] = "http://127.0.0.1:" + str(LB_PORT)
    env["TEST_NODE_A_URL"] = "http://127.0.0.1:" + str(NODE_A_PORT)
    env["TEST_NODE_B_URL"] = "http://127.0.0.1:" + str(NODE_B_PORT)
    env.pop("NODE_TEST_NODE_B_FAULT", None)

    results = {}
    failures = []

    # ------------------------------------------------------------- runtime
    code, out = run([PY, "--version"], env)
    write_log("env-runtime.log", "# command: python --version\n# purpose: record the interpreter that runs the rehearsal", out, code)
    code, out = run([PY, "-c", PKG_SNIPPET], env)
    write_log("env-packages.log", "# command: python -c <print the dependency versions>\n# purpose: record the dependency versions of the rehearsal", out, code)
    code, out = run(ops("db", "dsn", "--url", env["DATABASE_URL"]), env)
    write_log("env-dsn-masked.log", "# command: ops.py db dsn --url <taken from the environment>\n# purpose: prove that the deployment log never prints a real DSN", out, code)

    # ------------------------------------------------- database preparation
    code, out = run([PY, os.path.join("ops", "deploy", "rehearsal", "db_prepare.py"), "--action", "create", "--schema", SCHEMA], env)
    write_log("setup-schema.log", "# command: python ops/deploy/rehearsal/db_prepare.py --action create --schema <own schema>\n# purpose: the rehearsal uses its own schema and drops it again at the end", out, code)
    code, out = run([PY, "-m", "alembic", "upgrade", "head"], env)
    write_log("setup-migrate.log", "# command: python -m alembic upgrade head\n# purpose: build the schema that the rehearsal database starts from", out, code)
    code, out = run([PY, "-m", "app.seed"], env)
    write_log("setup-seed.log", "# command: python -m app.seed\n# purpose: insert the fictional demo rows that the read only endpoints serve", out, code)

    # ------------------------------------------------------ lb and 2 nodes
    lb_cmd = [PY, os.path.join("ops", "deploy", "rehearsal", "lb_sim.py"), "--port", str(LB_PORT)]
    lb_cmd += ["--upstream", "test-node-a=http://127.0.0.1:" + str(NODE_A_PORT)]
    lb_cmd += ["--upstream", "test-node-b=http://127.0.0.1:" + str(NODE_B_PORT)]
    LB_PROC = subprocess.Popen(
        lb_cmd, cwd=REPO_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"
    )
    lb_ready = wait_http("http://127.0.0.1:" + str(LB_PORT) + "/_lb/state", 200, 30)
    results["lb_sim_ready"] = lb_ready
    if not lb_ready:
        failures.append("the load balancer simulator did not start")

    node_a_cmd = node_cli("up", "--node", "test-node-a", "--image-tag", "v1.0.0", "--port", str(NODE_A_PORT))
    node_a_cmd += ["--transport", "process", "--state-dir", STATE_DIR, "--app-dir", REPO_ROOT]
    code, out = run(node_a_cmd, env)
    write_log("setup-node-a.log", "# command: node.py up --node test-node-a --image-tag v1.0.0 --port " + str(NODE_A_PORT) + "\n# purpose: bring up the node that serves the previous version", out, code)
    ok_a = wait_http("http://127.0.0.1:" + str(NODE_A_PORT) + "/healthz")
    node_b_cmd = node_cli("up", "--node", "test-node-b", "--image-tag", "v1.0.0", "--port", str(NODE_B_PORT))
    node_b_cmd += ["--transport", "process", "--state-dir", STATE_DIR, "--app-dir", REPO_ROOT]
    code, out = run(node_b_cmd, env)
    write_log("setup-node-b.log", "# command: node.py up --node test-node-b --image-tag v1.0.0 --port " + str(NODE_B_PORT) + "\n# purpose: bring up the second node that serves the previous version", out, code)
    ok_b = wait_http("http://127.0.0.1:" + str(NODE_B_PORT) + "/healthz")
    results["nodes_started"] = {"node_a": ok_a, "node_b": ok_b}
    if not (ok_a and ok_b):
        failures.append("the two nodes did not come up")

    base_state = ops("state", "write", "--dir", STATE_DIR, "--env", "test", "--deploy-id", "seed-baseline")
    base_state += ["--previous-tag", "v1.0.0", "--current-tag", "v1.0.0", "--alembic-revision", "0002"]
    base_state += ["--migration-reversible", "true", "--actor", "release-bot", "--result", "success"]
    code, out = run(base_state, env)
    write_log("setup-baseline-state.log", "# command: ops.py state write --env test --current-tag v1.0.0 --alembic-revision 0002\n# purpose: record the version and the schema revision that are live before the deployment", out, code)

    # ------------------------------------------------------------- dry run
    code, out = run(deploy("--env", "test", "--image-tag", "v1.1.0", "--dry-run"), env)
    write_log("ac0-dry-run.log", "# command: ops/deploy/deploy.sh --env test --image-tag v1.1.0 --dry-run\n# purpose: show the plan without taking a lock, a backup or a node", out, code)
    results["dry_run_exit"] = code

    webhook = start_webhook(env)
    env["DEPLOY_NOTIFY_WEBHOOK"] = webhook["url"]

    # ---------------------------------------------------------------- AC1
    # Two load generators run during the rolling deployment: k6 (the tool the
    # ticket names) and loadgen.py, which also samples the load balancer table
    # so the evidence can prove that each node really left the rotation.
    load_out = os.path.join(EVIDENCE_DIR, "ac1-loadtest.json")
    stop_file = os.path.join(STATE_DIR, "loadgen.stop")
    if os.path.exists(stop_file):
        os.remove(stop_file)
    load_cmd = [PY, os.path.join("ops", "deploy", "rehearsal", "loadgen.py")]
    load_cmd += ["--url", "http://127.0.0.1:" + str(LB_PORT) + "/api/v1/members"]
    load_cmd += ["--duration", "420", "--workers", "4", "--out", load_out, "--label", "ac1-rolling-deployment"]
    load_cmd += ["--lb-url", "http://127.0.0.1:" + str(LB_PORT), "--lb-nodes", "test-node-a,test-node-b"]
    load_cmd += ["--stop-file", stop_file]
    load_proc = subprocess.Popen(
        load_cmd, cwd=REPO_ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace"
    )
    k6_bin = shutil.which("k6")
    k6_summary = os.path.join(EVIDENCE_DIR, "ac1-k6-summary.json")
    k6_log_path = os.path.join(STATE_DIR, "ac1-k6.stdout.log")
    k6_log = None
    k6_proc = None
    if k6_bin:
        k6_flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        k6_env = env.copy()
        k6_env["BASE_URL"] = "http://127.0.0.1:" + str(LB_PORT)
        k6_env["VUS"] = "6"
        k6_env["DURATION"] = "300s"
        k6_log = open(k6_log_path, "w", encoding="utf-8")
        k6_proc = subprocess.Popen(
            [k6_bin, "run", "--quiet", "--summary-export", k6_summary, "ops/deploy/rehearsal/k6-load.js"],
            cwd=REPO_ROOT,
            env=k6_env,
            stdout=k6_log,
            stderr=subprocess.STDOUT,
            creationflags=k6_flags,
        )
        results["ac1_k6_binary"] = k6_bin
    time.sleep(4)
    code, out = run(deploy("--env", "test", "--image-tag", "v1.1.0"), env)
    write_log("ac1-deploy.log", "# command: ops/deploy/deploy.sh --env test --image-tag v1.1.0\n# purpose: two node rolling deployment, the migration runs before the release\n# during the deployment a continuous load test runs against the load balancer", out, code)
    results["ac1_deploy_exit"] = code
    if code != 0:
        failures.append("the AC1 deployment exited with " + str(code))
    # windows has no SIGTERM: the generators watch a stop file / receive CTRL_BREAK
    with open(stop_file, "w", encoding="utf-8") as fh:
        fh.write("stop\n")
    try:
        load_out_text, _ = load_proc.communicate(timeout=60)
    except subprocess.TimeoutExpired:
        load_proc.kill()
        load_out_text, _ = load_proc.communicate()
    write_log("ac1-loadtest.log", "# command: python ops/deploy/rehearsal/loadgen.py --url <load balancer>/api/v1/members --workers 4\n# purpose: continuous read only load test during the rolling deployment\n# loadgen.py also samples the load balancer table to prove both nodes left the rotation", load_out_text, load_proc.returncode)
    if k6_proc is not None:
        try:
            k6_proc.send_signal(signal.CTRL_BREAK_EVENT if os.name == "nt" else signal.SIGINT)
        except Exception:
            pass
        try:
            k6_proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            k6_proc.kill()
            k6_proc.wait()
        if k6_log is not None:
            k6_log.close()
        try:
            with open(k6_log_path, "r", encoding="utf-8", errors="replace") as fh:
                k6_text = fh.read()
        except OSError:
            k6_text = ""
        write_log("ac1-k6.log", "# command: k6 run --quiet --summary-export ac1-k6-summary.json ops/deploy/rehearsal/k6-load.js\n# env: BASE_URL=<load balancer>, VUS=6, DURATION=300s (stopped when the deployment ends)\n# purpose: continuous read-only load with an http_5xx counter and a rate==0 threshold", k6_text, k6_proc.returncode)
        k6_report = {}
        try:
            with open(k6_summary, "r", encoding="utf-8") as fh:
                summary_doc = json.load(fh)
            metrics = summary_doc.get("metrics") or {}
            k6_report = {
                "http_reqs": (metrics.get("http_reqs") or {}).get("count"),
                "http_req_failed_rate": (metrics.get("http_req_failed") or {}).get("value"),
                "http_5xx": (metrics.get("http_5xx") or {}).get("count"),
                "http_req_duration_p95_ms": (metrics.get("http_req_duration") or {}).get("p(95)"),
                "exit_code": k6_proc.returncode,
            }
        except Exception as exc:
            k6_report = {"error": exc.__class__.__name__, "exit_code": k6_proc.returncode}
        results["ac1_k6"] = k6_report
        if k6_report.get("http_5xx") is None:
            failures.append("the k6 summary could not be read")
        elif k6_report.get("http_5xx"):
            failures.append("k6 saw " + str(k6_report.get("http_5xx")) + " 5xx during the rolling deployment")
        if not k6_report.get("http_reqs"):
            failures.append("k6 sent no request")
    try:
        with open(load_out, "r", encoding="utf-8") as fh:
            load_report = json.load(fh)
    except Exception as exc:
        load_report = {"passed": False, "error": exc.__class__.__name__}
    results["ac1_load"] = load_report
    if not load_report.get("passed"):
        failures.append("the load test saw a 5xx or no successful request")
    rotation = load_report.get("upstream_rotation") or {}
    moved = all((rotation.get(n) or {}).get("samples_out_of_rotation", 0) > 0 for n in ("test-node-a", "test-node-b"))
    results["ac1_both_nodes_left_rotation"] = moved
    if not moved:
        failures.append("the load test did not observe both nodes leaving the load balancer")

    code, out = run(ops("state", "show", "--dir", STATE_DIR, "--env", "test"), env)
    write_log("ac1-state.log", "# command: ops.py state show --env test\n# purpose: the deployment state file after the rolling deployment", out, code)

    # ---------------------------------------------------------------- AC2
    # a lock left behind by an earlier run would mask the real check
    run(ops("lock", "release", "--env", "test", "--redis-url", env["REDIS_URL"], "--holder", "release-bot"), env)
    lock_cmd = ops("lock", "acquire", "--env", "test", "--redis-url", env["REDIS_URL"])
    lock_cmd += ["--holder", "alice.ops", "--ttl", "1800", "--deploy-id", "deploy-alice-001", "--image-tag", "v1.1.0"]
    code, out = run(lock_cmd, env)
    write_log("ac2-lock-acquire.log", "# command: ops.py lock acquire --env test --holder alice.ops --ttl 1800\n# purpose: simulate a deployment that is already running", out, code)
    code2, out2 = run(deploy("--env", "test", "--image-tag", "v1.1.0"), env)
    write_log("ac2-second-deploy.log", "# command: ops/deploy/deploy.sh --env test --image-tag v1.1.0 (the lock is held)\n# purpose: the second deployment must exit at once and name the lock holder", out2, code2)
    results["ac2_exit"] = code2
    results["ac2_names_holder"] = ("alice.ops" in out2)
    results["ac2_reports_lock"] = ("DEPLOY LOCK HELD" in out2)
    if code2 != 3:
        failures.append("the second deployment exited with " + str(code2) + " instead of 3")
    if not results["ac2_names_holder"]:
        failures.append("the second deployment did not name the lock holder")
    code, out = run(ops("lock", "release", "--env", "test", "--redis-url", env["REDIS_URL"], "--holder", "alice.ops"), env)
    write_log("ac2-lock-release.log", "# command: ops.py lock release --env test --holder alice.ops\n# purpose: release the simulated lock", out, code)

    # ---------------------------------------------------------------- AC3
    fault_env = env.copy()
    fault_env["NODE_TEST_NODE_B_FAULT"] = "healthz_fail"
    fault_env["HEALTH_TIMEOUT"] = "20"
    code3, out3 = run(deploy("--env", "test", "--image-tag", "v1.2.0"), fault_env)
    write_log("ac3-health-failure.log", "# command: ops/deploy/deploy.sh --env test --image-tag v1.2.0\n# fault injection: NODE_TEST_NODE_B_FAULT=healthz_fail, node test-node-b answers 503 on /healthz\n# HEALTH_TIMEOUT=20 shortens the wait so the failure shows up quickly\n# purpose: the deployment must stop and roll back automatically", out3, code3)
    results["ac3_exit"] = code3
    results["ac3_rollback_triggered"] = ("ROLLBACK" in out3)
    results["ac3_rollback_ok"] = ("ROLLBACK OK" in out3)
    if code3 != 7:
        failures.append("the faulty deployment exited with " + str(code3) + " instead of 7")
    if not results["ac3_rollback_ok"]:
        failures.append("the automatic rollback did not finish")
    code, out = run(ops("state", "show", "--dir", STATE_DIR, "--env", "test"), fault_env)
    write_log("ac3-state-after-rollback.log", "# command: ops.py state show --env test\n# purpose: the state file after the automatic rollback", out, code)
    node_b_healthy = wait_http("http://127.0.0.1:" + str(NODE_B_PORT) + "/healthz", 200, 90)
    results["ac3_node_b_healthy_after_rollback"] = node_b_healthy
    results["ac3_node_a_healthy_after_rollback"] = wait_http("http://127.0.0.1:" + str(NODE_A_PORT) + "/healthz", 200, 30)
    results["ac3_node_a_tag_after_rollback"] = node_tag(NODE_A_PORT, env)
    results["ac3_state_result"] = state_field(STATE_DIR, "test", "result")
    results["ac3_state_current_tag"] = state_field(STATE_DIR, "test", "current_tag")
    if results["ac3_state_result"] != "rolled_back":
        failures.append("the state file does not record the rollback")
    if results["ac3_state_current_tag"] != "v1.1.0":
        failures.append("the state file does not point back at the previous version")
    if not node_b_healthy:
        failures.append("node test-node-b was not healthy after the rollback")

    # A failure must be retryable at once: deploy.sh has to hand its own lock
    # back after the rollback instead of leaving it to the 30 minute TTL.
    code, out = run(ops("lock", "show", "--env", "test", "--redis-url", env["REDIS_URL"]), env)
    write_log(
        "ac3-lock-released.log",
        "# command: ops.py lock show --env test\n"
        "# purpose: a failed deployment must release the lock it took, otherwise the next attempt is blocked for 30 minutes",
        out,
        code,
    )
    results["ac3_lock_released"] = ('"held": false' in out)
    results["ac3_release_logged"] = ("lock release:" in out3)
    if not results["ac3_lock_released"]:
        failures.append("the failed deployment did not release its lock")
    if not results["ac3_release_logged"]:
        failures.append("the failed deployment did not log the lock release")

    # The point of releasing the lock is that the operator can retry at once.
    code, out = run(deploy("--env", "test", "--image-tag", "v1.1.0"), env)
    write_log(
        "ac3-retry-deploy.log",
        "# command: ops/deploy/deploy.sh --env test --image-tag v1.1.0\n"
        "# purpose: right after the failed deployment the operator retries; the released lock must not block it",
        out,
        code,
    )
    results["ac3_retry_exit"] = code
    if code != 0:
        failures.append("the retry right after the failed deployment exited with " + str(code))

    # ---------------------------------------------------------------- AC4
    code4, out4 = run(deploy("--env", "prod", "--image-tag", "v1.1.0"), env)
    write_log("ac4-prod-waiting.log", "# command: ops/deploy/deploy.sh --env prod --image-tag v1.1.0\n# purpose: a prod deployment waits for the approval and must not change anything", out4, code4)
    results["ac4_exit"] = code4
    results["ac4_waiting"] = ("WAITING_FOR_APPROVAL" in out4)
    code, out = run(ops("lock", "show", "--env", "prod", "--redis-url", env["REDIS_URL"]), env)
    write_log("ac4-no-lock.log", "# command: ops.py lock show --env prod\n# purpose: a deployment that waits for the approval must not take the prod lock", out, code)
    results["ac4_took_no_lock"] = ("\"held\": false" in out)
    if not results["ac4_took_no_lock"]:
        failures.append("the waiting prod deployment took the prod lock")
    if code4 != 11:
        failures.append("the prod deployment exited with " + str(code4) + " instead of 11")
    if not results["ac4_waiting"]:
        failures.append("the prod deployment did not report the waiting state")

    approval_file = os.path.join(STATE_DIR, "prod-approval.json")
    approval = {"approvals": [{"deploy_id": "demo-deploy-id", "image_tag": "v1.1.0"}]}
    approval["approvals"][0]["reviewer"] = "release-manager"
    approval["approvals"][0]["approved_at"] = "2026-12-13T00:00:00Z"
    approval["approvals"][0]["decision"] = "approved"
    with open(approval_file, "w", encoding="utf-8") as fh:
        json.dump(approval, fh, indent=2)
    gate_cmd = [PY, os.path.join("ops", "deploy", "lib", "gate.py"), "--env", "prod"]
    gate_cmd += ["--target-file", os.path.join("ops", "deploy", "config", "targets", "prod.json")]
    gate_cmd += ["--deploy-id", "demo-deploy-id", "--image-tag", "v1.1.0", "--approval-file", approval_file]
    code, out = run(gate_cmd, env)
    write_log("ac4-prod-approved.log", "# command: gate.py --env prod --deploy-id demo-deploy-id --approval-file <record>\n# purpose: after a reviewer approves, the gate lets the prod deployment continue", out, code)
    results["ac4_gate_approved_exit"] = code
    notifications = webhook["records"]()
    write_log("notify-payloads.log", "# command: the local webhook receiver logs every notification the deployment pushes\n# purpose: the notification only carries environment, version, result and duration", json.dumps(notifications, ensure_ascii=False, indent=2), 0)
    results["notify_count"] = len(notifications)
    results["notify_results"] = sorted({n.get("result") for n in notifications})
    results["notify_keys"] = sorted({k for n in notifications for k in n})
    if sorted({k for n in notifications for k in n}) != ["duration_seconds", "env", "image_tag", "result"]:
        failures.append("the notification carries fields other than environment, version, result and duration")
    if code != 0:
        failures.append("the approval gate did not open for an approved deployment")

    # ------------------------------------------------------------- cleanup
    run(node_cli("stop", "--node", "test-node-a", "--state-dir", STATE_DIR), env)
    run(node_cli("stop", "--node", "test-node-b", "--state-dir", STATE_DIR), env)
    if LB_PROC is not None:
        LB_PROC.terminate()
        try:
            LB_PROC.wait(timeout=10)
        except subprocess.TimeoutExpired:
            LB_PROC.kill()
    code, out = run(ops("lock", "release", "--env", "test", "--redis-url", env["REDIS_URL"], "--holder", "release-bot"), env)
    write_log("cleanup-lock.log", "# command: ops.py lock release --env test --holder release-bot\n# purpose: the rehearsal must not leave a deployment lock behind", out, code)
    code, out = run([PY, os.path.join("ops", "deploy", "rehearsal", "db_prepare.py"), "--action", "drop", "--schema", SCHEMA], env)
    write_log("cleanup-schema.log", "# command: python ops/deploy/rehearsal/db_prepare.py --action drop --schema <own schema>\n# purpose: the rehearsal only uses its own schema and removes it again", out, code)

    report = {"results": results, "failures": failures, "evidence": EVIDENCE, "passed": not failures}
    report_path = os.path.join(EVIDENCE_DIR, "rehearsal-summary.json")
    with open(report_path, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not failures else 1


if __name__ == "__main__":
    sys.exit(main())

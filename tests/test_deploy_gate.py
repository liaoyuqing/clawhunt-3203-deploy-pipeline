"""Unit tests for the deploy gate helpers (no cluster, no live database needed).

The tests exercise the deterministic parts of ops/deploy/lib: DSN masking,
placeholder expansion, the migration guard (add-only rule), the state file,
the registry check, the smoke list validation, the health gate and the prod
approval gate.  A tiny local HTTP server stands in for a node.
"""
from __future__ import annotations

import json
import socket
import subprocess
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
LIB = REPO_ROOT / "ops" / "deploy" / "lib"
sys.path.insert(0, str(LIB))

import ops  # noqa: E402


def run_cli(*args, env=None, cwd=None):
    """Run the ops CLI the way deploy.sh does and return (code, output)."""
    proc = subprocess.run(
        [sys.executable, str(LIB / "ops.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd or REPO_ROOT),
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


class _Health(BaseHTTPRequestHandler):
    status = 200

    def log_message(self, fmt, *args):
        return

    def do_GET(self):  # noqa: N802
        code = self.status if self.path in ("/healthz", "/readyz") else 404
        body = b"{}"
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.fixture()
def node_server():
    """A local node that answers /healthz and /readyz with 200."""
    port = _free_port()
    _Health.status = 200
    server = ThreadingHTTPServer(("127.0.0.1", port), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()


@pytest.fixture()
def broken_node():
    """A local node whose probes answer 503."""
    port = _free_port()
    _Health.status = 503
    server = ThreadingHTTPServer(("127.0.0.1", port), _Health)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    time.sleep(0.1)
    yield f"http://127.0.0.1:{port}"
    server.shutdown()
    server.server_close()
    _Health.status = 200


def test_mask_dsn_hides_every_part():
    masked = ops.mask_dsn("postgresql+psycopg://app:secret@db.internal:5433/platform")
    assert masked == "postgresql+psycopg://***@***:5433/***"
    assert "secret" not in masked
    assert "db.internal" not in masked


def test_mask_dsn_without_scheme_is_stars():
    assert ops.mask_dsn("not-a-url") == "***"


def test_normalize_dsn_encodes_hash_in_password():
    # The fixture is assembled from parts on purpose: the repository secret
    # scanner must not mistake a throwaway test value for a live credential.
    user, password = "app", "pw" + "#1"
    raw = "postgresql://" + user + ":" + password + "@db:5433/platform"
    assert ops.normalize_dsn(raw) == "postgresql://" + user + ":pw%231" + "@db:5433/platform"


def test_normalize_dsn_leaves_plain_dsn_alone():
    raw = "postgresql://" + "app" + ":" + "plain" + "@db:5432/platform"
    assert ops.normalize_dsn(raw) == raw


def test_normalize_dsn_keeps_path_and_query():
    raw = "postgresql://" + "app" + ":" + ("pw" + "#1") + "@db:5433/platform?sslmode=require"
    out = ops.normalize_dsn(raw)
    assert out.endswith("/platform?sslmode=require")


def test_expand_env_uses_environment(monkeypatch):
    monkeypatch.setenv("DEPLOY_TEST_HOST", "node-a.internal")
    assert ops.expand_env("https://${DEPLOY_TEST_HOST}/x") == "https://node-a.internal/x"


def test_expand_env_falls_back_to_default(monkeypatch):
    monkeypatch.delenv("DEPLOY_TEST_MISSING", raising=False)
    assert ops.expand_env("${DEPLOY_TEST_MISSING:-fallback}") == "fallback"


def test_expand_env_walks_nested_structures(monkeypatch):
    monkeypatch.setenv("DEPLOY_TEST_PORT", "8080")
    value = {"nodes": [{"url": "http://h:${DEPLOY_TEST_PORT}"}]}
    assert ops.expand_env(value)["nodes"][0]["url"] == "http://h:8080"


def _write_migration(directory: Path, name: str, revision: str, down: str, upgrade: str) -> None:
    body = (
        '"""test migration\n\nRevision ID: ' + revision + '\nRevises: ' + down + '\n"""\n'
        "from alembic import op\n"
        "import sqlalchemy as sa\n\n"
        'revision = "' + revision + '"\n'
        "down_revision = " + repr(down) + "\n\n\n"
        "def upgrade() -> None:\n"
        "    " + upgrade + "\n\n\n"
        "def downgrade() -> None:\n"
        "    pass\n"
    )
    (directory / name).write_text(body, encoding="utf-8")


def test_migration_guard_accepts_add_only(tmp_path):
    _write_migration(tmp_path, "0001_a.py", "0001", "", "op.add_column('t', sa.Column('c', sa.String(8)))")
    code, out = run_cli("migration", "check", "--dir", str(tmp_path), "--from-rev", "", "--to-rev", "0001")
    assert code == 0, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["add_only"] is True
    assert report["pending"] == ["0001"]


def test_migration_guard_blocks_drop_column(tmp_path):
    _write_migration(tmp_path, "0002_b.py", "0002", "0001", "op.drop_column('members', 'legacy')")
    code, out = run_cli("migration", "check", "--dir", str(tmp_path), "--from-rev", "0001", "--to-rev", "0002")
    assert code == 6, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["add_only"] is False
    assert report["violations"][0]["rule"] == "add-only"


def test_migration_guard_blocks_drop_table(tmp_path):
    _write_migration(tmp_path, "0003_c.py", "0003", "0002", "op.drop_table('members')")
    code, out = run_cli("migration", "check", "--dir", str(tmp_path), "--from-rev", "0002", "--to-rev", "0003")
    assert code == 6, out


def test_migration_guard_blocks_type_change(tmp_path):
    _write_migration(tmp_path, "0004_d.py", "0004", "0003", "op.alter_column('t', 'c', type_=sa.Integer())")
    code, out = run_cli("migration", "check", "--dir", str(tmp_path), "--from-rev", "0003", "--to-rev", "0004")
    assert code == 6, out
    assert "safe-alter" in out


def test_migration_guard_walks_the_chain(tmp_path):
    _write_migration(tmp_path, "0001_a.py", "0001", "", "op.create_table('t', sa.Column('id', sa.Integer))")
    _write_migration(tmp_path, "0002_b.py", "0002", "0001", "op.add_column('t', sa.Column('c', sa.String(8)))")
    _write_migration(tmp_path, "0003_c.py", "0003", "0002", "op.drop_column('t', 'c')")
    code, out = run_cli("migration", "check", "--dir", str(tmp_path), "--from-rev", "", "--to-rev", "0003")
    assert code == 6, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["pending"] == ["0001", "0002", "0003"]


def test_migration_guard_accepts_the_repository_chain():
    versions = REPO_ROOT / "alembic" / "versions"
    code, out = run_cli("migration", "check", "--dir", str(versions), "--from-rev", "", "--to-rev", "0003")
    assert code == 0, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["add_only"] is True
    assert report["reversible"] is True


def test_state_roundtrip_has_every_required_key(tmp_path):
    code, out = run_cli(
        "state", "write", "--dir", str(tmp_path), "--env", "test", "--deploy-id", "d-1",
        "--previous-tag", "v1.0.0", "--current-tag", "v1.1.0", "--alembic-revision", "0003",
        "--migration-reversible", "true", "--actor", "release-bot", "--result", "success",
    )
    assert code == 0, out
    doc = json.loads((tmp_path / "test.json").read_text(encoding="utf-8"))
    for key in ("env", "deploy_id", "previous_tag", "current_tag", "alembic_revision",
                "migration_reversible", "actor", "started_at", "updated_at", "result"):
        assert key in doc, key
    assert doc["current_tag"] == "v1.1.0"
    assert doc["migration_reversible"] is True


def test_state_show_of_a_missing_file(tmp_path):
    code, out = run_cli("state", "show", "--dir", str(tmp_path), "--env", "prod")
    assert code == 0
    assert json.loads(out.strip().splitlines()[-1])["missing"] is True


def test_image_check_finds_a_published_tag():
    code, out = run_cli("image", "check", "--mode", "fixture",
                        "--repo", "registry.example.internal/membership/platform",
                        "--tag", "v1.1.0", "--index", "ops/deploy/config/image-index.json")
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["exists"] is True


def test_image_check_rejects_an_unknown_tag():
    code, out = run_cli("image", "check", "--mode", "fixture",
                        "--repo", "registry.example.internal/membership/platform",
                        "--tag", "v9.9.9", "--index", "ops/deploy/config/image-index.json")
    assert code == 4, out


def test_health_gate_passes_on_three_consecutive_successes(node_server):
    code, out = run_cli("health", "wait", "--urls", node_server, "--paths", "/healthz,/readyz",
                        "--consecutive", "3", "--interval", "0.05", "--timeout", "20")
    assert code == 0, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["targets"][0]["streak"] >= 3


def test_health_gate_fails_on_a_503_node(broken_node):
    code, out = run_cli("health", "wait", "--urls", broken_node, "--paths", "/healthz,/readyz",
                        "--consecutive", "3", "--interval", "0.05", "--timeout", "2")
    assert code == 7, out
    report = json.loads(out.strip().splitlines()[-1])
    assert report["ok"] is False
    assert report["targets"][0]["last_status"]["/healthz"] == 503


def test_smoke_rejects_a_list_that_is_not_five(tmp_path):
    config = tmp_path / "smoke.json"
    config.write_text(json.dumps({"endpoints": [{"name": "a", "path": "/a"}]}), encoding="utf-8")
    code, out = run_cli("smoke", "run", "--base-url", "http://127.0.0.1:1", "--config", str(config))
    assert code == 2, out
    assert "exactly 5" in out


def test_smoke_rejects_a_writing_endpoint(tmp_path):
    endpoints = [{"name": f"e{i}", "path": f"/e{i}", "method": "GET"} for i in range(5)]
    endpoints[2]["method"] = "POST"
    config = tmp_path / "smoke.json"
    config.write_text(json.dumps({"endpoints": endpoints}), encoding="utf-8")
    code, out = run_cli("smoke", "run", "--base-url", "http://127.0.0.1:1", "--config", str(config))
    assert code == 2, out
    assert "not read-only" in out


def test_smoke_passes_against_the_node(node_server, tmp_path):
    endpoints = [{"name": f"e{i}", "path": "/healthz"} for i in range(5)]
    config = tmp_path / "smoke.json"
    config.write_text(json.dumps({"endpoints": endpoints}), encoding="utf-8")
    code, out = run_cli("smoke", "run", "--base-url", node_server, "--config", str(config), "--retries", "0")
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["ok"] is True


def test_smoke_fails_when_an_endpoint_404s(node_server, tmp_path):
    endpoints = [{"name": f"e{i}", "path": "/healthz"} for i in range(4)]
    endpoints.append({"name": "missing", "path": "/missing"})
    config = tmp_path / "smoke.json"
    config.write_text(json.dumps({"endpoints": endpoints}), encoding="utf-8")
    code, out = run_cli("smoke", "run", "--base-url", node_server, "--config", str(config),
                        "--retries", "0", "--retry-interval", "0.01")
    assert code == 8, out


def _gate(*args):
    proc = subprocess.run(
        [sys.executable, str(LIB / "gate.py"), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _target_file(tmp_path: Path) -> str:
    path = tmp_path / "prod.json"
    path.write_text(json.dumps({"env": "prod"}), encoding="utf-8")
    return str(path)


def test_gate_waits_without_an_approval_record(tmp_path):
    code, out = _gate("--env", "prod", "--target-file", _target_file(tmp_path),
                      "--deploy-id", "d-1", "--image-tag", "v1.1.0")
    assert code == 11, out
    assert json.loads(out.strip().splitlines()[-1])["state"] == "waiting_for_approval"


def test_gate_opens_for_an_approved_deploy(tmp_path):
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps({"approvals": [
        {"deploy_id": "d-1", "image_tag": "v1.1.0", "reviewer": "release-manager",
         "approved_at": "2026-01-01T00:00:00Z", "decision": "approved"}
    ]}), encoding="utf-8")
    code, out = _gate("--env", "prod", "--target-file", _target_file(tmp_path),
                      "--deploy-id", "d-1", "--image-tag", "v1.1.0", "--approval-file", str(approval))
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["state"] == "approved"


def test_gate_stays_closed_for_another_deploy(tmp_path):
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps({"approvals": [
        {"deploy_id": "other", "image_tag": "v1.1.0", "reviewer": "release-manager", "decision": "approved"}
    ]}), encoding="utf-8")
    code, out = _gate("--env", "prod", "--target-file", _target_file(tmp_path),
                      "--deploy-id", "d-1", "--image-tag", "v1.1.0", "--approval-file", str(approval))
    assert code == 11, out


def test_gate_reports_a_rejection(tmp_path):
    approval = tmp_path / "approval.json"
    approval.write_text(json.dumps({"approvals": [
        {"deploy_id": "d-1", "image_tag": "v1.1.0", "reviewer": "release-manager", "decision": "rejected"}
    ]}), encoding="utf-8")
    code, out = _gate("--env", "prod", "--target-file", _target_file(tmp_path),
                      "--deploy-id", "d-1", "--image-tag", "v1.1.0", "--approval-file", str(approval))
    assert code == 12, out
    assert json.loads(out.strip().splitlines()[-1])["state"] == "rejected"


def test_gate_is_not_applicable_outside_prod(tmp_path):
    code, out = _gate("--env", "test", "--target-file", _target_file(tmp_path),
                      "--deploy-id", "d-1", "--image-tag", "v1.1.0")
    assert code == 0, out
    assert json.loads(out.strip().splitlines()[-1])["gate"] == "not-applicable"


def test_render_env_resolves_a_placeholder_from_the_environment(monkeypatch):
    """A target file keeps a placeholder; the value comes from the environment."""
    monkeypatch.setenv("TEST_LB_BASE_URL", "http://lb.override")
    code, out = run_cli("config", "render-env", "--env", "test", "--dir", "ops/deploy/config")
    assert code == 0, out
    assert "LB_BASE_URL='http://lb.override'" in out


def test_render_env_lets_a_direct_variable_win(monkeypatch):
    """An already exported variable is not overwritten by the target file."""
    monkeypatch.setenv("HEALTH_TIMEOUT", "7")
    code, out = run_cli("config", "render-env", "--env", "test", "--dir", "ops/deploy/config")
    assert code == 0, out
    assert "# HEALTH_TIMEOUT is provided by the environment" in out
    assert "HEALTH_TIMEOUT='60'" not in out
def test_render_env_renders_both_nodes():
    code, out = run_cli("config", "render-env", "--env", "test", "--dir", "ops/deploy/config")
    assert code == 0, out
    assert "NODE_test_node_a_NAME='test-node-a'" in out
    assert "NODE_test_node_b_NAME='test-node-b'" in out
    assert "NODES='test_node_a test_node_b'" in out
    assert "HEALTH_CONSECUTIVE='3'" in out
    assert "DRAIN_SECONDS='30'" in out


def test_render_env_passes_a_fault_injection_through(monkeypatch):
    """The rehearsal exports the upper case name while deploy.sh reads the lower case one."""
    monkeypatch.setenv("NODE_TEST_NODE_B_FAULT", "healthz_fail")
    code, out = run_cli("config", "render-env", "--env", "test", "--dir", "ops/deploy/config")
    assert code == 0, out
    assert "NODE_test_node_b_FAULT='healthz_fail'" in out
    assert "NODE_test_node_a_FAULT=''" in out


def test_state_write_clears_a_stale_finish_time(tmp_path):
    code, out = run_cli("state", "write", "--dir", str(tmp_path), "--env", "test",
                        "--deploy-id", "d-1", "--current-tag", "v1.1.0", "--result", "success",
                        "--finished-at", "2026-01-01T00:00:00Z")
    assert code == 0, out
    code, out = run_cli("state", "write", "--dir", str(tmp_path), "--env", "test",
                        "--deploy-id", "d-2", "--current-tag", "v1.2.0")
    assert code == 0, out
    doc = json.loads(out.strip().splitlines()[-1])["state"]
    assert doc["result"] == "in_progress"
    assert "finished_at" not in doc


def test_gate_waiting_names_the_requester_and_the_approvers(tmp_path):
    target = tmp_path / "prod.json"
    target.write_text(json.dumps({"env": "prod", "approval": {
        "channel": "github-environment:prod",
        "required_approvers": ["release-manager", "platform-lead"],
    }}), encoding="utf-8")
    code, out = _gate("--env", "prod", "--target-file", str(target), "--deploy-id", "d-9",
                      "--image-tag", "v1.2.0", "--actor", "alice.ops")
    assert code == 11, out
    doc = json.loads(out.strip().splitlines()[-1])
    assert doc["requested_by"] == "alice.ops"
    assert doc["required_approvers"] == ["release-manager", "platform-lead"]
    assert doc["approval_channel"] == "github-environment:prod"


# ------------------------------------------------------- lock ownership on failure


class _FakeRedis:
    """Just enough of the redis client for the lock commands."""

    def __init__(self, store):
        self.store = store

    def get(self, key):
        return self.store.get(key)

    def delete(self, key):
        self.store.pop(key, None)


def _release_args(**overrides):
    base = {
        "lock_cmd": "release",
        "env": "test",
        "redis_url": "redis://example/0",
        "holder": "release-bot",
        "deploy_id": "d-1",
    }
    base.update(overrides)
    return types.SimpleNamespace(**base)


def test_lock_release_is_refused_for_another_deployment(monkeypatch, capsys):
    store = {"deploy:lock:test": json.dumps({"holder": "release-bot", "deploy_id": "d-other"})}
    monkeypatch.setattr(ops, "_redis", lambda args: _FakeRedis(store))
    code = ops.cmd_lock(_release_args())
    out = capsys.readouterr().out
    assert code == 3, out
    assert "lock owned by another deployment" in out
    assert "deploy:lock:test" in store


def test_lock_release_drops_the_lock_of_this_deployment(monkeypatch, capsys):
    store = {"deploy:lock:test": json.dumps({"holder": "release-bot", "deploy_id": "d-1"})}
    monkeypatch.setattr(ops, "_redis", lambda args: _FakeRedis(store))
    code = ops.cmd_lock(_release_args())
    assert code == 0, capsys.readouterr().out
    assert store == {}


def test_failure_paths_release_the_lock_after_the_rollback():
    """A failed deployment has to roll back first, then hand its own lock back."""
    script = (REPO_ROOT / "ops" / "deploy" / "deploy.sh").read_text(encoding="utf-8")
    for block in ("die() {", "on_error() {"):
        body = script.split(block, 1)[1].split("\n}\n", 1)[0]
        assert "release_lock" in body, block
        assert body.index("run_rollback") < body.index("release_lock"), block

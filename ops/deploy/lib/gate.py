#!/usr/bin/env python3
"""Production approval gate.

GitHub Environments already provide the reviewer approval step for prod
(the workflow selects the environment named after the input).  This helper is
the script level twin of that gate: it refuses to touch anything until an
approval record exists for the deployment, and it exits with code 11 so the
caller can report "waiting for approval".

Approval records live in a JSON file (or any command whose stdout is the
record).  Layout:

    {
      "env": "prod",
      "approvals": [
        {"deploy_id": "...", "image_tag": "v1.2.0", "reviewer": "someone",
         "approved_at": "2026-01-01T00:00:00Z", "decision": "approved"}
      ]
    }

The file is provided by the reviewer through the approval UI / bastion, and it
is never part of the repository.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import sys

EXIT_OK = 0
EXIT_WAITING = 11
EXIT_REJECTED = 12


def now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def emit(obj: dict) -> None:
    print(json.dumps(obj, ensure_ascii=False, default=str))


def expand_env(value):
    """Expand ${VAR} / ${VAR:-default} so a target file can stay environment neutral."""
    if not isinstance(value, str):
        return value

    def repl(match):
        name, default = match.group(1), match.group(2)
        current = os.environ.get(name)
        if current is not None:
            return current
        return default if default is not None else ""

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}", repl, value)


def approval_config(path: str) -> dict:
    """Read the approval section of the target file (approvers and the channel)."""
    try:
        with open(path, "r", encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except Exception:
        return {}
    section = doc.get("approval") or {}
    return {
        "channel": expand_env(section.get("channel") or "github-environment:" + str(doc.get("env", ""))),
        "required_approvers": [expand_env(name) for name in section.get("required_approvers") or []],
    }


def main() -> int:
    parser = argparse.ArgumentParser(prog="gate.py")
    parser.add_argument("--env", required=True)
    parser.add_argument("--target-file", required=True)
    parser.add_argument("--deploy-id", required=True)
    parser.add_argument("--image-tag", required=True)
    parser.add_argument("--approval-file", default="")
    parser.add_argument("--actor", default="")
    args = parser.parse_args()

    requester = args.actor or os.environ.get("DEPLOY_ACTOR", "") or "unknown"
    policy = approval_config(args.target_file)

    if args.env != "prod":
        emit({"env": args.env, "gate": "not-applicable", "reason": "only prod requires an approval"})
        return EXIT_OK

    approval_file = args.approval_file or os.environ.get("PROD_APPROVAL_FILE", "")
    if not approval_file:
        emit(
            {
                "env": args.env,
                "gate": "prod",
                "state": "waiting_for_approval",
                "deploy_id": args.deploy_id,
                "image_tag": args.image_tag,
                "checked_at": now_iso(),
                "reason": "no approval record was found; the deployment is held",
                "requested_by": requester,
                "required_approvers": policy["required_approvers"],
                "approval_channel": policy["channel"],
                "note": "the GitHub Actions job stays in the waiting state until a prod reviewer approves the environment",
            }
        )
        return EXIT_WAITING

    if not os.path.exists(approval_file):
        emit({"env": args.env, "gate": "prod", "state": "waiting_for_approval", "deploy_id": args.deploy_id, "image_tag": args.image_tag, "checked_at": now_iso(), "reason": "approval file not found", "requested_by": requester, "required_approvers": policy["required_approvers"], "approval_channel": policy["channel"]})
        return EXIT_WAITING

    try:
        with open(approval_file, "r", encoding="utf-8-sig") as fh:
            doc = json.load(fh)
    except Exception as exc:
        emit({"env": args.env, "gate": "prod", "state": "waiting_for_approval", "reason": f"approval file unreadable: {exc.__class__.__name__}", "requested_by": requester, "required_approvers": policy["required_approvers"], "approval_channel": policy["channel"]})
        return EXIT_WAITING

    for record in doc.get("approvals", []):
        if record.get("deploy_id") == args.deploy_id and record.get("decision") == "approved":
            emit({"env": args.env, "gate": "prod", "state": "approved", "deploy_id": args.deploy_id, "image_tag": args.image_tag, "reviewer": record.get("reviewer"), "approved_at": record.get("approved_at"), "checked_at": now_iso(), "requested_by": requester, "required_approvers": policy["required_approvers"], "approval_channel": policy["channel"]})
            return EXIT_OK
        if record.get("deploy_id") == args.deploy_id and record.get("decision") == "rejected":
            emit({"env": args.env, "gate": "prod", "state": "rejected", "deploy_id": args.deploy_id, "image_tag": args.image_tag, "reviewer": record.get("reviewer"), "checked_at": now_iso()})
            return EXIT_REJECTED

    emit({"env": args.env, "gate": "prod", "state": "waiting_for_approval", "deploy_id": args.deploy_id, "image_tag": args.image_tag, "checked_at": now_iso(), "reason": "no approval record matches this deploy_id"})
    return EXIT_WAITING


if __name__ == "__main__":
    sys.exit(main())

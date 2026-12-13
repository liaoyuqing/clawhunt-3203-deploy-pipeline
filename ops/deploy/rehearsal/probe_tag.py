#!/usr/bin/env python3
"""Print the image tag that a running node really serves.

The rehearsal asks every node for its /api/v1/meta tag after an automatic
rollback: the tag that comes back proves which version is live.
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request


def main() -> int:
    parser = argparse.ArgumentParser(prog="probe_tag.py")
    parser.add_argument("--port", type=int, required=True)
    args = parser.parse_args()
    with urllib.request.urlopen("http://127.0.0.1:" + str(args.port) + "/api/v1/meta", timeout=5) as resp:
        print(json.loads(resp.read().decode("utf-8")).get("tag", ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())

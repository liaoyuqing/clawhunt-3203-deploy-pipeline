#!/usr/bin/env python3
"""Create or drop the schema that the local rehearsal uses.

The rehearsal never touches the schema of another job: it creates one schema
of its own and drops it again when the rehearsal is over.
"""
from __future__ import annotations

import argparse
import os
import sys

LIB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
sys.path.insert(0, LIB_DIR)


def main() -> int:
    parser = argparse.ArgumentParser(prog="db_prepare.py")
    parser.add_argument("--action", choices=["create", "drop"], required=True)
    parser.add_argument("--schema", required=True)
    args = parser.parse_args()

    import psycopg

    from ops import normalize_dsn

    url = normalize_dsn(os.environ["DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://"))
    schema = args.schema
    if not schema.replace("_", "").isalnum():
        print("the schema name must be alphanumeric", file=sys.stderr)
        return 2
    with psycopg.connect(url, autocommit=True) as conn:
        if args.action == "drop":
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            print(f"schema {schema} dropped")
        else:
            conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.execute(f'CREATE SCHEMA "{schema}"')
            print(f"schema {schema} created")
    return 0


if __name__ == "__main__":
    sys.exit(main())

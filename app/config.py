"""Runtime configuration: environment variables only, no secrets in files."""
from __future__ import annotations

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Settings:
    database_url: str
    redis_url: str
    db_schema: str
    image_tag: str
    node_name: str
    fault: str
    org_id: str


def load() -> Settings:
    return Settings(
        database_url=os.environ["DATABASE_URL"],
        redis_url=os.environ["REDIS_URL"],
        db_schema=os.getenv("APP_DB_SCHEMA", "deploy_gate"),
        image_tag=os.getenv("APP_IMAGE_TAG", "dev"),
        node_name=os.getenv("APP_NODE_NAME", "node-0"),
        fault=os.getenv("APP_FAULT", ""),
        org_id=os.getenv("APP_ORG_ID", "00000000-0000-4000-8000-000000000001"),
    )

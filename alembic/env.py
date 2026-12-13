"""Alembic environment. The database URL and schema come from environment variables."""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, text

from app.db import Base
from app import models  # noqa: F401  (register metadata)

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

DATABASE_URL = os.environ["DATABASE_URL"]
SCHEMA = os.getenv("APP_DB_SCHEMA", "deploy_gate")
target_metadata = Base.metadata


def _configure(connection=None) -> None:
    context.configure(
        connection=connection,
        url=DATABASE_URL if connection is None else None,
        target_metadata=target_metadata,
        include_schemas=False,
        version_table_schema=SCHEMA,
        compare_type=True,
        literal_binds=connection is None,
    )


def run_migrations_offline() -> None:
    _configure()
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(
        DATABASE_URL,
        connect_args={"options": f"-csearch_path={SCHEMA},public"},
        pool_pre_ping=True,
    )
    with engine.connect() as connection:
        connection.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{SCHEMA}"'))
        connection.commit()
        _configure(connection)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()

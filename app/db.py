"""Database engine and session helpers (schema scoped per environment)."""
from __future__ import annotations

from sqlalchemy import create_engine, text
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.config import load


class Base(DeclarativeBase):
    pass


_settings = load()
engine = create_engine(
    _settings.database_url,
    pool_pre_ping=True,
    pool_size=5,
    max_overflow=5,
    connect_args={"options": f"-csearch_path={_settings.db_schema},public"},
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def ping() -> None:
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))

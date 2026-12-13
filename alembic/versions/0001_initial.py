"""initial member-space tables

Revision ID: 0001
Revises:
Create Date: 2026-12-13
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

AUDIT = [
    ("id", sa.UUID(as_uuid=True), dict(primary_key=True, server_default=sa.text("gen_random_uuid()"))),
    ("org_id", sa.UUID(as_uuid=True), dict(nullable=False, index=True)),
    ("site_id", sa.UUID(as_uuid=True), dict(nullable=False)),
    ("created_at", sa.DateTime(timezone=True), dict(nullable=False, server_default=sa.text("now()"))),
    ("created_by", sa.UUID(as_uuid=True), dict(nullable=False)),
    ("updated_at", sa.DateTime(timezone=True), dict(nullable=False, server_default=sa.text("now()"))),
    ("deleted_at", sa.DateTime(timezone=True), dict(nullable=True)),
]


def _audit_columns() -> list[sa.Column]:
    return [sa.Column(name, type_, **kw) for name, type_, kw in AUDIT]


def upgrade() -> None:
    op.create_table(
        "members",
        *_audit_columns(),
        sa.Column("display_name", sa.String(120), nullable=False),
        sa.Column("email", sa.String(200), nullable=False),
        sa.Column("status", sa.String(32), nullable=False, server_default="active"),
    )
    op.create_table(
        "spaces",
        *_audit_columns(),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("capacity", sa.Integer(), nullable=False, server_default="0"),
    )
    op.create_table(
        "resources",
        *_audit_columns(),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("kind", sa.String(32), nullable=False),
    )
    op.create_table(
        "opportunities",
        *_audit_columns(),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("stage", sa.String(32), nullable=False),
    )
    op.create_table(
        "knowledge_articles",
        *_audit_columns(),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    for table in ("knowledge_articles", "opportunities", "resources", "spaces", "members"):
        op.drop_table(table)

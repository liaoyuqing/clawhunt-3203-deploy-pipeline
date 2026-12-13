"""add member tier (additive, backward compatible)

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-13
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("members", sa.Column("tier", sa.String(32), nullable=True))
    op.create_index("ix_members_tier", "members", ["tier"])


def downgrade() -> None:
    op.drop_index("ix_members_tier", table_name="members")
    op.drop_column("members", "tier")

"""add space region code (additive, backward compatible)

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-13
"""
from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # additive only: the old image keeps working while the new column is added
    op.add_column("spaces", sa.Column("region_code", sa.String(16), nullable=True))
    op.create_index("ix_spaces_region_code", "spaces", ["region_code"])


def downgrade() -> None:
    op.drop_index("ix_spaces_region_code", table_name="spaces")
    op.drop_column("spaces", "region_code")

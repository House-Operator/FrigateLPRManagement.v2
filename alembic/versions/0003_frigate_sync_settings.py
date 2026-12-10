"""frigate auto-sync / restart settings

Revision ID: 0003_frigate_sync_settings
Revises: 0002_add_passkeys
Create Date: 2026-12-08
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_frigate_sync_settings"
down_revision: str | None = "0002_add_passkeys"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic reads these by name; listing them marks them as intentionally public.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]

_TABLE = "frigate_config"


def _columns() -> list[sa.Column[object]]:
    return [
        sa.Column("auto_sync_enabled", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("auto_sync_direction", sa.String(16), nullable=False, server_default="both"),
        sa.Column("auto_sync_interval_minutes", sa.Integer(), nullable=False, server_default="15"),
        sa.Column("push_on_plate_change", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("restart_after_change", sa.Boolean(), nullable=False, server_default="false"),
    ]


def upgrade() -> None:
    # 0001_baseline uses Base.metadata.create_all(), so on fresh installs the table already
    # has these columns (it is created from the current ORM). Only add what is missing.
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for col in _columns():
        if col.name not in existing:
            op.add_column(_TABLE, col)


def downgrade() -> None:
    existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_TABLE)}
    for col in reversed(_columns()):
        if col.name in existing:
            op.drop_column(_TABLE, col.name)

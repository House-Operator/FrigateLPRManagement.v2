"""baseline schema (v1 001->009 collapsed)

Revision ID: 0001_baseline
Revises:
Create Date: 2026-11-29

v2 baseline. The ORM models are the single source of truth: ``ondelete`` rules
and the circular ``plate_recognitions <-> snapshots`` FK (via ``use_alter``) live
in the models, so ``metadata.create_all`` reproduces the exact schema — including
the deferred back-FK. Future revisions autogenerate against this baseline.
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

from app.infrastructure.db.orm import Base

revision: str = "0001_baseline"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Alembic reads these by name; listing them marks them as intentionally public.
__all__ = ["branch_labels", "depends_on", "down_revision", "revision"]


def upgrade() -> None:
    Base.metadata.create_all(op.get_bind())


def downgrade() -> None:
    Base.metadata.drop_all(op.get_bind())

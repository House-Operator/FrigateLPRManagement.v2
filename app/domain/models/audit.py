"""Audit-log domain entity."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.domain.values.enums import AuditAction


@dataclass(frozen=True, slots=True)
class AuditLog:
    """An immutable audit record."""

    id: int
    actor_id: int | None
    action: AuditAction
    plate_number: str | None
    recognition_id: int | None
    notes: str | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NewAuditLog:
    """Data required to append an audit record."""

    action: AuditAction
    actor_id: int | None = None
    plate_number: str | None = None
    recognition_id: int | None = None
    notes: str | None = None

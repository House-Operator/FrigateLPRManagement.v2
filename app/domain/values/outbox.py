"""Outbox command + entry (record-intent-then-act, v1 C4 fix)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from app.domain.values.enums import OpenSource


class OutboxStatus(StrEnum):
    PENDING = "pending"
    CLAIMED = "claimed"  # a worker is actuating; a crash leaves it here (fail-safe)
    DONE = "done"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class OpenGarageCommand:
    """Intent to open the garage, enqueued after the recognition is committed.

    ``event_id`` makes the command idempotent: a crash/retry can't double-open.
    """

    event_id: str
    recognition_id: int
    normalized_plate: str
    cooldown_key: str
    source: OpenSource = OpenSource.AUTO


@dataclass(frozen=True, slots=True)
class OutboxEntry:
    """A persisted outbox row awaiting (or past) execution."""

    id: int
    command: OpenGarageCommand
    status: OutboxStatus
    attempts: int
    created_at: datetime

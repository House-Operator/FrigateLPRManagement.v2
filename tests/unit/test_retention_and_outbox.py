"""Unit tests for RetentionService and OutboxProcessor.

Group 1: RetentionService purges recognitions/snapshots older than the window
and unlinks the backing files through the storage port.
Group 2: OutboxProcessor marks dispatched commands DONE, retries FAILED ones,
and dead-letters them once max_attempts is reached.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.fakes import FakeClock, FakeStorage, FakeUnitOfWorkFactory

from app.domain.models.recognition import NewRecognition
from app.domain.services.outbox_processor import OutboxProcessor
from app.domain.services.retention import RetentionService
from app.domain.values.enums import GarageActionStatus
from app.domain.values.outbox import OpenGarageCommand, OutboxStatus
from app.domain.values.results import GarageResult


# ---------------------------------------------------------------------------
# Group 1: RetentionService
# ---------------------------------------------------------------------------
async def _seed_recognition_with_snapshot(
    uow_factory: FakeUnitOfWorkFactory, storage: FakeStorage
) -> int:
    """Create one recognition (recognized_at=2026-01-01) with an attached snapshot."""
    async with uow_factory() as uow:
        rec = await uow.recognitions.create(
            NewRecognition(plate_number="ABC123", camera="driveway", event_id="evt-1")
        )
        stored = await storage.save(rec.id, b"jpeg-bytes", "image/jpeg")
        await uow.recognitions.attach_snapshot(rec.id, stored)
        await uow.commit()
    return rec.id


async def test_purge_deletes_old_recognitions_and_unlinks_snapshot() -> None:
    uow_factory = FakeUnitOfWorkFactory()
    storage = FakeStorage()
    clock = FakeClock(start=datetime(2026, 6, 1, tzinfo=UTC))

    rec_id = await _seed_recognition_with_snapshot(uow_factory, storage)
    assert len(storage.saved) == 1

    service = RetentionService(
        uow_factory=uow_factory, storage=storage, clock=clock, retention_days=30
    )
    result = await service.purge(now=datetime(2026, 6, 1, tzinfo=UTC))

    assert result.recognitions_deleted > 0
    # The recognition row is gone.
    assert rec_id not in uow_factory.db.recognitions
    # The snapshot file was unlinked via storage.delete -> saved dict shrank to empty.
    assert storage.saved == {}
    # An audit row was recorded for the purge.
    assert len(uow_factory.db.audit) == 1


async def test_purge_uses_injected_clock_when_now_omitted() -> None:
    uow_factory = FakeUnitOfWorkFactory()
    storage = FakeStorage()
    clock = FakeClock(start=datetime(2026, 6, 1, tzinfo=UTC))

    await _seed_recognition_with_snapshot(uow_factory, storage)

    service = RetentionService(
        uow_factory=uow_factory, storage=storage, clock=clock, retention_days=30
    )
    result = await service.purge()  # no now= -> falls back to clock.now()

    assert result.recognitions_deleted == 1
    assert storage.saved == {}


async def test_purge_keeps_recent_recognitions_within_window() -> None:
    uow_factory = FakeUnitOfWorkFactory()
    storage = FakeStorage()
    clock = FakeClock()

    rec_id = await _seed_recognition_with_snapshot(uow_factory, storage)

    service = RetentionService(
        uow_factory=uow_factory, storage=storage, clock=clock, retention_days=30
    )
    # cutoff = 2026-01-15 - 30d = 2025-12-16; recognized_at 2026-01-01 is newer -> kept.
    result = await service.purge(now=datetime(2026, 1, 15, tzinfo=UTC))

    assert result.recognitions_deleted == 0
    assert rec_id in uow_factory.db.recognitions
    assert len(storage.saved) == 1  # file untouched


# ---------------------------------------------------------------------------
# Group 2: OutboxProcessor
# ---------------------------------------------------------------------------
class _StubGarage:
    """GarageController-shaped stub whose .open() returns a fixed status."""

    def __init__(self, status: GarageActionStatus) -> None:
        self.status = status
        self.open_calls = 0

    async def open(
        self,
        *,
        source: object,
        cooldown_key: str,
        recognition_id: int | None = None,
        normalized: str = "",
    ) -> GarageResult:
        self.open_calls += 1
        return GarageResult(self.status)


async def _enqueue(uow_factory: FakeUnitOfWorkFactory, event_id: str = "evt-1") -> int:
    async with uow_factory() as uow:
        entry = await uow.outbox.enqueue(
            OpenGarageCommand(
                event_id=event_id,
                recognition_id=1,
                normalized_plate="ABC123",
                cooldown_key=f"cd:{event_id}",
            )
        )
        await uow.commit()
    return entry.id


@pytest.mark.parametrize(
    "status",
    [
        GarageActionStatus.SUCCESS,
        GarageActionStatus.IN_PROGRESS,
        GarageActionStatus.COOLDOWN,
    ],
)
async def test_dispatched_status_marks_entry_done(status: GarageActionStatus) -> None:
    uow_factory = FakeUnitOfWorkFactory()
    garage = _StubGarage(status)
    entry_id = await _enqueue(uow_factory)

    processor = OutboxProcessor(uow_factory=uow_factory, garage=garage)
    processed = await processor._drain_once()

    assert processed == 1
    assert garage.open_calls == 1
    assert uow_factory.db.outbox[entry_id].status is OutboxStatus.DONE
    # Nothing left to claim on the next pass.
    assert await processor._drain_once() == 0


async def test_failed_status_stays_pending_then_dead_letters() -> None:
    uow_factory = FakeUnitOfWorkFactory()
    garage = _StubGarage(GarageActionStatus.FAILED)
    entry_id = await _enqueue(uow_factory)

    processor = OutboxProcessor(uow_factory=uow_factory, garage=garage, max_attempts=2)

    # First drain: attempt 1 of 2 -> retryable, stays PENDING.
    await processor._drain_once()
    entry = uow_factory.db.outbox[entry_id]
    assert entry.status is OutboxStatus.PENDING
    assert entry.attempts == 1

    # Second drain: attempt 2 reaches max_attempts -> dead-lettered as FAILED.
    await processor._drain_once()
    entry = uow_factory.db.outbox[entry_id]
    assert entry.status is OutboxStatus.FAILED
    assert entry.attempts == 2

    # Dead-lettered entry is no longer claimed.
    assert await processor._drain_once() == 0
    assert garage.open_calls == 2

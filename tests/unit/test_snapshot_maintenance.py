"""SnapshotMaintenanceService: disk-pressure eviction and DB <-> filesystem reconcile."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from tests.fakes import FakeClock, FakeStorage, FakeUnitOfWorkFactory

from app.domain.models.recognition import NewRecognition
from app.domain.services.snapshot_maintenance import SnapshotMaintenanceService
from app.domain.values.enums import AuditAction

# Everything the fakes create is stamped "now"; run the service two hours later so nothing is
# inside the 1 h safety grace unless a test wants it to be.
_LATER = lambda: FakeClock(start=datetime.now(UTC) + timedelta(hours=2))  # noqa: E731


async def _seed(uow_factory: FakeUnitOfWorkFactory, storage: FakeStorage, size: int) -> int:
    async with uow_factory() as uow:
        rec = await uow.recognitions.create(
            NewRecognition(plate_number="ABC123", camera="garage", event_id="e")
        )
        stored = await storage.save(rec.id, b"x" * size, "image/jpeg")
        await uow.recognitions.attach_snapshot(rec.id, stored)
    return rec.id


def _service(
    uow: FakeUnitOfWorkFactory,
    storage: FakeStorage,
    clock: FakeClock | None = None,
    *,
    max_pct: float = 80,
    target_pct: float = 70,
) -> SnapshotMaintenanceService:
    return SnapshotMaintenanceService(
        uow_factory=uow,
        storage=storage,
        clock=clock or _LATER(),
        max_usage_percent=max_pct,
        target_usage_percent=target_pct,
    )


def test_thresholds_must_be_ordered() -> None:
    with pytest.raises(ValueError, match="target_usage_percent"):
        _service(FakeUnitOfWorkFactory(), FakeStorage(), max_pct=70, target_pct=70)


# --- capacity -----------------------------------------------------------------------------
async def test_below_threshold_touches_nothing() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage(capacity_bytes=1000)
    for _ in range(7):  # 70 % < 80 %
        await _seed(uow, storage, 100)

    result = await _service(uow, storage).enforce_capacity()

    assert result.snapshots_evicted == 0
    assert result.usage_percent == pytest.approx(70)
    assert len(storage.saved) == 7
    assert uow.db.audit == []


async def test_at_threshold_evicts_oldest_until_target_and_keeps_recognitions() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage(capacity_bytes=1000)
    ids = [await _seed(uow, storage, 100) for _ in range(9)]  # 90 % >= 80 %

    result = await _service(uow, storage).enforce_capacity()

    # 90 % -> 70 %: the two oldest go (batch of 200 would take all, so the loop stops by target)
    assert result.usage_percent is not None
    assert result.usage_percent <= 70
    assert result.snapshots_evicted >= 2
    survivors = {s.recognition_id for s in uow.db.snapshots.values()}
    assert ids[0] not in survivors  # oldest evicted first
    assert ids[-1] in survivors or result.snapshots_evicted == len(ids)
    # file and row go together, and the recognition rows stay (image detached only)
    assert len(storage.saved) == len(uow.db.snapshots)
    assert all(rid in uow.db.recognitions for rid in ids)
    assert all(
        uow.db.recognitions[rid].snapshot_id is None for rid in ids[: result.snapshots_evicted]
    )
    assert [a.action for a in uow.db.audit] == [AuditAction.RETENTION_SNAPSHOT_CLEANUP]


async def test_nothing_to_evict_does_not_loop_or_audit() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage(capacity_bytes=1000)
    storage.saved["stray.bin"] = b"x" * 900  # full, but not because of snapshot rows
    storage.mtimes["stray.bin"] = datetime.now(UTC)

    result = await _service(uow, storage).enforce_capacity()

    assert result.snapshots_evicted == 0
    assert uow.db.audit == []


async def test_capacity_check_is_skipped_when_storage_unavailable() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage()
    await _seed(uow, storage, 100)
    storage.root_available = False

    result = await _service(uow, storage).enforce_capacity()

    assert result.usage_percent is None
    assert len(uow.db.snapshots) == 1


# --- reconcile ----------------------------------------------------------------------------
async def test_reconcile_drops_rows_whose_file_is_gone() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage()
    kept = await _seed(uow, storage, 10)
    lost = await _seed(uow, storage, 10)
    storage.saved.pop(f"fake/recognition-{lost}.jpg")  # volume lost the file

    result = await _service(uow, storage).reconcile()

    assert result.missing_files_dropped == 1
    assert uow.db.recognitions[lost].snapshot_id is None  # placeholder in the UI, history stays
    assert uow.db.recognitions[kept].snapshot_id is not None
    assert [s.recognition_id for s in uow.db.snapshots.values()] == [kept]
    assert len(uow.db.audit) == 1


async def test_reconcile_deletes_files_without_a_row() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage()
    await _seed(uow, storage, 10)
    storage.saved["fake/orphan.jpg"] = b"x" * 50
    storage.mtimes["fake/orphan.jpg"] = datetime.now(UTC)

    result = await _service(uow, storage).reconcile()

    assert result.orphan_files_deleted == 1
    assert result.bytes_freed == 50
    assert "fake/orphan.jpg" not in storage.saved
    assert len(storage.saved) == 1


async def test_reconcile_leaves_fresh_items_alone() -> None:
    """A snapshot saved moments ago may have its file written but its row not committed yet."""
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage()
    await _seed(uow, storage, 10)
    storage.saved["fake/just-written.jpg"] = b"x"
    storage.mtimes["fake/just-written.jpg"] = datetime.now(UTC)
    lost = await _seed(uow, storage, 10)
    storage.saved.pop(f"fake/recognition-{lost}.jpg")

    # The fake DB stamps rows 2026-01-01 00:00: run 10 minutes later, i.e. inside the grace.
    now_clock = FakeClock(start=datetime(2026, 1, 1, 0, 10, tzinfo=UTC))
    result = await _service(uow, storage, now_clock).reconcile()

    assert (result.missing_files_dropped, result.orphan_files_deleted) == (0, 0)
    assert "fake/just-written.jpg" in storage.saved
    assert len(uow.db.snapshots) == 2


async def test_reconcile_refuses_to_touch_anything_without_a_storage_root() -> None:
    uow, storage = FakeUnitOfWorkFactory(), FakeStorage()
    await _seed(uow, storage, 10)
    storage.root_available = False  # not mounted: every file would look "missing"

    result = await _service(uow, storage).reconcile()

    assert result.skipped is True
    assert len(uow.db.snapshots) == 1
    assert uow.db.audit == []

"""SnapshotMaintenanceService — keeps the snapshot store and the database consistent and bounded.

Two jobs:

* ``enforce_capacity`` — when the snapshot filesystem reaches ``max_usage_percent`` the OLDEST
  snapshots are removed (database row first, then the file) until usage is back under
  ``target_usage_percent``. The gap between the two is deliberate hysteresis: without it the job
  would delete a handful of files on every run once the disk sits at the threshold. The
  recognitions themselves are kept (history, plates, audit trail); only their image goes, and the
  History page shows "snapshot unavailable" for them.
* ``reconcile`` — drops snapshot rows whose file is gone (e.g. a replaced or wiped volume) and
  deletes files no row points at (e.g. a crash between unlink and commit).

Safety rails: nothing is touched when the storage root is missing, and anything younger than
``_GRACE`` is left alone so a snapshot being saved right now (file written, row not yet
committed) is never mistaken for an orphan.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import timedelta

from app.core import observability as metrics
from app.core.observability import get_logger
from app.domain.models.audit import NewAuditLog
from app.domain.ports.clock import Clock
from app.domain.ports.snapshots import SnapshotStoragePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction
from app.domain.values.storage import CapacityResult, ReconcileResult

_log = get_logger("snapshot-maintenance")

_GRACE = timedelta(hours=1)
_EVICT_BATCH = 200  # snapshots removed per step; usage is re-read after every step
_MAX_STEPS = 500  # hard stop per run (100k snapshots) so a stuck counter cannot spin forever
_DROP_CHUNK = 500


def _mb(n: int) -> str:
    return f"{n / 1_000_000:.1f} MB"


class SnapshotMaintenanceService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        storage: SnapshotStoragePort,
        clock: Clock,
        max_usage_percent: float,
        target_usage_percent: float,
    ) -> None:
        if not 0 < target_usage_percent < max_usage_percent <= 100:
            raise ValueError("need 0 < target_usage_percent < max_usage_percent <= 100")
        self._uow_factory = uow_factory
        self._storage = storage
        self._clock = clock
        self._max = max_usage_percent
        self._target = target_usage_percent

    # -- capacity -----------------------------------------------------------------------
    async def enforce_capacity(self) -> CapacityResult:
        usage = await self._storage.usage()
        if usage is None or not await self._storage.available():
            _log.error("snapshot_storage_unavailable")
            return CapacityResult(usage_percent=None)
        metrics.snapshot_storage_usage.set(usage.percent / 100)
        if usage.percent < self._max:
            return CapacityResult(usage_percent=usage.percent)

        start_percent = usage.percent
        evicted = 0
        freed = 0
        for _ in range(_MAX_STEPS):
            async with self._uow_factory() as uow:
                batch = await uow.recognitions.oldest_snapshots(_EVICT_BATCH)
                if not batch:
                    break
                await uow.recognitions.drop_snapshots([s.id for s in batch])
            # Unlink only after the DB commit: a crash in between leaves orphan FILES, which
            # reconcile() removes, never rows that point at nothing.
            for snap in batch:
                await self._unlink(snap.storage_path)
            evicted += len(batch)
            freed += sum(s.size_bytes for s in batch)
            metrics.snapshots_removed.labels("capacity").inc(len(batch))
            usage = await self._storage.usage()
            if usage is None or usage.percent <= self._target:
                break

        end_percent = usage.percent if usage else start_percent
        if usage is not None:
            metrics.snapshot_storage_usage.set(usage.percent / 100)
        if evicted == 0:
            _log.error(
                "snapshot_storage_full_nothing_to_evict",
                usage_percent=round(start_percent, 1),
                hint="no snapshot rows left; the space is used by something else",
            )
        else:
            _log.warning(
                "snapshot_capacity_cleanup",
                evicted=evicted,
                freed_bytes=freed,
                usage_before=round(start_percent, 1),
                usage_after=round(end_percent, 1),
            )
            await self._audit(
                f"capacity: evicted {evicted} oldest snapshots ({_mb(freed)}); "
                f"usage {start_percent:.0f}% -> {end_percent:.0f}% (limit {self._max:.0f}%)"
            )
        return CapacityResult(
            usage_percent=end_percent, snapshots_evicted=evicted, bytes_freed=freed
        )

    # -- reconcile ----------------------------------------------------------------------
    async def reconcile(self) -> ReconcileResult:
        if not await self._storage.available():
            _log.error("snapshot_reconcile_skipped_storage_unavailable")
            return ReconcileResult(skipped=True)

        cutoff = self._clock.now() - _GRACE
        files = await self._storage.list_files()  # listed BEFORE reading the rows (see _GRACE)
        async with self._uow_factory() as uow:
            snapshots = await uow.recognitions.list_snapshots()

        on_disk = {f.path for f in files}
        known = {s.storage_path for s in snapshots}
        missing = [s for s in snapshots if s.created_at < cutoff and s.storage_path not in on_disk]
        orphans = [f for f in files if f.path not in known and f.modified_at < cutoff]

        for chunk in _chunks([s.id for s in missing], _DROP_CHUNK):
            async with self._uow_factory() as uow:
                await uow.recognitions.drop_snapshots(chunk)
        for orphan in orphans:
            await self._unlink(orphan.path)

        freed = sum(f.size_bytes for f in orphans)
        if missing:
            metrics.snapshots_removed.labels("missing_file").inc(len(missing))
        if orphans:
            metrics.snapshots_removed.labels("orphan_file").inc(len(orphans))
        if missing or orphans:
            _log.warning(
                "snapshot_reconcile",
                missing_files_dropped=len(missing),
                orphan_files_deleted=len(orphans),
                freed_bytes=freed,
            )
            await self._audit(
                f"reconcile: dropped {len(missing)} database rows whose file is missing, "
                f"deleted {len(orphans)} files without a row ({_mb(freed)})"
            )
        return ReconcileResult(
            missing_files_dropped=len(missing),
            orphan_files_deleted=len(orphans),
            bytes_freed=freed,
        )

    # -- helpers ------------------------------------------------------------------------
    async def _unlink(self, storage_path: str) -> None:
        try:
            await self._storage.delete(storage_path)
        except Exception as exc:
            _log.warning("snapshot_unlink_failed", path=storage_path, error=str(exc))

    async def _audit(self, notes: str) -> None:
        async with self._uow_factory() as uow:
            await uow.audit.record(
                NewAuditLog(action=AuditAction.RETENTION_SNAPSHOT_CLEANUP, notes=notes)
            )


def _chunks(items: Sequence[int], size: int) -> list[list[int]]:
    return [list(items[i : i + size]) for i in range(0, len(items), size)]

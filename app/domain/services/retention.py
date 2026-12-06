"""RetentionService — actually enforces RETENTION_DAYS (v1 gap closed).

Deletes recognitions/snapshots older than the window, unlinks snapshot files
(respecting FK order — DB rows first, then files), and meters what it reclaimed.
Tested against an injected ``Clock``.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.core.observability import get_logger
from app.domain.models.audit import NewAuditLog
from app.domain.ports.clock import Clock
from app.domain.ports.snapshots import SnapshotStoragePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction
from app.domain.values.storage import PurgeResult

_log = get_logger("retention")


class RetentionService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        storage: SnapshotStoragePort,
        clock: Clock,
        retention_days: int,
    ) -> None:
        self._uow_factory = uow_factory
        self._storage = storage
        self._clock = clock
        self._retention_days = retention_days

    async def purge(self, now: datetime | None = None) -> PurgeResult:
        now = now or self._clock.now()
        cutoff = now - timedelta(days=self._retention_days)

        async with self._uow_factory() as uow:
            result = await uow.recognitions.purge_older_than(cutoff)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.RETENTION_PURGE,
                    notes=f"deleted {result.recognitions_deleted} recognitions",
                )
            )

        # Unlink files only after the DB commit succeeded.
        unlinked = 0
        for path in result.snapshot_paths:
            try:
                await self._storage.delete(path)
                unlinked += 1
            except Exception as exc:
                _log.warning("snapshot_unlink_failed", path=path, error=str(exc))

        _log.info(
            "retention_purge_complete",
            cutoff=cutoff.isoformat(),
            recognitions_deleted=result.recognitions_deleted,
            files_unlinked=unlinked,
        )
        return result

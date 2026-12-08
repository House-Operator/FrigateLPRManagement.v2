"""FrigateSyncService — two-way, additive sync of plates with Frigate's known_plates.

* import: Frigate ``lpr.known_plates`` -> DB (deduped by normalized plate; labels merged)
* export: DB (enabled, labelled plates) -> Frigate (only missing entries are added)

Additive by design: neither side's deletions propagate (there is no shared
history to tell "deleted" from "never existed"), and nothing already in Frigate's
config is ever removed or rewritten.
"""

from __future__ import annotations

import asyncio

from app.core.observability import get_logger
from app.domain.models.audit import NewAuditLog
from app.domain.models.user import User
from app.domain.policies.known_plates import (
    records_from_known_plates,
    wanted_known_plates,
)
from app.domain.ports.frigate_config import FrigateKnownPlatesPort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.values.enums import AuditAction, SyncDirection
from app.domain.values.plate_transfer import FrigateSyncReport, JsonImportResult, SyncStatus
from app.domain.values.results import FrigateSyncError

_log = get_logger("frigate_sync")


class FrigateSyncService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        transfer: PlateTransferService,
        frigate: FrigateKnownPlatesPort,
    ) -> None:
        self._uow_factory = uow_factory
        self._transfer = transfer
        self._frigate = frigate
        self._lock = asyncio.Lock()  # one sync at a time (startup task vs. UI button)

    async def sync(self, *, actor_id: int | None = None) -> FrigateSyncReport:
        """Import then export — afterwards both sides hold the union."""
        return await self._run(actor_id, do_import=True, do_export=True)

    async def run_direction(
        self, direction: SyncDirection, *, actor_id: int | None = None
    ) -> FrigateSyncReport:
        """Sync in the configured direction (used by the automatic triggers)."""
        return await self._run(
            actor_id,
            do_import=direction in (SyncDirection.BOTH, SyncDirection.FROM_FRIGATE),
            do_export=direction in (SyncDirection.BOTH, SyncDirection.TO_FRIGATE),
        )

    async def restart_frigate(self, *, actor_id: int | None = None) -> FrigateSyncReport:
        """Restart Frigate now (e.g. plates were saved earlier without a restart)."""
        if not self._frigate.is_configured:
            return FrigateSyncReport(SyncStatus.SKIPPED, "Frigate base URL is not configured")
        async with self._lock:
            try:
                await self._frigate.restart()
            except FrigateSyncError as exc:
                _log.warning("frigate_restart_failed", error=str(exc))
                return FrigateSyncReport(SyncStatus.FAILED, str(exc))
        async with self._uow_factory() as uow:
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.FRIGATE_RESTARTED,
                    actor_id=actor_id,
                    notes="manual restart request",
                )
            )
        return FrigateSyncReport(SyncStatus.OK, restarted=True)

    async def import_from_frigate(self, *, actor_id: int | None = None) -> FrigateSyncReport:
        return await self._run(actor_id, do_import=True, do_export=False)

    async def export_to_frigate(self, *, actor_id: int | None = None) -> FrigateSyncReport:
        return await self._run(actor_id, do_import=False, do_export=True)

    async def import_json(
        self, actor: User, raw: bytes, *, overwrite: bool = False, sync_frigate: bool = True
    ) -> JsonImportResult:
        """Validated JSON import, then reconcile DB <-> Frigate with the same dedup sync.

        The import is committed first and never fails because of Frigate: if Frigate
        is unconfigured or unreachable the returned Frigate report says so.
        """
        report = await self._transfer.import_json(actor, raw, overwrite=overwrite)
        if not sync_frigate:
            return JsonImportResult(report)
        return JsonImportResult(report, await self.sync(actor_id=actor.id))

    async def _run(
        self, actor_id: int | None, *, do_import: bool, do_export: bool
    ) -> FrigateSyncReport:
        if not self._frigate.is_configured:
            return FrigateSyncReport(SyncStatus.SKIPPED, "Frigate base URL is not configured")
        async with self._lock:
            try:
                return await self._run_locked(actor_id, do_import, do_export)
            except FrigateSyncError as exc:
                _log.warning("frigate_sync_failed", error=str(exc))
                return FrigateSyncReport(SyncStatus.FAILED, str(exc))

    async def _run_locked(
        self, actor_id: int | None, do_import: bool, do_export: bool
    ) -> FrigateSyncReport:
        imported = None
        skipped: tuple[str, ...] = ()
        exported = unlabeled = already = 0
        restarted = False
        if do_import:
            known = await self._frigate.read()
            records, skipped = records_from_known_plates(known)
            imported = await self._transfer.apply_records(
                records, actor_id=actor_id, overwrite=False, source="frigate"
            )
        if do_export:
            async with self._uow_factory() as uow:
                plates = await uow.plates.all()
            wanted, unlabeled = wanted_known_plates(plates)
            if wanted:
                # Read the flag now (not at boot): it is edited live from the UI, and may
                # have been changed by another pod.
                async with self._uow_factory() as uow:
                    restart = (await uow.config.get_frigate()).restart_after_change
                exported = await self._frigate.add(wanted, restart=restart)
                restarted = restart and exported > 0
            already = sum(len(v) for v in wanted.values()) - exported
        report = FrigateSyncReport(
            SyncStatus.OK,
            imported=imported,
            exported=exported,
            skipped_entries=skipped,
            unlabeled=unlabeled,
            already_in_frigate=already,
            restarted=restarted,
        )
        if report.exported or (imported and imported.changed):
            async with self._uow_factory() as uow:
                await uow.audit.record(
                    NewAuditLog(
                        action=AuditAction.PLATES_FRIGATE_SYNC,
                        actor_id=actor_id,
                        notes=report.summary()[:500],
                    )
                )
        _log.info("frigate_sync_done", summary=report.summary())
        return report

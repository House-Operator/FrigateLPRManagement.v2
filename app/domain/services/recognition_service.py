"""RecognitionService — owner-scoped reads + IDOR-safe snapshot access.

Every object-level check goes through the one ``authz`` policy (v1's snapshot
endpoint skipped the per-owner check that the detail endpoint had).
"""

from __future__ import annotations

from app.core.observability import get_logger
from app.domain.models.audit import NewAuditLog
from app.domain.models.recognition import PlateRecognition
from app.domain.models.user import User
from app.domain.policies.authz import ensure_can_access_owned, ensure_role, scope_owner_filter
from app.domain.ports.snapshots import SnapshotStoragePort
from app.domain.ports.uow import UnitOfWork, UnitOfWorkFactory
from app.domain.values.enums import AuditAction, Role
from app.domain.values.results import EntityNotFound

_log = get_logger("recognitions")


class RecognitionService:
    def __init__(self, *, uow_factory: UnitOfWorkFactory, storage: SnapshotStoragePort) -> None:
        self._uow_factory = uow_factory
        self._storage = storage

    async def list(self, user: User, *, limit: int = 50, offset: int = 0) -> list[PlateRecognition]:
        owner = scope_owner_filter(user)
        async with self._uow_factory() as uow:
            return await uow.recognitions.list_all(owner_id=owner, limit=limit, offset=offset)

    async def count(self, user: User) -> int:
        owner = scope_owner_filter(user)
        async with self._uow_factory() as uow:
            return await uow.recognitions.count(owner_id=owner)

    async def get(self, user: User, recognition_id: int) -> PlateRecognition:
        async with self._uow_factory() as uow:
            rec = await uow.recognitions.get(recognition_id)
            if rec is None:
                raise EntityNotFound("recognition not found")
            await self._ensure_access(uow, user, rec)
            return rec

    async def snapshot_bytes(self, user: User, recognition_id: int) -> tuple[bytes, str]:
        async with self._uow_factory() as uow:
            rec = await uow.recognitions.get(recognition_id)
            if rec is None:
                raise EntityNotFound("recognition not found")
            await self._ensure_access(uow, user, rec)
            snap = await uow.recognitions.get_snapshot(recognition_id)
        if snap is None:
            raise EntityNotFound("snapshot not found")
        try:
            data = await self._storage.load(snap.storage_path)
        except FileNotFoundError:
            # The row says there is a snapshot but the file is gone (volume not persistent /
            # not shared between pods, or purged out of band). A 404, not a 500.
            _log.warning(
                "snapshot_file_missing",
                recognition_id=recognition_id,
                storage_path=snap.storage_path,
            )
            raise EntityNotFound("snapshot file is no longer available") from None
        return data, snap.mime_type

    async def delete(self, user: User, recognition_id: int) -> None:
        """Admin: remove one history entry — the database rows AND the snapshot file."""
        ensure_role(user, Role.ADMIN)
        async with self._uow_factory() as uow:
            if await uow.recognitions.get(recognition_id) is None:
                raise EntityNotFound("recognition not found")
            path = await uow.recognitions.delete(recognition_id)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.RECOGNITION_DELETED,
                    actor_id=user.id,
                    recognition_id=None,  # the row is gone; FK would dangle
                    notes=f"deleted recognition #{recognition_id}",
                )
            )
        if path:  # unlink only after the commit; a missing file is fine
            await self._unlink(path)

    async def delete_all(self, user: User) -> int:
        """Admin: clear the whole history — every row AND every snapshot file."""
        ensure_role(user, Role.ADMIN)
        async with self._uow_factory() as uow:
            result = await uow.recognitions.delete_all()
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.RECOGNITIONS_CLEARED,
                    actor_id=user.id,
                    notes=f"cleared the history: {result.recognitions_deleted} recognitions",
                )
            )
        for path in result.snapshot_paths:
            await self._unlink(path)
        return result.recognitions_deleted

    async def _unlink(self, storage_path: str) -> None:
        try:
            await self._storage.delete(storage_path)
        except Exception as exc:  # the DB side is done; a stuck file is reconcile()'s job
            _log.warning("snapshot_unlink_failed", path=storage_path, error=str(exc))

    async def _ensure_access(self, uow: UnitOfWork, user: User, rec: PlateRecognition) -> None:
        owner_id: int | None = None
        if rec.plate_id is not None:
            plate = await uow.plates.get(rec.plate_id)
            owner_id = plate.user_owner_id if plate else None
        ensure_can_access_owned(user, owner_id)

"""RecognitionService — owner-scoped reads + IDOR-safe snapshot access.

Every object-level check goes through the one ``authz`` policy (v1's snapshot
endpoint skipped the per-owner check that the detail endpoint had).
"""

from __future__ import annotations

from app.domain.models.recognition import PlateRecognition
from app.domain.models.user import User
from app.domain.policies.authz import ensure_can_access_owned, ensure_role, scope_owner_filter
from app.domain.ports.snapshots import SnapshotStoragePort
from app.domain.ports.uow import UnitOfWork, UnitOfWorkFactory
from app.domain.values.enums import Role
from app.domain.values.results import EntityNotFound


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
        data = await self._storage.load(snap.storage_path)
        return data, snap.mime_type

    async def delete(self, user: User, recognition_id: int) -> None:
        ensure_role(user, Role.ADMIN)
        async with self._uow_factory() as uow:
            await uow.recognitions.delete(recognition_id)

    async def _ensure_access(self, uow: UnitOfWork, user: User, rec: PlateRecognition) -> None:
        owner_id: int | None = None
        if rec.plate_id is not None:
            plate = await uow.plates.get(rec.plate_id)
            owner_id = plate.user_owner_id if plate else None
        ensure_can_access_owned(user, owner_id)

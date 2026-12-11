"""Recognition + snapshot repository (SQLAlchemy async)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.recognition import NewRecognition, PlateRecognition, Snapshot
from app.domain.values.enums import AuditAction, GarageActionStatus
from app.domain.values.results import EntityNotFound
from app.domain.values.storage import PurgeResult, StoredSnapshot
from app.infrastructure.db.mappers import recognition_to_domain, snapshot_to_domain
from app.infrastructure.db.orm import PlateORM, PlateRecognitionORM, SnapshotORM


class SqlAlchemyRecognitionRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def create(self, data: NewRecognition) -> PlateRecognition:
        row = PlateRecognitionORM(
            plate_id=data.plate_id,
            plate_number=data.plate_number,
            vehicle_name=data.vehicle_name,
            camera=data.camera,
            event_id=data.event_id,
            garage_action=data.garage_action.value if data.garage_action else None,
            garage_action_status=(
                data.garage_action_status.value if data.garage_action_status else None
            ),
        )
        self._s.add(row)
        await self._s.flush()
        await self._s.refresh(row)
        return recognition_to_domain(row)

    async def get(self, recognition_id: int) -> PlateRecognition | None:
        row = await self._s.get(PlateRecognitionORM, recognition_id)
        return recognition_to_domain(row) if row else None

    async def list_all(
        self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0
    ) -> list[PlateRecognition]:
        stmt = (
            select(PlateRecognitionORM)
            .order_by(PlateRecognitionORM.recognized_at.desc())
            .limit(limit)
            .offset(offset)
        )
        if owner_id is not None:
            stmt = stmt.join(PlateORM, PlateRecognitionORM.plate_id == PlateORM.id).where(
                PlateORM.user_owner_id == owner_id
            )
        rows = (await self._s.execute(stmt)).scalars().all()
        return [recognition_to_domain(r) for r in rows]

    async def count(self, *, owner_id: int | None = None) -> int:
        stmt = select(func.count()).select_from(PlateRecognitionORM)
        if owner_id is not None:
            stmt = stmt.join(PlateORM, PlateRecognitionORM.plate_id == PlateORM.id).where(
                PlateORM.user_owner_id == owner_id
            )
        return int((await self._s.execute(stmt)).scalar_one())

    async def set_garage_outcome(
        self, recognition_id: int, action: AuditAction | None, status: GarageActionStatus
    ) -> None:
        await self._s.execute(
            update(PlateRecognitionORM)
            .where(PlateRecognitionORM.id == recognition_id)
            .values(
                garage_action=action.value if action else None,
                garage_action_status=status.value,
            )
        )

    async def attach_snapshot(self, recognition_id: int, stored: StoredSnapshot) -> Snapshot:
        rec = await self._s.get(PlateRecognitionORM, recognition_id)
        if rec is None:
            raise EntityNotFound("recognition not found")
        snap = SnapshotORM(
            recognition_id=recognition_id,
            storage_path=stored.storage_path,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
        )
        self._s.add(snap)
        await self._s.flush()
        rec.snapshot_id = snap.id
        await self._s.flush()
        await self._s.refresh(snap)
        return snapshot_to_domain(snap)

    async def get_snapshot(self, recognition_id: int) -> Snapshot | None:
        stmt = select(SnapshotORM).where(SnapshotORM.recognition_id == recognition_id)
        row = (await self._s.execute(stmt)).scalars().first()
        return snapshot_to_domain(row) if row else None

    async def delete(self, recognition_id: int) -> str | None:
        snap_stmt = select(SnapshotORM.storage_path).where(
            SnapshotORM.recognition_id == recognition_id
        )
        path = (await self._s.execute(snap_stmt)).scalars().first()
        # Break the circular FK before deleting (v1 circular-FK gotcha).
        await self._s.execute(
            update(PlateRecognitionORM)
            .where(PlateRecognitionORM.id == recognition_id)
            .values(snapshot_id=None)
        )
        await self._s.execute(
            delete(PlateRecognitionORM).where(PlateRecognitionORM.id == recognition_id)
        )
        return path

    async def delete_all(self) -> PurgeResult:
        paths = tuple((await self._s.execute(select(SnapshotORM.storage_path))).scalars().all())
        count = int(
            (await self._s.execute(select(func.count(PlateRecognitionORM.id)))).scalar_one()
        )
        await self._s.execute(update(PlateRecognitionORM).values(snapshot_id=None))
        await self._s.execute(delete(PlateRecognitionORM))  # snapshots cascade
        return PurgeResult(recognitions_deleted=count, snapshot_paths=paths)

    async def list_snapshots(self) -> list[Snapshot]:
        rows = (await self._s.execute(select(SnapshotORM).order_by(SnapshotORM.id))).scalars()
        return [snapshot_to_domain(r) for r in rows]

    async def oldest_snapshots(self, limit: int) -> list[Snapshot]:
        stmt = select(SnapshotORM).order_by(SnapshotORM.id).limit(limit)
        return [snapshot_to_domain(r) for r in (await self._s.execute(stmt)).scalars()]

    async def drop_snapshots(self, snapshot_ids: Sequence[int]) -> None:
        ids = list(snapshot_ids)
        if not ids:
            return
        # Break the circular FK first (recognitions are kept, only their image goes).
        await self._s.execute(
            update(PlateRecognitionORM)
            .where(PlateRecognitionORM.snapshot_id.in_(ids))
            .values(snapshot_id=None)
        )
        await self._s.execute(delete(SnapshotORM).where(SnapshotORM.id.in_(ids)))

    async def purge_older_than(self, cutoff: datetime) -> PurgeResult:
        ids_stmt = select(PlateRecognitionORM.id).where(PlateRecognitionORM.recognized_at < cutoff)
        ids = list((await self._s.execute(ids_stmt)).scalars().all())
        if not ids:
            return PurgeResult(recognitions_deleted=0, snapshot_paths=())
        paths_stmt = select(SnapshotORM.storage_path).where(SnapshotORM.recognition_id.in_(ids))
        paths = tuple((await self._s.execute(paths_stmt)).scalars().all())
        # Null the back-FK, then delete recognitions (snapshots cascade).
        await self._s.execute(
            update(PlateRecognitionORM)
            .where(PlateRecognitionORM.id.in_(ids))
            .values(snapshot_id=None)
        )
        await self._s.execute(delete(PlateRecognitionORM).where(PlateRecognitionORM.id.in_(ids)))
        return PurgeResult(recognitions_deleted=len(ids), snapshot_paths=paths)

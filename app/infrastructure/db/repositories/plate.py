"""Plate repository (SQLAlchemy async)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.plate import NewPlate, Plate
from app.domain.values.results import EntityNotFound, PlateAlreadyExists
from app.infrastructure.db.mappers import plate_to_domain
from app.infrastructure.db.orm import PlateORM


class SqlAlchemyPlateRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, plate_id: int) -> Plate | None:
        row = await self._s.get(PlateORM, plate_id)
        return plate_to_domain(row) if row else None

    async def get_by_normalized(self, normalized: str) -> Plate | None:
        stmt = select(PlateORM).where(PlateORM.normalized_plate_number == normalized)
        row = (await self._s.execute(stmt)).scalar_one_or_none()
        return plate_to_domain(row) if row else None

    async def list_all(
        self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0
    ) -> list[Plate]:
        stmt = select(PlateORM).order_by(PlateORM.created_at.desc()).limit(limit).offset(offset)
        if owner_id is not None:
            stmt = stmt.where(PlateORM.user_owner_id == owner_id)
        rows = (await self._s.execute(stmt)).scalars().all()
        return [plate_to_domain(r) for r in rows]

    async def count(self, *, owner_id: int | None = None) -> int:
        stmt = select(func.count()).select_from(PlateORM)
        if owner_id is not None:
            stmt = stmt.where(PlateORM.user_owner_id == owner_id)
        return int((await self._s.execute(stmt)).scalar_one())

    async def create(self, data: NewPlate) -> Plate:
        row = PlateORM(
            plate_number=data.plate_number,
            normalized_plate_number=data.normalized_plate_number,
            owner_name=data.owner_name,
            apartment=data.apartment,
            building=data.building,
            enabled=data.enabled,
            allowed_labels=list(data.allowed_labels),
            user_owner_id=data.user_owner_id,
            created_by=data.created_by,
        )
        self._s.add(row)
        try:
            await self._s.flush()
        except IntegrityError as exc:
            raise PlateAlreadyExists(data.normalized_plate_number) from exc
        await self._s.refresh(row)
        return plate_to_domain(row)

    async def update(self, plate_id: int, changes: dict[str, Any]) -> Plate:
        row = await self._s.get(PlateORM, plate_id)
        if row is None:
            raise EntityNotFound("plate not found")
        for key, value in changes.items():
            if key == "allowed_labels" and value is not None:
                setattr(row, key, list(value))
            else:
                setattr(row, key, value)
        try:
            await self._s.flush()
        except IntegrityError as exc:
            raise PlateAlreadyExists(str(changes.get("normalized_plate_number", ""))) from exc
        await self._s.refresh(row)
        return plate_to_domain(row)

    async def delete(self, plate_id: int) -> None:
        row = await self._s.get(PlateORM, plate_id)
        if row is not None:
            await self._s.delete(row)
            await self._s.flush()

    async def all_enabled(self) -> list[Plate]:
        stmt = select(PlateORM).where(PlateORM.enabled.is_(True))
        rows = (await self._s.execute(stmt)).scalars().all()
        return [plate_to_domain(r) for r in rows]

    async def all(self) -> list[Plate]:
        stmt = select(PlateORM).order_by(PlateORM.id)
        rows = (await self._s.execute(stmt)).scalars().all()
        return [plate_to_domain(r) for r in rows]

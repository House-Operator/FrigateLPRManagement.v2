"""User repository (SQLAlchemy async). ``count`` uses SELECT count(*)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.user import NewUser, User
from app.domain.values.enums import Role
from app.domain.values.results import EntityNotFound
from app.infrastructure.db.mappers import user_to_domain
from app.infrastructure.db.orm import UserORM


class SqlAlchemyUserRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get(self, user_id: int) -> User | None:
        row = await self._s.get(UserORM, user_id)
        return user_to_domain(row) if row else None

    async def get_by_email(self, email: str) -> User | None:
        stmt = select(UserORM).where(UserORM.email == email)
        row = (await self._s.execute(stmt)).scalar_one_or_none()
        return user_to_domain(row) if row else None

    async def list_all(self, *, limit: int = 50, offset: int = 0) -> list[User]:
        stmt = select(UserORM).order_by(UserORM.id).limit(limit).offset(offset)
        rows = (await self._s.execute(stmt)).scalars().all()
        return [user_to_domain(r) for r in rows]

    async def count(self) -> int:
        return int((await self._s.execute(select(func.count()).select_from(UserORM))).scalar_one())

    async def count_active_admins(self) -> int:
        stmt = (
            select(func.count())
            .select_from(UserORM)
            .where(UserORM.role == Role.ADMIN.value, UserORM.is_active.is_(True))
        )
        return int((await self._s.execute(stmt)).scalar_one())

    async def create(self, data: NewUser) -> User:
        row = UserORM(
            email=data.email,
            role=data.role.value,
            hashed_password=data.hashed_password,
            is_active=data.is_active,
            must_change_password=data.must_change_password,
        )
        self._s.add(row)
        await self._s.flush()
        await self._s.refresh(row)
        return user_to_domain(row)

    async def update(self, user_id: int, changes: dict[str, Any]) -> User:
        row = await self._s.get(UserORM, user_id)
        if row is None:
            raise EntityNotFound("user not found")
        for key, value in changes.items():
            setattr(row, key, value.value if isinstance(value, Role) else value)
        await self._s.flush()
        await self._s.refresh(row)
        return user_to_domain(row)

    async def delete(self, user_id: int) -> None:
        row = await self._s.get(UserORM, user_id)
        if row is not None:
            await self._s.delete(row)
            await self._s.flush()

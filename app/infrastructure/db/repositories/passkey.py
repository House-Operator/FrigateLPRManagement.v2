"""Passkey repository (SQLAlchemy async)."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.passkey import NewPasskey, Passkey
from app.infrastructure.db.mappers import passkey_to_domain
from app.infrastructure.db.orm import PasskeyORM


class SqlAlchemyPasskeyRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def get_by_credential_id(self, credential_id: str) -> Passkey | None:
        stmt = select(PasskeyORM).where(PasskeyORM.credential_id == credential_id)
        row = (await self._s.execute(stmt)).scalar_one_or_none()
        return passkey_to_domain(row) if row else None

    async def list_for_user(self, user_id: int) -> list[Passkey]:
        stmt = (
            select(PasskeyORM).where(PasskeyORM.user_id == user_id).order_by(PasskeyORM.created_at)
        )
        rows = (await self._s.execute(stmt)).scalars().all()
        return [passkey_to_domain(r) for r in rows]

    async def create(self, data: NewPasskey) -> Passkey:
        row = PasskeyORM(
            user_id=data.user_id,
            credential_id=data.credential_id,
            public_key=data.public_key,
            sign_count=data.sign_count,
            device_name=data.device_name,
        )
        self._s.add(row)
        await self._s.flush()
        await self._s.refresh(row)
        return passkey_to_domain(row)

    async def update_sign_count(self, credential_id: str, sign_count: int) -> None:
        stmt = select(PasskeyORM).where(PasskeyORM.credential_id == credential_id)
        row = (await self._s.execute(stmt)).scalar_one_or_none()
        if row is not None:
            row.sign_count = sign_count
            await self._s.flush()

    async def delete(self, passkey_id: int) -> None:
        row = await self._s.get(PasskeyORM, passkey_id)
        if row is not None:
            await self._s.delete(row)
            await self._s.flush()

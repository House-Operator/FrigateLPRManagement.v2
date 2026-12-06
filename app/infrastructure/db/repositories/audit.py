"""Audit-log repository (SQLAlchemy async)."""

from __future__ import annotations

from collections.abc import Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.audit import AuditLog, NewAuditLog
from app.domain.values.enums import AuditAction
from app.infrastructure.db.mappers import audit_to_domain
from app.infrastructure.db.orm import AuditLogORM


class SqlAlchemyAuditRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def record(self, data: NewAuditLog) -> AuditLog:
        row = AuditLogORM(
            actor_id=data.actor_id,
            action=data.action.value,
            plate_number=data.plate_number,
            recognition_id=data.recognition_id,
            notes=data.notes,
        )
        self._s.add(row)
        await self._s.flush()
        await self._s.refresh(row)
        return audit_to_domain(row)

    async def list_all(
        self, *, actions: Sequence[AuditAction] | None = None, limit: int = 50
    ) -> list[AuditLog]:
        stmt = select(AuditLogORM).order_by(AuditLogORM.created_at.desc()).limit(limit)
        if actions:
            stmt = stmt.where(AuditLogORM.action.in_([a.value for a in actions]))
        rows = (await self._s.execute(stmt)).scalars().all()
        return [audit_to_domain(r) for r in rows]

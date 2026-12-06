"""Outbox repository — idempotent per Frigate event id (ON CONFLICT DO NOTHING)."""

from __future__ import annotations

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.values.enums import OpenSource
from app.domain.values.outbox import OpenGarageCommand, OutboxEntry, OutboxStatus
from app.infrastructure.db.orm import OutboxORM


def _to_entry(row: OutboxORM) -> OutboxEntry:
    return OutboxEntry(
        id=row.id,
        command=OpenGarageCommand(
            event_id=row.event_id,
            recognition_id=row.recognition_id,
            normalized_plate=row.normalized_plate,
            cooldown_key=row.cooldown_key,
            source=OpenSource(row.source),
        ),
        status=OutboxStatus(row.status),
        attempts=row.attempts,
        created_at=row.created_at,
    )


class SqlAlchemyOutboxRepo:
    def __init__(self, session: AsyncSession) -> None:
        self._s = session

    async def enqueue(self, command: OpenGarageCommand) -> OutboxEntry:
        stmt = (
            pg_insert(OutboxORM)
            .values(
                event_id=command.event_id,
                recognition_id=command.recognition_id,
                normalized_plate=command.normalized_plate,
                cooldown_key=command.cooldown_key,
                source=command.source.value,
                status=OutboxStatus.PENDING.value,
            )
            .on_conflict_do_nothing(index_elements=["event_id"])
        )
        await self._s.execute(stmt)
        await self._s.flush()
        row = (
            await self._s.execute(select(OutboxORM).where(OutboxORM.event_id == command.event_id))
        ).scalar_one()
        return _to_entry(row)

    async def claim_pending(self, limit: int = 20) -> list[OutboxEntry]:
        # Atomically move PENDING rows to CLAIMED and return them. A crash after
        # this (before mark_done) leaves the row CLAIMED, so it is NOT re-opened
        # on restart — fail-safe for a physical actuator (v1-review C3).
        stmt = (
            select(OutboxORM)
            .where(OutboxORM.status == OutboxStatus.PENDING.value)
            .order_by(OutboxORM.id)
            .limit(limit)
            .with_for_update(skip_locked=True)
        )
        rows = list((await self._s.execute(stmt)).scalars().all())
        for row in rows:
            row.status = OutboxStatus.CLAIMED.value
        await self._s.flush()
        return [_to_entry(r) for r in rows]

    async def mark_done(self, entry_id: int) -> None:
        await self._s.execute(
            update(OutboxORM).where(OutboxORM.id == entry_id).values(status=OutboxStatus.DONE.value)
        )

    async def mark_failed(self, entry_id: int, *, dead_letter: bool = False) -> None:
        new_status = OutboxStatus.FAILED.value if dead_letter else OutboxStatus.PENDING.value
        await self._s.execute(
            update(OutboxORM)
            .where(OutboxORM.id == entry_id)
            .values(status=new_status, attempts=OutboxORM.attempts + 1)
        )

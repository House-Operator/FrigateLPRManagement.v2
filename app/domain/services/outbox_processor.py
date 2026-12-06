"""OutboxProcessor — consumes queued OpenGarage commands and drives the door.

Runs as a single supervised background task (single-writer topology). Each
command is idempotent per Frigate event id, so a crash/retry cannot double-open.
"""

from __future__ import annotations

import asyncio

from app.core.observability import dead_letters, get_logger
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.services.garage_controller import GarageController
from app.domain.values.enums import GarageActionStatus, OpenSource
from app.domain.values.outbox import OutboxEntry

_log = get_logger("outbox")

# Statuses that mean "the command was dispatched" — no retry needed.
_DISPATCHED = frozenset(
    {
        GarageActionStatus.SUCCESS,
        GarageActionStatus.PARTIAL,
        GarageActionStatus.IN_PROGRESS,
        GarageActionStatus.COOLDOWN,
        GarageActionStatus.SKIPPED,
    }
)


class OutboxProcessor:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        garage: GarageController,
        poll_interval_s: float = 0.5,
        max_attempts: int = 3,
    ) -> None:
        self._uow_factory = uow_factory
        self._garage = garage
        self._poll = poll_interval_s
        self._max_attempts = max_attempts
        self._wake = asyncio.Event()

    def nudge(self) -> None:
        """Hint that new work was enqueued (avoids waiting a full poll interval)."""
        self._wake.set()

    async def run(self, stop: asyncio.Event) -> None:
        _log.info("outbox_processor_started")
        while not stop.is_set():
            processed = await self._drain_once()
            if processed == 0:
                await self._sleep_or_wake(stop)
            self._wake.clear()
        _log.info("outbox_processor_stopped")

    async def _sleep_or_wake(self, stop: asyncio.Event) -> None:
        waiters = [asyncio.create_task(self._wake.wait()), asyncio.create_task(stop.wait())]
        try:
            await asyncio.wait(waiters, timeout=self._poll, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for w in waiters:
                w.cancel()

    async def _drain_once(self) -> int:
        async with self._uow_factory() as uow:
            pending = await uow.outbox.claim_pending(limit=20)
        if not pending:
            return 0
        for entry in pending:
            await self._handle(entry)
        return len(pending)

    async def _handle(self, entry: OutboxEntry) -> None:
        cmd = entry.command
        result = await self._garage.open(
            source=OpenSource.AUTO,
            cooldown_key=cmd.cooldown_key,
            recognition_id=cmd.recognition_id,
            normalized=cmd.normalized_plate,
        )
        async with self._uow_factory() as uow:
            if result.status in _DISPATCHED:
                await uow.outbox.mark_done(entry.id)
            elif entry.attempts + 1 >= self._max_attempts:
                dead_letters.inc()
                await uow.outbox.mark_failed(entry.id, dead_letter=True)
                _log.error("outbox_dead_letter", event_id=cmd.event_id, status=result.status.value)
            else:
                await uow.outbox.mark_failed(entry.id, dead_letter=False)
                _log.warning("outbox_retry", event_id=cmd.event_id, status=result.status.value)

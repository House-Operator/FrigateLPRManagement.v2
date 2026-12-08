"""FrigateAutoSync — the automatic triggers for Frigate plate sync (all opt-in, UI-configured).

* ``notify_plate_changed()`` — a plate was added/edited: push it to Frigate shortly after
  (debounced, so adding ten plates causes one export and at most one Frigate restart).
* ``tick()`` — called once a minute by the scheduler: runs the periodic sync in the
  configured direction when its interval has elapsed.

Settings are read from the DB on every run, so a change made in the UI (on any pod)
takes effect without a restart. Neither trigger ever raises: sync problems are logged
and the next trigger retries.
"""

from __future__ import annotations

import asyncio
from datetime import datetime

from app.core.observability import get_logger
from app.domain.models.config import FrigateConfig
from app.domain.ports.clock import Clock
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.services.frigate_sync_service import FrigateSyncService
from app.domain.values.plate_transfer import SyncStatus

_log = get_logger("frigate_auto_sync")

DEFAULT_DEBOUNCE_S = 20.0


class FrigateAutoSync:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        sync: FrigateSyncService,
        clock: Clock,
        debounce_s: float = DEFAULT_DEBOUNCE_S,
    ) -> None:
        self._uow_factory = uow_factory
        self._sync = sync
        self._clock = clock
        self._debounce_s = debounce_s
        self._armed = False  # a debounced push is queued and has not started reading yet
        self._push_task: asyncio.Task[None] | None = None
        self._last_periodic: datetime | None = None

    # -- plate added / edited -------------------------------------------------
    def notify_plate_changed(self) -> None:
        """Queue one debounced push. Safe to call from sync code; cheap when already queued."""
        if self._armed:
            return  # the queued push will pick this change up too
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no event loop (e.g. a CLI/test context): nothing to schedule on
        self._armed = True
        self._push_task = loop.create_task(self._debounced_push(), name="frigate-push-on-change")

    async def _debounced_push(self) -> None:
        try:
            await asyncio.sleep(self._debounce_s)
            self._armed = False  # changes from here on need a new push
            cfg = await self._load()
            if not cfg.push_on_plate_change:
                return
            report = await self._sync.export_to_frigate()
            self._log("plate_change", report.status, report.summary())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # never let a background push crash anything
            _log.error("frigate_push_on_change_crashed", exc_info=exc)
        finally:
            self._armed = False

    # -- periodic -------------------------------------------------------------
    async def tick(self) -> None:
        """Run the periodic sync if it is enabled and due. Call about once a minute."""
        try:
            cfg = await self._load()
            if not cfg.auto_sync_enabled:
                self._last_periodic = None  # re-enabling syncs on the next tick
                return
            now = self._clock.now()
            last = self._last_periodic
            interval_s = cfg.auto_sync_interval_minutes * 60
            if last is not None and (now - last).total_seconds() < interval_s:
                return
            self._last_periodic = now
            report = await self._sync.run_direction(cfg.auto_sync_direction)
            self._log("periodic", report.status, report.summary())
        except Exception as exc:
            _log.error("frigate_periodic_sync_crashed", exc_info=exc)

    # -- helpers --------------------------------------------------------------
    async def _load(self) -> FrigateConfig:
        async with self._uow_factory() as uow:
            return await uow.config.get_frigate()

    @staticmethod
    def _log(trigger: str, status: SyncStatus, summary: str) -> None:
        if status is SyncStatus.FAILED:
            _log.warning("frigate_auto_sync_failed", trigger=trigger, detail=summary)
        elif status is SyncStatus.OK:
            _log.info("frigate_auto_sync", trigger=trigger, summary=summary)

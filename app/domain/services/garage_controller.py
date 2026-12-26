"""GarageController — the ONE owned garage door.

Holds the cover, an ``asyncio.Lock``, the cooldown, and the single recovery
monitor as *instance* fields (v1 pushed these into module globals). Manual and
automatic opens share one serialized command path with one cooldown policy.

Key correctness properties (close v1 C3/C4/C7 and the "cracked 6% = SUCCESS" bug):
- Cooldown fails CLOSED: if the guard is unavailable, the door is NOT commanded.
- SUCCESS is reported only when the door is *fully* open (>= ``open_position``).
- Exactly one recovery monitor runs at a time (instance task, replaced on open).
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from datetime import datetime
from typing import Protocol

from app.core.observability import (
    command_latency,
    door_commands,
    get_logger,
    recovery_reopens,
)
from app.domain.models.config import EsphomeConfig
from app.domain.policies import recovery
from app.domain.policies.door import is_fully_open
from app.domain.policies.recovery import RecoveryAction, RecoveryContext
from app.domain.ports.cache import CooldownPort
from app.domain.ports.clock import Clock
from app.domain.ports.devices import GarageCoverPort
from app.domain.values.door import CoverStatus, DoorSnapshot
from app.domain.values.enums import DoorState, GarageActionStatus, OpenSource
from app.domain.values.results import (
    CooldownOutcome,
    DeviceTimeout,
    DeviceUnavailable,
    GarageResult,
    NotConfigured,
)
from app.domain.values.tuning import GarageTuning

_log = get_logger("garage")
_POLL_INTERVAL_S = 0.5


class GarageOutcomeSink(Protocol):
    """Receives the terminal outcome of an auto/manual open (updates DB+audit)."""

    async def record(
        self,
        *,
        recognition_id: int | None,
        status: GarageActionStatus,
        source: OpenSource,
        normalized: str,
        actor_id: int | None = None,
    ) -> None:
        raise NotImplementedError

    async def record_close(self, *, actor_id: int | None = None) -> None:
        raise NotImplementedError


class _NullOutcomeSink:
    async def record(self, **_: object) -> None:  # pragma: no cover
        return None

    async def record_close(self, **_: object) -> None:  # pragma: no cover
        return None


class GarageController:
    def __init__(
        self,
        *,
        cover: GarageCoverPort,
        cooldown: CooldownPort,
        tuning: GarageTuning,
        clock: Clock,
        outcome_sink: GarageOutcomeSink | None = None,
        logger: object | None = None,
    ) -> None:
        self._cover = cover
        self._cooldown = cooldown
        self._tuning = tuning
        self._clock = clock
        self._sink = outcome_sink or _NullOutcomeSink()
        self._log = logger
        self._lock = asyncio.Lock()
        self._monitor_task: asyncio.Task[None] | None = None

    # -- public API ---------------------------------------------------------
    async def open(
        self,
        *,
        source: OpenSource,
        cooldown_key: str,
        recognition_id: int | None = None,
        normalized: str = "",
        actor_id: int | None = None,
    ) -> GarageResult:
        """Open the door through the one serialized command path."""
        cd = await self._cooldown.acquire(cooldown_key, self._tuning.cooldown_ttl_s)
        if cd is CooldownOutcome.DENIED_UNAVAILABLE:
            return self._record_and_return(
                GarageResult(GarageActionStatus.FAILED, "cooldown guard unavailable (fail-closed)"),
                source,
            )
        if cd is CooldownOutcome.BLOCKED:
            return GarageResult(GarageActionStatus.COOLDOWN, "within cooldown window")

        async with self._lock:
            started = time.perf_counter()
            result = await self._issue_open(source)
            if result.status is not GarageActionStatus.NOT_CONFIGURED:
                command_latency.labels(source.value).observe(time.perf_counter() - started)
            if result.status in (GarageActionStatus.SUCCESS, GarageActionStatus.IN_PROGRESS):
                self._start_monitor(
                    source=source,
                    recognition_id=recognition_id,
                    normalized=normalized,
                    actor_id=actor_id,
                )
                # Monitor will record the terminal outcome; don't double-record here.
                return result
            await self._cooldown.release(cooldown_key)
            await self._sink.record(
                recognition_id=recognition_id,
                status=result.status,
                source=source,
                normalized=normalized,
                actor_id=actor_id,
            )
            return result

    async def manual_open(
        self, *, cooldown_key: str = "manual", actor_id: int | None = None
    ) -> GarageResult:
        _log.info("garage_manual_open_requested")
        return await self.open(
            source=OpenSource.MANUAL, cooldown_key=cooldown_key, actor_id=actor_id
        )

    async def manual_close(self, *, actor_id: int | None = None) -> GarageResult:
        _log.info("garage_manual_close_requested")
        async with self._lock:
            if not self._cover.is_configured:
                return GarageResult(GarageActionStatus.NOT_CONFIGURED, "no device")
            await self._cancel_monitor()
            try:
                await self._cover.close()
            except DeviceTimeout:
                door_commands.labels("manual", "error").inc()
                return GarageResult(GarageActionStatus.ERROR, "device timeout")
            except DeviceUnavailable:
                door_commands.labels("manual", "failed").inc()
                return GarageResult(GarageActionStatus.FAILED, "device unavailable")
            door_commands.labels("manual", "success").inc()
            await self._sink.record_close(actor_id=actor_id)
            return GarageResult(GarageActionStatus.SUCCESS, "close commanded")

    async def get_status(self) -> CoverStatus:
        return await self._cover.status()

    async def reload(self, config: EsphomeConfig) -> None:
        async with self._lock:
            await self._cancel_monitor()
            await self._cover.reload(config)

    async def aclose(self) -> None:
        await self._cancel_monitor()
        await self._cover.aclose()

    # -- command path -------------------------------------------------------
    async def _issue_open(self, source: OpenSource) -> GarageResult:
        if not self._cover.is_configured:
            return GarageResult(GarageActionStatus.NOT_CONFIGURED, "no device")
        try:
            await self._cover.open()
        except NotConfigured:
            return GarageResult(GarageActionStatus.NOT_CONFIGURED, "no device")
        except DeviceTimeout:
            door_commands.labels(source.value, "error").inc()
            return GarageResult(GarageActionStatus.ERROR, "device timeout on open")
        except DeviceUnavailable:
            door_commands.labels(source.value, "failed").inc()
            return GarageResult(GarageActionStatus.FAILED, "device unavailable")

        confirmed = await self._confirm_motion()
        if confirmed is None:
            door_commands.labels(source.value, "failed").inc()
            return GarageResult(GarageActionStatus.FAILED, "no motion confirmed")
        if is_fully_open(confirmed, self._tuning):
            door_commands.labels(source.value, "success").inc()
            return GarageResult(GarageActionStatus.SUCCESS, "fully open")
        return GarageResult(GarageActionStatus.IN_PROGRESS, "opening")

    async def _confirm_motion(self) -> DoorSnapshot | None:
        """Poll until the door reports opening/open or the confirm timeout trips."""
        start = self._clock.now()
        while True:
            try:
                snap = await self._cover.get_snapshot()
            except DeviceUnavailable:
                snap = None
            if snap is not None and (
                snap.state in (DoorState.OPENING, DoorState.OPEN)
                or (snap.position is not None and snap.position > 0)
            ):
                return snap
            if self._elapsed(start) >= self._tuning.open_confirm_timeout_s:
                return None
            await asyncio.sleep(_POLL_INTERVAL_S)

    # -- recovery monitor ---------------------------------------------------
    def _start_monitor(
        self,
        *,
        source: OpenSource,
        recognition_id: int | None,
        normalized: str,
        actor_id: int | None = None,
    ) -> None:
        # Replace any existing monitor — exactly one at a time.
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
        self._monitor_task = asyncio.create_task(
            self._monitor(
                source=source,
                recognition_id=recognition_id,
                normalized=normalized,
                actor_id=actor_id,
            ),
            name="garage-recovery-monitor",
        )
        self._monitor_task.add_done_callback(self._on_monitor_done)

    async def _monitor(
        self,
        *,
        source: OpenSource,
        recognition_id: int | None,
        normalized: str,
        actor_id: int | None = None,
    ) -> None:
        start = self._clock.now()
        attempts = 0
        last_position: int | None = None
        last_change = start
        final = GarageActionStatus.PARTIAL

        try:
            while True:
                try:
                    snap = await self._cover.get_snapshot()
                except DeviceUnavailable:
                    final = GarageActionStatus.ERROR
                    break

                if snap.position != last_position:
                    last_position = snap.position
                    last_change = self._clock.now()
                frozen = self._elapsed(last_change) >= self._tuning.stall_grace_s

                ctx = RecoveryContext(
                    snapshot=snap,
                    attempts=attempts,
                    position_frozen=frozen,
                    elapsed_s=self._elapsed(start),
                )
                action = recovery.decide(ctx, self._tuning)

                if action is RecoveryAction.DONE:
                    final = GarageActionStatus.SUCCESS
                    break
                if action is RecoveryAction.ABORT:
                    final = (
                        GarageActionStatus.SUCCESS
                        if is_fully_open(snap, self._tuning)
                        else GarageActionStatus.PARTIAL
                    )
                    break
                if action is RecoveryAction.REOPEN:
                    attempts += 1
                    recovery_reopens.inc()
                    try:
                        await self._cover.open()
                    except DeviceUnavailable:
                        final = GarageActionStatus.ERROR
                        break
                    last_change = self._clock.now()
                await asyncio.sleep(_POLL_INTERVAL_S)
            await self._emit(final, source, recognition_id, normalized, actor_id)
        except asyncio.CancelledError:
            # Cancelled before the outcome was recorded: still emit it, shielded from
            # the cancellation, then let the cancellation propagate.
            with contextlib.suppress(Exception):
                await asyncio.shield(
                    self._emit(final, source, recognition_id, normalized, actor_id)
                )
            raise

    async def _emit(
        self,
        final: GarageActionStatus,
        source: OpenSource,
        recognition_id: int | None,
        normalized: str,
        actor_id: int | None = None,
    ) -> None:
        door_commands.labels(source.value, final.value).inc()
        await self._sink.record(
            recognition_id=recognition_id,
            status=final,
            source=source,
            normalized=normalized,
            actor_id=actor_id,
        )

    def _on_monitor_done(self, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None and self._log is not None:  # pragma: no cover
            self._log.error("garage_monitor_failed", exc_info=exc)  # type: ignore[attr-defined]

    async def _cancel_monitor(self) -> None:
        if self._monitor_task is not None and not self._monitor_task.done():
            self._monitor_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._monitor_task
        self._monitor_task = None

    def _record_and_return(self, result: GarageResult, source: OpenSource) -> GarageResult:
        door_commands.labels(source.value, result.status.value).inc()
        return result

    def _elapsed(self, since: datetime) -> float:
        return (self._clock.now() - since).total_seconds()

"""GarageController — the safety-critical invariants (v2 §8).

Covers: SUCCESS only when fully open; fail-CLOSED cooldown; exactly one physical
OPEN under concurrent calls; comms-stall REOPEN bounded by max attempts; idle
partial stop is not overridden.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from tests.fakes import FakeCooldown, FakeCover

from app.domain.services import garage_controller as gc_module
from app.domain.services.garage_controller import GarageController
from app.domain.values.door import DoorSnapshot
from app.domain.values.enums import DoorState, GarageActionStatus, OpenSource
from app.domain.values.results import CooldownOutcome


async def _drain(controller: GarageController) -> None:
    """Wait for the (single) recovery monitor task to finish."""
    task = controller._monitor_task
    if task is not None:
        await task


class AutoClock:
    """Advances a little on every read so monitor timeouts are reached fast."""

    def __init__(self, step_s: float = 0.3) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)
        self._step = timedelta(seconds=step_s)

    def now(self) -> datetime:
        self._now += self._step
        return self._now


class RecordingSink:
    def __init__(self) -> None:
        self.records: list[tuple[int | None, GarageActionStatus, OpenSource]] = []

    async def record(self, *, recognition_id, status, source, normalized, actor_id=None) -> None:  # type: ignore[no-untyped-def]
        self.records.append((recognition_id, status, source))

    async def record_close(self, *, actor_id=None) -> None:  # type: ignore[no-untyped-def]
        pass


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    # Patch the module pacing constant (not a global singleton) so tests are fast.
    monkeypatch.setattr(gc_module, "_POLL_INTERVAL_S", 0.0)


def _controller(cover, cooldown, tuning, sink=None):  # type: ignore[no-untyped-def]
    return GarageController(
        cover=cover,
        cooldown=cooldown,
        tuning=tuning,
        clock=AutoClock(),
        outcome_sink=sink,
    )


async def test_success_only_when_fully_open(tuning):  # type: ignore[no-untyped-def]
    cover = FakeCover([DoorSnapshot(DoorState.OPEN, 100, True)])
    sink = RecordingSink()
    controller = _controller(cover, FakeCooldown(), tuning, sink)
    result = await controller.open(source=OpenSource.AUTO, cooldown_key="k", recognition_id=7)
    await _drain(controller)
    assert result.status is GarageActionStatus.SUCCESS
    assert cover.open_calls == 1
    assert sink.records and sink.records[-1][1] is GarageActionStatus.SUCCESS


async def test_cooldown_fail_closed_denies_actuator(tuning):  # type: ignore[no-untyped-def]
    cover = FakeCover([DoorSnapshot(DoorState.OPEN, 100, True)])
    cooldown = FakeCooldown(outcome=CooldownOutcome.DENIED_UNAVAILABLE)
    controller = _controller(cover, cooldown, tuning)
    result = await controller.open(source=OpenSource.AUTO, cooldown_key="k")
    assert result.status is GarageActionStatus.FAILED
    assert cover.open_calls == 0  # the door was NOT commanded


async def test_cooldown_blocked_skips(tuning):  # type: ignore[no-untyped-def]
    cover = FakeCover([DoorSnapshot(DoorState.OPEN, 100, True)])
    cooldown = FakeCooldown(outcome=CooldownOutcome.BLOCKED)
    controller = _controller(cover, cooldown, tuning)
    result = await controller.open(source=OpenSource.AUTO, cooldown_key="k")
    assert result.status is GarageActionStatus.COOLDOWN
    assert cover.open_calls == 0


async def test_concurrent_opens_produce_exactly_one_physical_open(tuning):  # type: ignore[no-untyped-def]
    cover = FakeCover([DoorSnapshot(DoorState.OPEN, 100, True)])
    cooldown = FakeCooldown()  # real NX semantics: first acquires, rest blocked
    controller = _controller(cover, cooldown, tuning)
    results = await asyncio.gather(
        controller.open(source=OpenSource.AUTO, cooldown_key="plate:1"),
        controller.open(source=OpenSource.AUTO, cooldown_key="plate:1"),
        controller.open(source=OpenSource.AUTO, cooldown_key="plate:1"),
    )
    await _drain(controller)
    statuses = {r.status for r in results}
    assert cover.open_calls == 1  # exactly one physical OPEN
    assert GarageActionStatus.COOLDOWN in statuses


async def test_idle_partial_stop_is_not_overridden(tuning):  # type: ignore[no-untyped-def]
    # Door opens to 50% then idles (travel-limit / obstruction / manual STOP).
    cover = FakeCover([DoorSnapshot(DoorState.OPEN, 50, True)])
    sink = RecordingSink()
    controller = _controller(cover, FakeCooldown(), tuning, sink)
    await controller.open(source=OpenSource.AUTO, cooldown_key="k", recognition_id=1)
    await _drain(controller)
    # Never re-commanded (reopen_on_idle_stall defaults False); terminal = PARTIAL.
    assert cover.open_calls == 1
    assert sink.records[-1][1] is GarageActionStatus.PARTIAL


async def test_comms_stall_reopens_bounded(tuning):  # type: ignore[no-untyped-def]
    # Opener reports OPENING but position frozen => comms stall => bounded REOPENs.
    cover = FakeCover([DoorSnapshot(DoorState.OPENING, 20, True)])
    controller = _controller(cover, FakeCooldown(), tuning)
    await controller.open(source=OpenSource.AUTO, cooldown_key="k")
    await _drain(controller)
    # 1 initial open + up to max_recovery_attempts (2) reopens.
    assert cover.open_calls <= 1 + tuning.max_recovery_attempts
    assert cover.open_calls >= 2  # at least one recovery reopen happened


async def test_not_configured_returns_not_configured(tuning):  # type: ignore[no-untyped-def]
    cover = FakeCover(configured=False)
    controller = _controller(cover, FakeCooldown(), tuning)
    result = await controller.open(source=OpenSource.AUTO, cooldown_key="k")
    assert result.status is GarageActionStatus.NOT_CONFIGURED
    assert cover.open_calls == 0

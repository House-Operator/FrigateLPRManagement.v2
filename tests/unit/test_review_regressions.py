"""Regression tests for the adversarial-review findings (v1-review C1/C2/C8).

These lock in the fixes so the safety/correctness guarantees can't silently
regress.
"""

from __future__ import annotations

import asyncio

import pytest
from tests.fakes import FakeCache, FakeCooldown, FakeCover, FakeUnitOfWorkFactory
from tests.unit.test_garage_controller import AutoClock, RecordingSink

from app.core.security import hash_password
from app.domain.models.user import NewUser
from app.domain.policies.normalize import normalize_plate
from app.domain.services import garage_controller as gc_module
from app.domain.services.garage_controller import GarageController
from app.domain.services.plate_service import PlateService
from app.domain.values.door import DoorSnapshot
from app.domain.values.enums import DoorState, GarageActionStatus, OpenSource, Role
from app.domain.values.plate import NOT_MONITORED
from app.domain.values.results import DeviceUnavailable


def _admin() -> NewUser:
    return NewUser(
        email="admin@example.com", role=Role.ADMIN, hashed_password=hash_password("x" * 12)
    )


@pytest.fixture(autouse=True)
def _fast_poll(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(gc_module, "_POLL_INTERVAL_S", 0.0)


class _FailThenOpenCover(FakeCover):
    """First open() raises (transient device blip); later opens succeed."""

    def __init__(self) -> None:
        super().__init__([DoorSnapshot(DoorState.OPEN, 100, True)])
        self._failed_once = False

    async def open(self) -> None:
        if not self._failed_once:
            self._failed_once = True
            raise DeviceUnavailable("transient blip")
        await super().open()


async def test_cooldown_released_on_failed_open_allows_retry(tuning) -> None:  # type: ignore[no-untyped-def]
    """C1/C10: a failed open must NOT hold the cooldown, so the retry re-commands."""
    cover = _FailThenOpenCover()
    cooldown = FakeCooldown()
    controller = GarageController(cover=cover, cooldown=cooldown, tuning=tuning, clock=AutoClock())

    first = await controller.open(source=OpenSource.AUTO, cooldown_key="plate:1")
    assert first.status is GarageActionStatus.FAILED
    assert "plate:1" in getattr(cooldown, "released", [])  # cooldown was released

    # The retry (same key) can now re-acquire and genuinely open the door.
    second = await controller.open(source=OpenSource.AUTO, cooldown_key="plate:1")
    task = controller._monitor_task
    if task:
        await task
    assert second.status in (GarageActionStatus.SUCCESS, GarageActionStatus.IN_PROGRESS)
    assert cover.open_calls == 1  # the one successful physical open


async def test_monitor_records_outcome_when_superseded(tuning) -> None:  # type: ignore[no-untyped-def]
    """C2: a monitor cancelled by a newer open still records a terminal outcome."""
    # Door keeps reporting OPENING (monitor stays in WAIT), so it is still running
    # when we cancel it via manual_close.
    cover = FakeCover([DoorSnapshot(DoorState.OPENING, 10, True)])
    sink = RecordingSink()
    tuning_no_reopen = tuning
    controller = GarageController(
        cover=cover,
        cooldown=FakeCooldown(),
        tuning=tuning_no_reopen,
        clock=AutoClock(),
        outcome_sink=sink,
    )
    await controller.open(source=OpenSource.AUTO, cooldown_key="plate:9", recognition_id=42)
    await asyncio.sleep(0)  # let the monitor start
    await controller.manual_close()  # cancels the running monitor
    # The superseded monitor still recorded a terminal outcome for recognition 42.
    assert any(r[0] == 42 for r in sink.records)


async def test_plate_create_clears_negative_cache() -> None:
    """C8: creating a monitored plate clears its negative-cache entry."""
    cache = FakeCache()
    uow_factory = FakeUnitOfWorkFactory()
    normalized = normalize_plate("NEW-CAR-1")
    await cache.store_negative(normalized, 86_400)
    assert await cache.get(normalized) is NOT_MONITORED  # masked

    # Seed an admin and create the plate through the service.
    async with uow_factory() as uow:
        admin = await uow.users.create(_admin())
    service = PlateService(uow_factory=uow_factory, cache=cache)
    await service.create(admin, plate_number="NEW-CAR-1", owner_name="Owner")

    assert await cache.get(normalized) is None  # negative entry cleared

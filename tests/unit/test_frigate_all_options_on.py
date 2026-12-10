"""All three automatic options ON, real Frigate client, fake Frigate HTTP server:
Frigate is restarted exactly when plates were really added to its config — never otherwise."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime

from tests.fakes import FakeCache, FakeClock, FakeUnitOfWorkFactory
from tests.unit.test_frigate_sync import CONFIG, _client, _FakeFrigate

from app.domain.models.plate import PlateUpdate
from app.domain.models.user import User
from app.domain.services.frigate_auto_sync import FrigateAutoSync
from app.domain.services.frigate_sync_service import FrigateSyncService
from app.domain.services.plate_service import PlateService
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.values.enums import Role, SyncDirection

ADMIN = User(
    id=1,
    email="a@example.com",
    role=Role.ADMIN,
    is_active=True,
    hashed_password="x",
    must_change_password=False,
    created_at=datetime(2026, 1, 1, tzinfo=UTC),
)


async def test_restart_happens_only_when_plates_are_actually_added() -> None:
    fake = _FakeFrigate(CONFIG)  # Frigate already knows Wife'sCar / ABC-1234
    uow, clock = FakeUnitOfWorkFactory(), FakeClock()
    uow.db.frigate = replace(
        uow.db.frigate,
        frigate_base_url="http://frigate:5000",
        auto_sync_enabled=True,  # option 3: sync on a schedule...
        auto_sync_direction=SyncDirection.BOTH,
        auto_sync_interval_minutes=1,
        push_on_plate_change=True,  # option 1: push a plate shortly after add/edit
        restart_after_change=True,  # option 2: restart Frigate when plates were added
    )
    base = PlateService(uow_factory=uow, cache=FakeCache())
    sync = FrigateSyncService(
        uow_factory=uow,
        transfer=PlateTransferService(uow_factory=uow, plates=base, clock=clock),
        frigate=_client(fake),  # the REAL client against a fake Frigate HTTP API
    )
    auto = FrigateAutoSync(uow_factory=uow, sync=sync, clock=clock, debounce_s=0.0)
    plates = PlateService(uow_factory=uow, cache=FakeCache(), on_change=auto.notify_plate_changed)

    def restarts() -> int:
        return sum(1 for option, _ in fake.saves if option == "restart") + fake.restarts

    async def push() -> None:
        assert auto._push_task is not None
        await auto._push_task

    # 1. Scheduled sync, DB empty: Frigate's plate is imported; nothing to add => NO restart.
    await auto.tick()
    assert fake.saves == [] and restarts() == 0

    # 2. Same again after the interval, nothing changed anywhere => still no restart.
    clock.advance(61)
    await auto.tick()
    assert fake.saves == [] and restarts() == 0

    # 3. A plate is edited without changing what Frigate needs (owner name only) => no restart.
    stored = next(p for p in uow.db.plates.values() if p.normalized_plate_number == "ABC1234")
    await plates.update(ADMIN, stored.id, PlateUpdate(owner_name="someone else"))
    await push()
    assert fake.saves == [] and restarts() == 0

    # 4. A genuinely NEW plate => exactly one save with save_option=restart.
    await plates.create(ADMIN, plate_number="CB8789PE", owner_name="o", allowed_labels=("bmwx1",))
    await push()
    assert [option for option, _ in fake.saves] == ["restart"] and restarts() == 1
    assert "CB8789PE" in fake.saves[0][1]

    # 5. Another scheduled run + a no-op edit afterwards: still just the one restart.
    clock.advance(61)
    await auto.tick()
    stored = next(p for p in uow.db.plates.values() if p.normalized_plate_number == "CB8789PE")
    await plates.update(ADMIN, stored.id, PlateUpdate(apartment="12"))
    await push()
    assert restarts() == 1 and len(fake.saves) == 1

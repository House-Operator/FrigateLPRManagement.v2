"""Restart-after-change, sync direction and the automatic triggers (push-on-change, schedule)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from tests.fakes import FakeCache, FakeClock, FakeUnitOfWorkFactory

from app.domain.models.config import FrigateConfig
from app.domain.models.plate import PlateUpdate
from app.domain.models.user import User
from app.domain.policies.known_plates import missing_known_plates
from app.domain.services.frigate_auto_sync import FrigateAutoSync
from app.domain.services.frigate_sync_service import FrigateSyncService
from app.domain.services.plate_service import PlateService
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.values.enums import AuditAction, Role, SyncDirection
from app.domain.values.plate_transfer import SyncStatus
from app.domain.values.results import FrigateSyncError


class _Frigate:
    def __init__(self, known: dict[str, tuple[str, ...]] | None = None) -> None:
        self.known = dict(known or {})
        self.reads = 0
        self.adds: list[bool] = []  # restart flag of each add()
        self.restarts = 0
        self.fail = False

    is_configured = True

    async def read(self) -> dict[str, tuple[str, ...]]:
        if self.fail:
            raise FrigateSyncError("down")
        self.reads += 1
        return dict(self.known)

    async def add(self, wanted: Mapping[str, Sequence[str]], *, restart: bool = False) -> int:
        self.adds.append(restart)
        missing = missing_known_plates(self.known, wanted)
        for label, plates in missing.items():
            self.known[label] = (*self.known.get(label, ()), *plates)
        return sum(len(v) for v in missing.values())

    async def restart(self) -> None:
        if self.fail:
            raise FrigateSyncError("down")
        self.restarts += 1


class _Rig:
    def __init__(self, frigate: _Frigate | None = None, *, debounce_s: float = 0.0) -> None:
        self.uow = FakeUnitOfWorkFactory()
        self.clock = FakeClock()
        self.frigate = frigate or _Frigate()
        self.sync_svc: FrigateSyncService
        self.auto = FrigateAutoSync(
            uow_factory=self.uow,
            sync=self._build_sync(),
            clock=self.clock,
            debounce_s=debounce_s,
        )
        self.plates = PlateService(
            uow_factory=self.uow, cache=FakeCache(), on_change=self.auto.notify_plate_changed
        )

    def _build_sync(self) -> FrigateSyncService:
        plates = PlateService(uow_factory=self.uow, cache=FakeCache())
        transfer = PlateTransferService(uow_factory=self.uow, plates=plates, clock=self.clock)
        self.sync_svc = FrigateSyncService(
            uow_factory=self.uow, transfer=transfer, frigate=self.frigate
        )
        return self.sync_svc

    def configure(self, **changes: object) -> None:
        self.uow.db.frigate = replace(self.uow.db.frigate, **changes)  # type: ignore[arg-type]

    async def add_plate(self, number: str = "CB8789PE", label: str = "bmwx1") -> None:
        admin: User = await _admin(self.uow)
        await self.plates.create(
            admin, plate_number=number, owner_name="o", allowed_labels=(label,)
        )

    async def settle(self) -> None:
        if self.auto._push_task is not None:
            await self.auto._push_task


async def _admin(_: FakeUnitOfWorkFactory) -> User:
    return User(
        id=1,
        email="admin@example.com",
        role=Role.ADMIN,
        is_active=True,
        hashed_password="x",
        must_change_password=False,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


# -- restart after change ------------------------------------------------------
async def test_sync_restarts_frigate_only_when_enabled_and_plates_were_added() -> None:
    rig = _Rig()
    await rig.add_plate()

    off = await rig.sync_svc.export_to_frigate()  # restart_after_change is off by default
    assert off.exported == 1 and not off.restarted and rig.frigate.adds == [False]

    rig.configure(restart_after_change=True)
    await rig.add_plate("EA8919AE", "neighbors")
    on = await rig.sync_svc.export_to_frigate()
    assert on.exported == 1 and on.restarted and rig.frigate.adds[-1] is True
    assert "Frigate restarted" in on.summary()


async def test_nothing_added_means_no_restart_flag_effect() -> None:
    rig = _Rig()
    rig.configure(restart_after_change=True)
    await rig.add_plate()
    await rig.sync_svc.export_to_frigate()
    again = await rig.sync_svc.export_to_frigate()  # Frigate already has it
    assert again.exported == 0 and not again.restarted


async def test_importing_from_frigate_never_restarts_it() -> None:
    rig = _Rig(_Frigate({"neighbors": ("EA8919AE",)}))
    rig.configure(restart_after_change=True)
    report = await rig.sync_svc.import_from_frigate()
    assert report.imported is not None and report.imported.created == 1
    assert not report.restarted and rig.frigate.adds == [] and rig.frigate.restarts == 0


async def test_manual_restart_reports_and_audits() -> None:
    rig = _Rig()
    report = await rig.sync_svc.restart_frigate(actor_id=7)
    assert report.status is SyncStatus.OK and report.restarted
    assert report.summary() == "Frigate restart requested"
    assert rig.frigate.restarts == 1
    assert [a.action for a in rig.uow.db.audit] == [AuditAction.FRIGATE_RESTARTED]


async def test_manual_restart_fails_soft() -> None:
    rig = _Rig()
    rig.frigate.fail = True
    report = await rig.sync_svc.restart_frigate()
    assert report.status is SyncStatus.FAILED and not rig.uow.db.audit


# -- direction -----------------------------------------------------------------
@pytest.mark.parametrize(
    ("direction", "imports", "exports"),
    [
        (SyncDirection.BOTH, True, True),
        (SyncDirection.TO_FRIGATE, False, True),
        (SyncDirection.FROM_FRIGATE, True, False),
    ],
)
async def test_run_direction_moves_data_only_the_configured_way(
    direction: SyncDirection, imports: bool, exports: bool
) -> None:
    rig = _Rig(_Frigate({"neighbors": ("EA8919AE",)}))
    await rig.add_plate()  # DB-only
    await rig.sync_svc.run_direction(direction)
    in_db = {p.normalized_plate_number for p in rig.uow.db.plates.values()}
    assert ("EA8919AE" in in_db) is imports
    assert ("bmwx1" in rig.frigate.known) is exports


# -- push on plate change (debounced) ------------------------------------------
async def test_plate_added_is_pushed_and_restarts_when_configured() -> None:
    rig = _Rig()
    rig.configure(push_on_plate_change=True, restart_after_change=True)
    await rig.add_plate()
    await rig.settle()
    assert rig.frigate.known == {"bmwx1": ("CB8789PE",)}
    assert rig.frigate.adds == [True]


async def test_several_quick_changes_cause_one_push_and_one_restart() -> None:
    rig = _Rig(debounce_s=0.05)
    rig.configure(push_on_plate_change=True, restart_after_change=True)
    for number in ("AA1111AA", "BB2222BB", "CC3333CC"):
        await rig.add_plate(number)
    await rig.settle()
    assert len(rig.frigate.adds) == 1  # one export => one restart
    assert rig.frigate.known["bmwx1"] == ("AA1111AA", "BB2222BB", "CC3333CC")


async def test_a_change_after_the_push_started_is_not_lost() -> None:
    rig = _Rig()
    rig.configure(push_on_plate_change=True)
    await rig.add_plate("AA1111AA")
    await rig.settle()
    await rig.add_plate("BB2222BB")
    await rig.settle()
    assert rig.frigate.known["bmwx1"] == ("AA1111AA", "BB2222BB")


async def test_push_on_change_is_off_by_default() -> None:
    rig = _Rig()
    await rig.add_plate()
    await rig.settle()
    assert rig.frigate.adds == [] and rig.frigate.known == {}


async def test_push_failure_is_logged_not_raised_and_a_later_change_retries() -> None:
    rig = _Rig()
    rig.configure(push_on_plate_change=True)
    rig.frigate.fail = True
    await rig.add_plate("AA1111AA")
    await rig.settle()  # must not raise
    rig.frigate.fail = False
    await rig.add_plate("BB2222BB")
    await rig.settle()
    assert rig.frigate.known["bmwx1"] == ("AA1111AA", "BB2222BB")


def test_notify_without_a_running_loop_is_a_noop() -> None:
    rig = _Rig()
    rig.auto.notify_plate_changed()  # plain sync call, no loop: must not raise
    assert rig.auto._push_task is None and not rig.auto._armed


# -- periodic ------------------------------------------------------------------
async def test_tick_does_nothing_when_disabled() -> None:
    rig = _Rig()
    await rig.auto.tick()
    assert rig.frigate.reads == 0 and rig.frigate.adds == []


async def test_tick_runs_on_the_configured_interval_and_direction() -> None:
    rig = _Rig(_Frigate({"neighbors": ("EA8919AE",)}))
    rig.configure(
        auto_sync_enabled=True,
        auto_sync_direction=SyncDirection.FROM_FRIGATE,
        auto_sync_interval_minutes=10,
    )
    await rig.auto.tick()  # first tick after enabling runs straight away
    assert rig.frigate.reads == 1 and rig.frigate.adds == []  # import only

    rig.clock.advance(5 * 60)
    await rig.auto.tick()  # not due yet
    assert rig.frigate.reads == 1

    rig.clock.advance(5 * 60)
    await rig.auto.tick()  # 10 min elapsed
    assert rig.frigate.reads == 2


async def test_disabling_then_enabling_syncs_again_immediately() -> None:
    rig = _Rig()
    rig.configure(auto_sync_enabled=True)
    await rig.auto.tick()
    assert rig.frigate.reads == 1
    rig.configure(auto_sync_enabled=False)
    await rig.auto.tick()
    rig.configure(auto_sync_enabled=True)
    await rig.auto.tick()
    assert rig.frigate.reads == 2


async def test_tick_never_raises_when_frigate_is_down() -> None:
    rig = _Rig()
    rig.frigate.fail = True
    rig.configure(auto_sync_enabled=True)
    await rig.auto.tick()  # sync reports FAILED; nothing propagates


async def test_plate_service_notifies_on_create_and_update_only() -> None:
    calls: list[int] = []
    uow = FakeUnitOfWorkFactory()
    svc = PlateService(uow_factory=uow, cache=FakeCache(), on_change=lambda: calls.append(1))
    admin = await _admin(uow)
    plate = await svc.create(admin, plate_number="AB1234", owner_name="o", allowed_labels=("x",))
    assert calls == [1]
    await svc.update(admin, plate.id, PlateUpdate(owner_name="p"))
    assert calls == [1, 1]
    await svc.delete(admin, plate.id)  # deletions are not propagated to Frigate
    assert calls == [1, 1]


def test_frigate_config_defaults_are_all_off() -> None:
    cfg = FrigateConfig()
    assert not (cfg.auto_sync_enabled or cfg.push_on_plate_change or cfg.restart_after_change)
    assert cfg.auto_sync_direction is SyncDirection.BOTH and cfg.auto_sync_interval_minutes == 15

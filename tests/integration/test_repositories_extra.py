"""Remaining repositories (users, plates, config, passkeys, audit, outbox) on a REAL Postgres."""

from __future__ import annotations

import pytest
from tests.conftest import require_database_url
from tests.integration.test_repositories import real_stack

from app.domain.models.audit import NewAuditLog
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.models.passkey import NewPasskey
from app.domain.models.plate import NewPlate
from app.domain.models.user import NewUser
from app.domain.values.enums import AuditAction, OpenSource, Role, SyncDirection
from app.domain.values.outbox import OpenGarageCommand
from app.domain.values.results import EntityNotFound, PlateAlreadyExists
from app.domain.values.tuning import CameraFilter

pytestmark = pytest.mark.integration


def _user(email: str, role: Role = Role.VIEWER, *, active: bool = True) -> NewUser:
    return NewUser(email=email, role=role, hashed_password="x", is_active=active)


async def test_user_repository_crud_and_admin_count() -> None:
    async with real_stack(require_database_url()) as uow_factory:
        async with uow_factory() as uow:
            admin = await uow.users.create(_user("a@example.com", Role.ADMIN))
            await uow.users.create(_user("b@example.com", Role.ADMIN, active=False))
            viewer = await uow.users.create(_user("c@example.com"))

        async with uow_factory() as uow:
            assert (await uow.users.get(admin.id)) == admin
            assert (await uow.users.get_by_email("c@example.com")) == viewer
            result = await uow.users.get(424242)
            assert result is None
            result = await uow.users.get_by_email("nobody@example.com")
            assert result is None
            result = await uow.users.count()
            assert result == 3
            assert await uow.users.count_active_admins() == 1  # the inactive admin is excluded
            assert [u.id for u in await uow.users.list_all(limit=2)] == [admin.id, admin.id + 1]
            assert [u.id for u in await uow.users.list_all(limit=5, offset=2)] == [viewer.id]

        async with uow_factory() as uow:
            promoted = await uow.users.update(
                viewer.id, {"role": Role.OPERATOR, "is_active": False}
            )
            assert (promoted.role, promoted.is_active) == (Role.OPERATOR, False)
            with pytest.raises(EntityNotFound):
                await uow.users.update(424242, {"is_active": True})
            await uow.users.delete(viewer.id)
            await uow.users.delete(viewer.id)  # deleting twice is a no-op
        async with uow_factory() as uow:
            result = await uow.users.get(viewer.id)
            assert result is None


async def test_plate_repository_queries_update_and_delete() -> None:
    async with real_stack(require_database_url()) as uow_factory:
        async with uow_factory() as uow:
            owner = await uow.users.create(_user("owner@example.com"))
            one = await uow.plates.create(
                NewPlate(
                    plate_number="CA 1 A",
                    normalized_plate_number="CA1A",
                    owner_name="One",
                    allowed_labels=("audi", "bmw"),
                    user_owner_id=owner.id,
                )
            )
            two = await uow.plates.create(
                NewPlate(
                    plate_number="CA 2 B",
                    normalized_plate_number="CA2B",
                    owner_name="Two",
                    enabled=False,
                )
            )

        async with uow_factory() as uow:
            assert (await uow.plates.get(one.id)) == one
            result = await uow.plates.get(424242)
            assert result is None
            result = await uow.plates.get_by_normalized("NOPE")
            assert result is None
            result = await uow.plates.count()
            assert result == 2
            result = await uow.plates.count(owner_id=owner.id)
            assert result == 1
            assert [p.id for p in await uow.plates.list_all(owner_id=owner.id)] == [one.id]
            assert {p.id for p in await uow.plates.list_all(limit=1, offset=0)} <= {one.id, two.id}
            assert [p.id for p in await uow.plates.all_enabled()] == [one.id]
            assert [p.id for p in await uow.plates.all()] == [one.id, two.id]

        async with uow_factory() as uow:
            changed = await uow.plates.update(
                one.id, {"owner_name": "Renamed", "allowed_labels": ("volvo",), "apartment": "9"}
            )
            assert changed.owner_name == "Renamed"
            assert changed.allowed_labels == ("volvo",)
            with pytest.raises(EntityNotFound):
                await uow.plates.update(424242, {"owner_name": "x"})

        with pytest.raises(PlateAlreadyExists):
            async with uow_factory() as uow:
                await uow.plates.update(two.id, {"normalized_plate_number": "CA1A"})

        async with uow_factory() as uow:
            await uow.plates.delete(two.id)
            await uow.plates.delete(two.id)  # idempotent
        async with uow_factory() as uow:
            result = await uow.plates.get(two.id)
            assert result is None


async def test_config_repository_defaults_roundtrip_and_secret_semantics() -> None:
    async with real_stack(require_database_url()) as uow_factory:
        async with uow_factory() as uow:  # rows are created lazily with defaults
            resp = await uow.config.get_mqtt()
            assert resp.host == ""
            resp = await uow.config.get_frigate()
            assert resp.cameras == ()
            resp = await uow.config.get_esphome()
            assert resp.api_key is None

        async with uow_factory() as uow:
            await uow.config.set_mqtt(
                MqttConfig(enabled=True, host="mq", port=8883, username="u", password="pw")
            )
            await uow.config.set_frigate(
                FrigateConfig(
                    recognition_topic="t/x",
                    frigate_base_url="http://f:5000",
                    cameras=(CameraFilter(name="gate", min_score=0.8),),
                    global_min_score=0.4,
                    auto_sync_enabled=True,
                    auto_sync_direction=SyncDirection.TO_FRIGATE,
                    auto_sync_interval_minutes=20,
                    push_on_plate_change=True,
                    restart_after_change=True,
                )
            )
            await uow.config.set_esphome(
                EsphomeConfig(host="door", api_key="key-1", device_name="g", cover_entity_key=7)
            )

        async with uow_factory() as uow:
            mqtt = await uow.config.get_mqtt()
            assert (mqtt.host, mqtt.port, mqtt.password) == ("mq", 8883, "pw")
            frigate = await uow.config.get_frigate()
            assert frigate.cameras == (CameraFilter(name="gate", min_score=0.8),)
            assert frigate.auto_sync_direction is SyncDirection.TO_FRIGATE
            esphome = await uow.config.get_esphome()
            assert (esphome.api_key, esphome.cover_entity_key) == ("key-1", 7)

        # Write-only secrets: omitting (None) preserves, "" clears.
        async with uow_factory() as uow:
            await uow.config.set_mqtt(MqttConfig(enabled=True, host="mq2", password=None))
            await uow.config.set_esphome(EsphomeConfig(host="door2", api_key=None))
        async with uow_factory() as uow:
            resp = await uow.config.get_mqtt()
            assert resp.password == "pw"
            resp = await uow.config.get_esphome()
            assert resp.api_key == "key-1"
            await uow.config.set_esphome(EsphomeConfig(host="door2", api_key=""))
        async with uow_factory() as uow:
            resp = await uow.config.get_esphome()
            assert resp.api_key is None


async def test_passkey_repository_lifecycle() -> None:
    async with real_stack(require_database_url()) as uow_factory:
        async with uow_factory() as uow:
            user = await uow.users.create(_user("pk@example.com"))
            first = await uow.passkeys.create(
                NewPasskey(user_id=user.id, credential_id="cred-1", public_key="pk1", sign_count=1)
            )
            await uow.passkeys.create(
                NewPasskey(
                    user_id=user.id,
                    credential_id="cred-2",
                    public_key="pk2",
                    sign_count=0,
                    device_name="phone",
                )
            )
        async with uow_factory() as uow:
            assert (await uow.passkeys.get_by_credential_id("cred-1")) == first
            result = await uow.passkeys.get_by_credential_id("missing")
            assert result is None
            assert [p.credential_id for p in await uow.passkeys.list_for_user(user.id)] == [
                "cred-1",
                "cred-2",
            ]
            await uow.passkeys.update_sign_count("cred-1", 42)
            await uow.passkeys.update_sign_count("missing", 1)  # unknown credential: no-op
        async with uow_factory() as uow:
            updated = await uow.passkeys.get_by_credential_id("cred-1")
            assert updated is not None
            assert updated.sign_count == 42
            await uow.passkeys.delete(first.id)
            await uow.passkeys.delete(first.id)
        async with uow_factory() as uow:
            assert [p.credential_id for p in await uow.passkeys.list_for_user(user.id)] == [
                "cred-2"
            ]


async def test_audit_repository_filters_by_action_and_limits() -> None:
    async with real_stack(require_database_url()) as uow_factory:
        async with uow_factory() as uow:
            for action in (
                AuditAction.GARAGE_OPEN_MANUAL,
                AuditAction.PLATE_CREATED,
                AuditAction.GARAGE_CLOSE_MANUAL,
            ):
                await uow.audit.record(NewAuditLog(action=action, plate_number="X1", notes="n"))
        async with uow_factory() as uow:
            everything = await uow.audit.list_all()
            assert len(everything) == 3
            garage = await uow.audit.list_all(actions=AuditAction.garage_actions())
            assert {a.action for a in garage} == {
                AuditAction.GARAGE_OPEN_MANUAL,
                AuditAction.GARAGE_CLOSE_MANUAL,
            }
            assert len(await uow.audit.list_all(limit=1)) == 1


async def test_outbox_claim_done_and_failure_paths() -> None:
    async with real_stack(require_database_url()) as uow_factory:

        def command(n: int) -> OpenGarageCommand:
            return OpenGarageCommand(
                event_id=f"ev-{n}",
                recognition_id=n,
                normalized_plate=f"P{n}",
                cooldown_key=f"plate:{n}",
                source=OpenSource.AUTO,
            )

        async with uow_factory() as uow:
            entries = [await uow.outbox.enqueue(command(n)) for n in range(3)]
        async with uow_factory() as uow:
            claimed = await uow.outbox.claim_pending(limit=10)
            assert [e.id for e in claimed] == [e.id for e in entries]
            reclaimed = await uow.outbox.claim_pending(limit=10)
            assert reclaimed == []  # already CLAIMED
        async with uow_factory() as uow:
            await uow.outbox.mark_done(entries[0].id)
            await uow.outbox.mark_failed(entries[1].id)  # retryable: back to PENDING
            await uow.outbox.mark_failed(entries[2].id, dead_letter=True)
        async with uow_factory() as uow:
            again = await uow.outbox.claim_pending(limit=10)
            assert [e.id for e in again] == [entries[1].id]
            assert again[0].attempts == 1

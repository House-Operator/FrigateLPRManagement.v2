"""Security primitives, auth/user service edge cases, outcome sink and the container entrypoint."""

from __future__ import annotations

import sys
from typing import Any

import jwt
import pytest
from tests.fakes import FakeUnitOfWorkFactory

import app.db_migrate as db_migrate
import app.entrypoint as entrypoint
from app.core.security import (
    JWTCodec,
    WeakPasswordError,
    hash_password,
    monotonic_now,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from app.domain.models.user import NewUser
from app.domain.services.auth import AuthService
from app.domain.services.outcome import RecognitionOutcomeSink
from app.domain.services.user_service import UserService
from app.domain.values.enums import AuditAction, GarageActionStatus, OpenSource, Role
from app.domain.values.results import (
    AuthenticationError,
    EntityNotFound,
    PasswordPolicyViolation,
    PermissionDenied,
)

pytestmark = pytest.mark.unit

GOOD = "a-sufficiently-long-pass"


# ----------------------------------------------------------------------- security
@pytest.mark.parametrize("bad", ["short", "x" * 500, "password"])
def test_weak_passwords_are_rejected(bad: str) -> None:
    # "changeme"/"password" are also too short; long enough ones hit the denylist branch.
    with pytest.raises(WeakPasswordError):
        validate_password_strength(bad)


def test_common_password_denylist_applies_even_when_long_enough(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("app.core.security.MIN_PASSWORD_LENGTH", 4)
    with pytest.raises(WeakPasswordError, match="too common"):
        validate_password_strength("PassWord")
    validate_password_strength(GOOD)


def test_hash_and_verify_roundtrip_and_malformed_hash() -> None:
    hashed = hash_password(GOOD)
    assert hashed != GOOD
    assert verify_password(hashed, GOOD) is True
    assert verify_password(hashed, "wrong-password-xx") is False
    assert verify_password("not-a-hash", GOOD) is False  # malformed hash is a plain mismatch
    assert needs_rehash(hashed) is False
    assert needs_rehash("not-a-hash") is False


def test_jwt_codec_roundtrip_expiry_and_tamper() -> None:
    codec = JWTCodec("k" * 40)
    now = monotonic_now()
    token = codec.encode({"sub": "7"}, ttl_s=60, now=now)
    assert codec.decode(token)["sub"] == "7"
    with pytest.raises(jwt.InvalidSignatureError):
        JWTCodec("z" * 40).decode(token)
    expired = codec.encode({"sub": "7"}, ttl_s=-10, now=now)
    with pytest.raises(jwt.ExpiredSignatureError):
        codec.decode(expired)


# -------------------------------------------------------------------- auth service
async def _user(uow_factory: FakeUnitOfWorkFactory, email: str, role: Role, **kw: Any) -> Any:
    async with uow_factory() as uow:
        return await uow.users.create(
            NewUser(email=email, role=role, hashed_password=hash_password(GOOD), **kw)
        )


async def test_authenticate_rejects_inactive_unknown_and_oversized(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    service = AuthService(uow_factory=uow_factory)
    await _user(uow_factory, "off@example.com", Role.VIEWER, is_active=False)
    for email, password in [
        ("off@example.com", GOOD),  # deactivated account
        ("ghost@example.com", GOOD),  # unknown account
        ("x@example.com", "p" * 5000),  # oversized password never reaches argon2
        ("e" * 400 + "@example.com", GOOD),  # oversized email never reaches the audit log
    ]:
        with pytest.raises(AuthenticationError):
            await service.authenticate(email, password, client_ip="10.0.0.1")
    async with uow_factory() as uow:
        failures = await uow.audit.list_all(actions=[AuditAction.LOGIN_FAILURE])
    assert len(failures) == 2  # only the two that reached the database layer
    assert any("ip=10.0.0.1" in (f.notes or "") for f in failures)


async def test_reauthenticate_checks_current_password(uow_factory: FakeUnitOfWorkFactory) -> None:
    service = AuthService(uow_factory=uow_factory)
    user = await _user(uow_factory, "re@example.com", Role.ADMIN)
    await service.reauthenticate(user.id, GOOD)
    with pytest.raises(AuthenticationError):
        await service.reauthenticate(user.id, "wrong-password-xx", client_ip="10.1.1.1")
    with pytest.raises(AuthenticationError):
        await service.reauthenticate(user.id, "p" * 5000)
    with pytest.raises(AuthenticationError):
        await service.reauthenticate(424242, GOOD)  # unknown user


async def test_change_password_policy_unknown_user_logout_and_load(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    service = AuthService(uow_factory=uow_factory)
    user = await _user(uow_factory, "pw@example.com", Role.OPERATOR)
    with pytest.raises(PasswordPolicyViolation):
        await service.change_password(user.id, "short")
    with pytest.raises(EntityNotFound):
        await service.change_password(424242, GOOD + "!")
    assert (await service.load_user(user.id)) is not None
    result = await service.load_user(424242)
    assert result is None
    await service.record_logout(user.id)
    await service.record_logout(424242)  # unknown id is still audited, without notes
    async with uow_factory() as uow:
        logouts = await uow.audit.list_all(actions=[AuditAction.LOGOUT])
    assert len(logouts) == 2


async def test_bootstrap_refuses_weak_operator_password(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    service = AuthService(uow_factory=uow_factory)
    with pytest.raises(PasswordPolicyViolation):
        await service.bootstrap_admin("admin@example.com", "short")
    result = await service.bootstrap_admin("admin@example.com", GOOD)
    assert result is not None
    again = await service.bootstrap_admin("again@example.com", GOOD)
    assert again is None  # idempotent


# -------------------------------------------------------------------- user service
async def test_user_service_guards(uow_factory: FakeUnitOfWorkFactory) -> None:
    service = UserService(uow_factory=uow_factory)
    admin = await _user(uow_factory, "boss@example.com", Role.ADMIN)
    viewer = await _user(uow_factory, "v@example.com", Role.VIEWER)

    assert {u.id for u in await service.list(admin)} == {admin.id, viewer.id}
    with pytest.raises(PermissionDenied):
        await service.list(viewer)
    with pytest.raises(PasswordPolicyViolation):
        await service.create(admin, email="n@example.com", password="short", role=Role.VIEWER)
    created = await service.create(
        admin, email="  New@Example.com ", password=GOOD, role=Role.OPERATOR
    )
    assert created.email == "new@example.com"
    assert created.must_change_password is True

    with pytest.raises(EntityNotFound):
        await service.update(admin, 424242, role=Role.VIEWER)
    with pytest.raises(EntityNotFound):
        await service.delete(admin, 424242)
    resp = await service.update(admin, viewer.id, is_active=False)
    assert resp.is_active is False
    # Reactivating / re-promoting never trips the last-admin guard.
    assert (
        await service.update(admin, viewer.id, is_active=True, role=Role.ADMIN)
    ).role is Role.ADMIN
    await service.delete(admin, viewer.id)  # a second admin exists, so this one may go


# ------------------------------------------------------------------ outcome sink
async def test_outcome_sink_audits_only_successful_opens(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    sink = RecognitionOutcomeSink(uow_factory=uow_factory)
    await sink.record(
        recognition_id=None,
        status=GarageActionStatus.SUCCESS,
        source=OpenSource.AUTO,
        normalized="CA1234AB",
    )
    await sink.record(
        recognition_id=None,
        status=GarageActionStatus.SUCCESS,
        source=OpenSource.MANUAL,
        normalized="",
        actor_id=5,
    )
    await sink.record(
        recognition_id=None,
        status=GarageActionStatus.FAILED,
        source=OpenSource.AUTO,
        normalized="CA1234AB",
    )
    await sink.record_close(actor_id=5)
    async with uow_factory() as uow:
        rows = await uow.audit.list_all()
    actions = sorted(r.action.value for r in rows)
    assert actions == sorted(
        [
            AuditAction.GARAGE_OPEN_AUTO.value,
            AuditAction.GARAGE_OPEN_MANUAL.value,
            AuditAction.GARAGE_CLOSE_MANUAL.value,
        ]
    )  # the failed attempt is not audited as an open


# --------------------------------------------------------------------- entrypoint
def test_entrypoint_migrates_then_execs_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(entrypoint, "run_migrations", lambda: calls.append("migrate"))
    monkeypatch.setattr(entrypoint.os, "execvp", lambda f, a: calls.append((f, a)))
    monkeypatch.delenv("RUN_MIGRATIONS", raising=False)
    monkeypatch.setattr(sys, "argv", ["entrypoint", "lpr-web", "--port", "8000"])
    entrypoint.main()
    assert calls == ["migrate", ("lpr-web", ["lpr-web", "--port", "8000"])]


def test_entrypoint_can_skip_migrations_and_requires_a_command(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[Any] = []
    monkeypatch.setattr(entrypoint, "run_migrations", lambda: calls.append("migrate"))
    monkeypatch.setattr(entrypoint.os, "execvp", lambda f, a: calls.append((f, a)))
    monkeypatch.setenv("RUN_MIGRATIONS", "false")
    monkeypatch.setattr(sys, "argv", ["entrypoint", "lpr-ingest"])
    entrypoint.main()
    assert calls == [("lpr-ingest", ["lpr-ingest"])]

    monkeypatch.setattr(sys, "argv", ["entrypoint"])
    with pytest.raises(SystemExit, match="no command"):
        entrypoint.main()


def test_db_migrate_run_configures_logging_and_migrates(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    async def fake_migrate() -> None:
        seen.append("migrate")

    monkeypatch.setattr(db_migrate, "migrate", fake_migrate)
    monkeypatch.setattr(db_migrate, "configure_logging", lambda debug: seen.append(f"log:{debug}"))
    db_migrate.run()
    assert seen[0].startswith("log:")
    assert seen[1] == "migrate"

"""Server-side sessions, passkey-required policy, login throttle, key derivation."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.fakes import FakeUnitOfWorkFactory

from app.core.security import derive_key
from app.domain.models.user import NewUser, User
from app.domain.policies.session import effective_user
from app.domain.services.auth import AuthService
from app.domain.services.login_throttle import LoginThrottle
from app.domain.services.session_service import SessionService
from app.domain.values.enums import Role
from app.domain.values.results import AuthenticationError
from app.domain.values.session import AuthMethod, SessionData


def _user(uid: int, role: Role, *, active: bool = True) -> User:
    return User(
        id=uid,
        email=f"u{uid}@example.com",
        role=role,
        is_active=active,
        hashed_password="x",
        must_change_password=False,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


class _Store:
    def __init__(self) -> None:
        self.data: dict[str, SessionData] = {}
        self.tickets: dict[str, tuple[str, str]] = {}
        self._n = 0

    async def create(self, user_id: int, method: AuthMethod, ttl_s: int) -> str:
        self._n += 1
        sid = f"sid-{self._n}"
        self.data[sid] = SessionData(user_id, method)
        return sid

    async def get(self, session_id: str) -> SessionData | None:
        return self.data.get(session_id)

    async def revoke(self, session_id: str) -> None:
        self.data.pop(session_id, None)

    async def revoke_all_for_user(self, user_id: int) -> None:
        self.data = {k: v for k, v in self.data.items() if v.user_id != user_id}

    async def issue_handoff(self, session_id: str, browser_id: str, ttl_s: int) -> str:
        ticket = f"ticket-{len(self.tickets) + 1}"
        self.tickets[ticket] = (session_id, browser_id)
        return ticket

    async def redeem_handoff(self, ticket: str) -> tuple[str, str] | None:
        return self.tickets.pop(ticket, None)


# -- policy -----------------------------------------------------------------
@pytest.mark.parametrize("role", [Role.OPERATOR, Role.ADMIN])
def test_password_session_caps_privileged_roles(role: Role) -> None:
    user, restricted = effective_user(
        _user(1, role), AuthMethod.PASSWORD, require_passkey_for_privileged=True
    )
    assert (user.role, restricted) == (Role.VIEWER, True)


def test_passkey_viewer_and_disabled_policy_are_unrestricted() -> None:
    admin = _user(1, Role.ADMIN)
    assert effective_user(admin, AuthMethod.PASSKEY, require_passkey_for_privileged=True) == (
        admin,
        False,
    )
    viewer = _user(2, Role.VIEWER)
    assert effective_user(viewer, AuthMethod.PASSWORD, require_passkey_for_privileged=True) == (
        viewer,
        False,
    )
    assert effective_user(admin, AuthMethod.PASSWORD, require_passkey_for_privileged=False) == (
        admin,
        False,
    )


# -- service ----------------------------------------------------------------
def _svc(uow: FakeUnitOfWorkFactory, store: _Store, *, require: bool = True) -> SessionService:
    return SessionService(
        store=store, uow_factory=uow, ttl_s=60, require_passkey_for_privileged=require
    )


async def _seed(uow: FakeUnitOfWorkFactory, role: Role = Role.ADMIN) -> User:
    async with uow() as u:
        return await u.users.create(
            NewUser(
                email="a@example.com",
                role=role,
                hashed_password="x",
                is_active=True,
                must_change_password=False,
            )
        )


async def test_start_always_issues_a_new_id_and_revokes_the_old_one() -> None:
    uow, store = FakeUnitOfWorkFactory(), _Store()
    user, svc = await _seed(uow), None
    svc = _svc(uow, store)
    first = await svc.start(user, AuthMethod.PASSWORD)
    second = await svc.start(user, AuthMethod.PASSWORD, replace_session_id=first)
    assert first != second
    assert await svc.resolve(first) is None  # old id is dead (no fixation)
    assert await svc.resolve(second) is not None


async def test_resolve_applies_policy_and_tracks_live_user_state() -> None:
    uow, store = FakeUnitOfWorkFactory(), _Store()
    user = await _seed(uow)
    svc = _svc(uow, store)
    pw = await svc.start(user, AuthMethod.PASSWORD)
    pk = await svc.start(user, AuthMethod.PASSKEY)
    r_pw, r_pk = await svc.resolve(pw), await svc.resolve(pk)
    assert r_pw and r_pw.restricted and r_pw.user.role is Role.VIEWER
    assert r_pk and not r_pk.restricted and r_pk.user.role is Role.ADMIN

    async with uow() as u:  # deactivate -> every session dies on next request
        await u.users.update(user.id, {"is_active": False})
    assert await svc.resolve(pk) is None
    assert pk not in store.data  # and the record is cleaned up


async def test_unknown_or_missing_ids_resolve_to_none_and_end_all_revokes() -> None:
    uow, store = FakeUnitOfWorkFactory(), _Store()
    user = await _seed(uow)
    svc = _svc(uow, store)
    assert await svc.resolve(None) is None and await svc.resolve("nope") is None
    a, b = await svc.start(user, AuthMethod.PASSWORD), await svc.start(user, AuthMethod.PASSKEY)
    await svc.end_all(user.id)
    assert await svc.resolve(a) is None and await svc.resolve(b) is None


# -- login throttle ---------------------------------------------------------
class _CountingLimiter:
    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def allow(self, key: str, limit: int, window_s: float) -> bool:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] <= limit

    async def min_interval(self, key: str, interval_s: float) -> bool:
        return True


def _throttle() -> LoginThrottle:
    return LoginThrottle(
        _CountingLimiter(),
        per_account_ip_per_minute=3,
        per_ip_per_minute=10,
        per_account_per_hour=6,
    )


async def test_attacker_cannot_lock_out_the_real_user_from_their_ip() -> None:
    t = _throttle()
    for _ in range(3):
        assert await t.allow_password_attempt("6.6.6.6", "victim@example.com")
    assert not await t.allow_password_attempt("6.6.6.6", "victim@example.com")  # attacker blocked
    assert await t.allow_password_attempt("1.2.3.4", "victim@example.com")  # victim's IP is not


async def test_per_ip_and_per_account_ceilings() -> None:
    t = _throttle()
    # one IP spraying many accounts hits the per-IP cap
    results = [await t.allow_password_attempt("9.9.9.9", f"a{i}@x.io") for i in range(12)]
    assert results[:10] == [True] * 10 and results[10:] == [False, False]
    # distributed guessing at one account hits the hourly cap regardless of IP
    t2 = _throttle()
    res = [await t2.allow_password_attempt(f"10.0.0.{i}", "t@x.io") for i in range(8)]
    assert res[:6] == [True] * 6 and res[6:] == [False, False]


async def test_passkey_begin_is_throttled() -> None:
    t = _throttle()
    assert [await t.allow_passkey_begin("1.1.1.1", 2) for _ in range(3)] == [True, True, False]


# -- auth input bounds ------------------------------------------------------
async def test_authenticate_rejects_oversized_input_before_hashing() -> None:
    svc = AuthService(uow_factory=FakeUnitOfWorkFactory())
    with pytest.raises(AuthenticationError):
        await svc.authenticate("a@example.com", "x" * 10_000)
    with pytest.raises(AuthenticationError):
        await svc.authenticate("a" * 300 + "@example.com", "pw")


async def test_failed_login_audit_records_source_and_is_bounded() -> None:
    uow = FakeUnitOfWorkFactory()
    svc = AuthService(uow_factory=uow)
    with pytest.raises(AuthenticationError):
        await svc.authenticate("nobody@example.com", "wrong", client_ip="203.0.113.7")
    note = uow.db.audit[-1].notes or ""
    assert "nobody@example.com" in note and "ip=203.0.113.7" in note and len(note) <= 500


# -- key derivation ---------------------------------------------------------
def test_derive_key_is_deterministic_and_purpose_bound() -> None:
    a1, a2 = derive_key("s" * 40, "api-session-cookie"), derive_key("s" * 40, "api-session-cookie")
    assert a1 == a2 and len(a1) == 64
    assert a1 != derive_key("s" * 40, "nicegui-storage")
    assert a1 != derive_key("t" * 40, "api-session-cookie")
    assert "s" * 40 not in a1


# -- UI login handoff (cookie rotation) ---------------------------------------
def _service() -> SessionService:
    return SessionService(
        store=_Store(),
        uow_factory=FakeUnitOfWorkFactory(),
        ttl_s=60,
        require_passkey_for_privileged=False,
    )


async def test_handoff_ticket_is_single_use() -> None:
    svc = _service()
    ticket = await svc.issue_handoff("sid-1", "browser-a")
    assert await svc.redeem_handoff(ticket, "browser-a") == "sid-1"
    assert await svc.redeem_handoff(ticket, "browser-a") is None


async def test_handoff_ticket_only_works_from_the_issuing_browser() -> None:
    svc = _service()
    ticket = await svc.issue_handoff("sid-1", "browser-a")
    assert await svc.redeem_handoff(ticket, "browser-b") is None  # login-CSRF / forwarded link
    assert await svc.redeem_handoff(ticket, "browser-a") is None  # and it is burned either way


async def test_handoff_rejects_unknown_ticket_and_missing_browser_id() -> None:
    svc = _service()
    assert await svc.redeem_handoff("nope", "browser-a") is None
    ticket = await svc.issue_handoff("sid-1", "")
    assert await svc.redeem_handoff(ticket, "") is None  # an empty id never matches

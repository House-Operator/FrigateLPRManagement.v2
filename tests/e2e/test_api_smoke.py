"""End-to-end smoke test against the real ASGI app.

Needs Postgres + Redis (skips via ``require_database_url()`` when DATABASE_URL
is unset). We bootstrap the admin with a known ``ADMIN_PASSWORD`` set in the
environment BEFORE ``app.main`` is imported (the password is otherwise
generated and only printed to logs), run migrations, then drive the HTTP API
through ``httpx.AsyncClient`` over an in-process ASGI transport. Cookies are
persisted per client, so a logged-in client keeps its session.
"""

from __future__ import annotations

import base64
import json
import os
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
from asgi_lifespan import LifespanManager
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient, MockTransport, Request, Response
from tests.conftest import require_database_url

from app.domain.models.config import FrigateConfig
from app.domain.values.session import AuthMethod

if TYPE_CHECKING:
    from types import ModuleType

pytestmark = pytest.mark.e2e

ADMIN_EMAIL = "e2e-admin@example.com"
ADMIN_PASSWORD = "e2e-smoke-pass-123"
NEW_ADMIN_PASSWORD = "e2e-rotated-pass-456"
BASE_URL = "http://testserver"


@pytest.fixture
def app_main(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    """Set required env, then import ``app.main`` lazily so the singleton app
    (built at import time) reads our bootstrap admin + dev config."""
    require_database_url()  # skips the whole test when DATABASE_URL is unset

    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("ADMIN_EMAIL", ADMIN_EMAIL)
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PASSWORD)
    monkeypatch.setenv("SECRET_KEY", "e2e-secret-key-e2e-secret-key-e2e-secret-key-0123456789")
    if not os.environ.get("ENCRYPTION_KEY"):
        monkeypatch.setenv("ENCRYPTION_KEY", Fernet.generate_key().decode())
    # Cookie must NOT be Secure, or httpx won't send it back over plain http.
    monkeypatch.setenv("COOKIE_SECURE", "false")
    # Existing CRUD tests use a password session; the passkey requirement is exercised
    # explicitly (and switched on per-test) in the session-security tests below.
    monkeypatch.setenv("REQUIRE_PASSKEY_FOR_PRIVILEGED", "false")
    monkeypatch.setenv("SNAPSHOT_DIR", os.environ.get("SNAPSHOT_DIR", "/tmp/snapshots"))

    # Imported lazily, AFTER env is set, so the module-level app picks it up.
    from app.core.settings import get_settings  # noqa: PLC0415

    get_settings.cache_clear()  # drop any cached settings from a prior import
    import app.main as main  # noqa: PLC0415

    return main


@pytest.fixture
async def running_app(app_main: ModuleType) -> AsyncIterator[object]:
    """Reset the schema, migrate, then run the app's startup/shutdown lifespan.

    The schema is dropped first so the e2e run is deterministic regardless of
    what an earlier suite (e.g. integration) left behind — including a stale
    ``alembic_version`` stamp with the tables dropped.
    """
    from sqlalchemy import text  # noqa: PLC0415

    from app.core.settings import get_settings  # noqa: PLC0415
    from app.infrastructure.db.engine import build_engine  # noqa: PLC0415

    engine = build_engine(get_settings())
    async with engine.begin() as conn:
        await conn.execute(text("DROP SCHEMA public CASCADE"))
        await conn.execute(text("CREATE SCHEMA public"))
    await engine.dispose()

    import app.db_migrate as db_migrate  # noqa: PLC0415

    await db_migrate.migrate()

    app = app_main.app
    async with LifespanManager(app):
        # Rate-limit counters / sessions live in Redis and would leak between tests.
        await app.state.container.redis.flushdb()
        yield app


def _client(app: object) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL)


async def test_health_live(running_app: object) -> None:
    async with _client(running_app) as client:
        resp = await client.get("/health/live")
    assert resp.status_code == 200


async def test_unauthenticated_plates_is_401(running_app: object) -> None:
    # A fresh client has no session cookie, so protected reads must be rejected.
    async with _client(running_app) as client:
        resp = await client.get("/api/v1/plates")
    assert resp.status_code == 401


async def test_admin_login_and_plate_crud(running_app: object) -> None:
    async with _client(running_app) as client:
        # Login establishes a session cookie that the client persists.
        login = await client.post(
            "/api/v1/auth/login",
            json={"email": ADMIN_EMAIL, "password": ADMIN_PASSWORD},
        )
        assert login.status_code == 200, login.text
        assert client.cookies, "login should set a session cookie"
        logged_in = login.json()
        assert logged_in["email"] == ADMIN_EMAIL
        assert logged_in["role"] == "admin"

        # The session is now usable for authenticated reads.
        me = await client.get("/api/v1/auth/me")
        assert me.status_code == 200, me.text
        assert me.json()["email"] == ADMIN_EMAIL

        # Bootstrap admin starts with must_change_password; rotate it (reads are
        # not blocked by it, but exercise the endpoint for a realistic flow).
        if me.json()["must_change_password"]:
            changed = await client.post(
                "/api/v1/auth/change-password",
                json={"new_password": NEW_ADMIN_PASSWORD},
            )
            assert changed.status_code == 200, changed.text
            assert changed.json()["must_change_password"] is False

        # Create a plate (admin satisfies the operator requirement).
        created = await client.post(
            "/api/v1/plates",
            json={"plate_number": "E2E-SMOKE-1", "owner_name": "E2E Owner"},
        )
        assert created.status_code == 201, created.text
        plate = created.json()
        assert plate["plate_number"] == "E2E-SMOKE-1"
        plate_id = plate["id"]

        # List should contain the plate we just created.
        listing = await client.get("/api/v1/plates")
        assert listing.status_code == 200, listing.text
        page = listing.json()
        assert page["total"] >= 1
        assert any(item["id"] == plate_id for item in page["items"])


# ---------------------------------------------------------------------------
# Session / auth hardening
# ---------------------------------------------------------------------------
async def _login(client: AsyncClient, password: str = ADMIN_PASSWORD) -> object:
    return await client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": password}
    )


async def _login_and_rotate(client: AsyncClient) -> None:
    """Login and clear the bootstrap must-change flag (so other endpoints open up)."""
    assert (await _login(client)).status_code == 200  # type: ignore[attr-defined]
    done = await client.post(
        "/api/v1/auth/change-password", json={"new_password": NEW_ADMIN_PASSWORD}
    )
    assert done.status_code == 200, done.text


async def test_password_only_session_is_capped_to_viewer(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    sessions = running_app.state.container.sessions  # type: ignore[attr-defined]
    monkeypatch.setattr(sessions, "_require_passkey", True)
    async with _client(running_app) as client:
        login = await _login(client)
        assert login.status_code == 200, login.text  # type: ignore[attr-defined]
        body = login.json()  # type: ignore[attr-defined]
        assert body["role"] == "viewer" and body["restricted"] is True
        assert body["auth_method"] == "password"
        await client.post("/api/v1/auth/change-password", json={"new_password": NEW_ADMIN_PASSWORD})
        assert (await client.get("/api/v1/plates")).status_code == 200  # read is fine
        write = await client.post(
            "/api/v1/plates", json={"plate_number": "AB123", "owner_name": ""}
        )
        assert write.status_code == 403  # operator/admin actions need a passkey session
        assert (await client.get("/api/v1/users")).status_code == 403
        assert (await client.post("/api/v1/garage/open")).status_code == 403


async def test_logout_revokes_the_session_server_side(running_app: object) -> None:
    async with _client(running_app) as client:
        await _login_and_rotate(client)
        stolen = dict(client.cookies)
        assert (await client.post("/api/v1/auth/logout")).status_code == 204
    # Replaying the pre-logout cookie must fail: the record is gone server-side.
    async with _client(running_app) as thief:
        thief.cookies.update(stolen)
        assert (await thief.get("/api/v1/auth/me")).status_code == 401


async def test_password_change_revokes_other_sessions(running_app: object) -> None:
    async with _client(running_app) as a, _client(running_app) as b:
        await _login_and_rotate(a)  # session A (rotated password)
        assert (await _login(b, NEW_ADMIN_PASSWORD)).status_code == 200  # type: ignore[attr-defined]
        assert (await b.get("/api/v1/auth/me")).status_code == 200
        changed = await a.post(
            "/api/v1/auth/change-password", json={"new_password": "another-strong-pass-789"}
        )
        assert changed.status_code == 200
        assert (await a.get("/api/v1/auth/me")).status_code == 200  # A re-issued
        assert (await b.get("/api/v1/auth/me")).status_code == 401  # B revoked


async def test_login_issues_a_fresh_session_id(running_app: object) -> None:
    async with _client(running_app) as client:
        await _login_and_rotate(client)
        first = dict(client.cookies)
        assert (await _login(client, NEW_ADMIN_PASSWORD)).status_code == 200  # type: ignore[attr-defined]
        assert dict(client.cookies) != first  # new id, not the old one re-used
    async with _client(running_app) as replay:
        replay.cookies.update(first)
        assert (await replay.get("/api/v1/auth/me")).status_code == 401  # old id revoked


async def test_login_is_throttled_per_account_and_ip(running_app: object) -> None:
    async with _client(running_app) as client:
        codes = [(await _login(client, f"wrong-password-{i}")).status_code for i in range(7)]  # type: ignore[attr-defined]
    assert codes[:5] == [401] * 5  # 5/min per (account, IP)
    assert codes[5:] == [429, 429]


async def test_oversized_login_input_is_rejected(running_app: object) -> None:
    async with _client(running_app) as client:
        resp = await client.post(
            "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": "x" * 100_000}
        )
    assert resp.status_code == 422


# ---------------------------------------------------------------------------
# Exposure
# ---------------------------------------------------------------------------
async def test_metrics_requires_token_and_is_hidden_without_one(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = running_app.state.container.settings  # type: ignore[attr-defined]
    async with _client(running_app) as client:
        monkeypatch.setattr(settings, "metrics_token", "s3cret-metrics-token")
        assert (await client.get("/metrics")).status_code == 401
        bad = await client.get("/metrics", headers={"Authorization": "Bearer nope"})
        assert bad.status_code == 401
        ok = await client.get("/metrics", headers={"Authorization": "Bearer s3cret-metrics-token"})
        assert ok.status_code == 200

        monkeypatch.setattr(settings, "metrics_token", None)
        monkeypatch.setattr(settings, "app_env", "prod")  # no token + prod => endpoint absent
        assert (await client.get("/metrics")).status_code == 404


async def test_public_health_endpoints_leak_nothing(running_app: object) -> None:
    async with _client(running_app) as client:
        ready = await client.get("/health/ready")
        status_ = await client.get("/health/status")
    assert ready.content == b""  # bodyless: status code only
    assert set(status_.json()) == {"operational"}  # no version, no component map


async def test_security_headers_are_present(running_app: object) -> None:
    async with _client(running_app) as client:
        headers = (await client.get("/health/live")).headers
    for name in (
        "x-frame-options",
        "x-content-type-options",
        "strict-transport-security",
        "permissions-policy",
        "cross-origin-opener-policy",
        "cross-origin-resource-policy",
    ):
        assert name in headers, name


# ---------------------------------------------------------------------------
# UI login hand-off: the session cookie (and NiceGUI's browser id) is replaced
# ---------------------------------------------------------------------------
def _cookie_payload(client: AsyncClient) -> dict[str, object]:
    raw = client.cookies.get("session")
    assert raw, "no session cookie"
    return json.loads(base64.b64decode(raw.split(".")[0]))  # type: ignore[no-any-return]


async def _ticket_for(app: object, browser_id: str) -> str:
    container = app.state.container  # type: ignore[attr-defined]
    user = await container.auth.authenticate(ADMIN_EMAIL, ADMIN_PASSWORD)
    sid = await container.sessions.start(user, AuthMethod.PASSWORD)
    return await container.sessions.issue_handoff(sid, browser_id)


async def test_ui_handoff_replaces_cookie_and_browser_id(running_app: object) -> None:
    async with _client(running_app) as client:
        await client.get("/login")  # what a visitor (or a cookie-planting attacker) starts with
        planted_id = _cookie_payload(client)["id"]
        assert isinstance(planted_id, str)
        ticket = await _ticket_for(running_app, planted_id)

        done = await client.get("/auth/establish", params={"t": ticket, "next": "/"})
        assert done.status_code == 303 and done.headers["location"] == "/"
        assert "sid" in _cookie_payload(client)
        assert "id" not in _cookie_payload(client)  # old browser id dropped
        assert (await client.get("/api/v1/auth/me")).status_code == 200  # session is live

        await client.get("/login")  # next NiceGUI request mints a fresh browser id
        assert _cookie_payload(client)["id"] != planted_id
        assert "sid" in _cookie_payload(client)  # ...and the session survives it


async def test_ui_handoff_ticket_is_single_use(running_app: object) -> None:
    async with _client(running_app) as client:
        await client.get("/login")
        ticket = await _ticket_for(running_app, str(_cookie_payload(client)["id"]))
        assert (await client.get("/auth/establish", params={"t": ticket})).headers[
            "location"
        ] == "/"
        async with _client(running_app) as replay:
            await replay.get("/login")
            again = await replay.get("/auth/establish", params={"t": ticket})
            assert again.headers["location"] == "/login"
            assert "sid" not in _cookie_payload(replay)


async def test_ui_handoff_ticket_is_bound_to_the_issuing_browser(running_app: object) -> None:
    async with _client(running_app) as victim, _client(running_app) as attacker:
        await attacker.get("/login")
        await victim.get("/login")
        ticket = await _ticket_for(running_app, str(_cookie_payload(attacker)["id"]))
        # The attacker's ticket, replayed from the victim's browser, must not log it in.
        forced = await victim.get("/auth/establish", params={"t": ticket})
        assert forced.headers["location"] == "/login"
        assert "sid" not in _cookie_payload(victim)
        assert (await victim.get("/api/v1/auth/me")).status_code == 401


async def test_ui_handoff_does_not_redirect_off_site(running_app: object) -> None:
    async with _client(running_app) as client:
        await client.get("/login")
        ticket = await _ticket_for(running_app, str(_cookie_payload(client)["id"]))
        done = await client.get(
            "/auth/establish", params={"t": ticket, "next": "https://evil.example/"}
        )
        assert done.headers["location"] == "/"


async def test_ui_logout_clear_drops_the_session_cookie(running_app: object) -> None:
    async with _client(running_app) as client:
        await client.get("/login")
        ticket = await _ticket_for(running_app, str(_cookie_payload(client)["id"]))
        await client.get("/auth/establish", params={"t": ticket})
        assert "sid" in _cookie_payload(client)
        cleared = await client.get("/auth/clear", params={"next": "/login"})
        assert cleared.headers["location"] == "/login"
        assert client.cookies.get("session") is None  # emptied session => cookie deleted
        assert (await client.get("/api/v1/auth/me")).status_code == 401


async def test_http_metrics_use_route_templates_in_the_real_app(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The middleware must see FastAPI/NiceGUI route templates (not raw paths, not 'unmatched')."""
    settings = running_app.state.container.settings  # type: ignore[attr-defined]
    monkeypatch.setattr(settings, "metrics_token", "s3cret-metrics-token")
    async with _client(running_app) as client:
        assert (await client.get("/api/v1/auth/me")).status_code == 401
        assert (await client.get("/api/v1/plates/12345")).status_code == 401
        assert (await client.get("/login")).status_code == 200
        assert (await client.get("/definitely/not/a/route")).status_code == 404
        scraped = await client.get(
            "/metrics", headers={"Authorization": "Bearer s3cret-metrics-token"}
        )
    body = scraped.text
    assert 'route="/api/v1/auth/me"' in body
    assert 'route="/api/v1/plates/{plate_id}"' in body
    assert 'route="/login"' in body
    assert 'route="unmatched"' in body
    assert "/api/v1/plates/12345" not in body  # raw path never becomes a label
    assert "lpr_door_command_seconds" in body
    assert "lpr_plate_last_seen_timestamp_seconds" in body or "lpr_recognitions_total" in body
    # Datastore statistics are gathered at scrape time from the real Postgres + Redis.
    assert "lpr_db_up 1.0" in body
    assert "lpr_redis_up 1.0" in body
    assert 'lpr_db_table_rows{table="plate_recognitions"}' in body
    assert 'lpr_service_up{service="db"} 1.0' in body


# ---------------------------------------------------------------------------
# Frigate sync settings, restart, and push-on-plate-change
# ---------------------------------------------------------------------------
async def test_frigate_sync_settings_round_trip_and_validation(running_app: object) -> None:
    async with _client(running_app) as client:
        await _login_and_rotate(client)
        body = {
            "auto_sync_enabled": True,
            "auto_sync_direction": "to_frigate",
            "auto_sync_interval_minutes": 30,
            "push_on_plate_change": True,
            "restart_after_change": True,
        }
        saved = await client.put("/api/v1/config/frigate", json=body)  # no URL => no live check
        assert saved.status_code == 200, saved.text
        got = (await client.get("/api/v1/config/frigate")).json()
        assert {k: got[k] for k in body} == body

        for bad in (
            {"auto_sync_interval_minutes": 0},
            {"auto_sync_interval_minutes": 5000},
            {"auto_sync_direction": "sideways"},
        ):
            assert (await client.put("/api/v1/config/frigate", json=bad)).status_code == 422


async def test_restart_endpoint_needs_admin_and_a_configured_frigate(running_app: object) -> None:
    async with _client(running_app) as anon:
        assert (await anon.post("/api/v1/plates/frigate/restart")).status_code == 401
    async with _client(running_app) as client:
        await _login_and_rotate(client)
        resp = await client.post("/api/v1/plates/frigate/restart")
        assert resp.status_code == 200, resp.text
        assert resp.json()["status"] == "skipped"  # no Frigate URL configured


async def test_adding_a_plate_pushes_to_frigate_and_restarts_it(running_app: object) -> None:
    saves: list[tuple[str, str]] = []

    def fake_frigate(request: Request) -> Response:
        if request.url.path == "/api/config/raw":
            return Response(200, text="lpr:\n  known_plates: {}\n")
        if request.url.path == "/api/config/save":
            saves.append((request.url.params["save_option"], request.content.decode()))
            return Response(200, json={"success": True})
        return Response(404)

    container = running_app.state.container  # type: ignore[attr-defined]
    container.frigate_known_plates._transport = MockTransport(fake_frigate)
    container.frigate_auto_sync._debounce_s = 0.0
    async with container.uow_factory() as uow:
        await uow.config.set_frigate(
            FrigateConfig(
                frigate_base_url="http://frigate.test:5000",
                push_on_plate_change=True,
                restart_after_change=True,
            )
        )
    await container.reload_frigate()

    async with _client(running_app) as client:
        await _login_and_rotate(client)
        created = await client.post(
            "/api/v1/plates",
            json={"plate_number": "PUSH 1", "owner_name": "o", "allowed_labels": ["bmwx1"]},
        )
        assert created.status_code == 201, created.text
        await container.frigate_auto_sync._push_task

    assert len(saves) == 1
    option, text = saves[0]
    assert option == "restart" and "PUSH1" in text and "bmwx1" in text

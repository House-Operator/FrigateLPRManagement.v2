"""End-to-end smoke test against the real ASGI app.

Needs Postgres + Redis (skips via ``require_database_url()`` when DATABASE_URL
is unset). We bootstrap the admin with a known ``ADMIN_PASSWORD`` set in the
environment BEFORE ``app.main`` is imported (the password is otherwise
generated and only printed to logs), run migrations, then drive the HTTP API
through ``httpx.AsyncClient`` over an in-process ASGI transport. Cookies are
persisted per client, so a logged-in client keeps its session.
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
from asgi_lifespan import LifespanManager
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient
from tests.conftest import require_database_url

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

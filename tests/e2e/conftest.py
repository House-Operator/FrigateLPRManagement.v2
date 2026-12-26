"""E2E fixtures: the real ASGI app on real Postgres + Redis, schema reset per test."""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

import pytest
from asgi_lifespan import LifespanManager
from cryptography.fernet import Fernet
from tests.conftest import require_database_url
from tests.e2e.helpers import ADMIN_EMAIL, ADMIN_PASSWORD

if TYPE_CHECKING:
    from types import ModuleType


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

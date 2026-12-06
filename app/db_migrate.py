"""Advisory-locked Alembic migration step.

Run as a discrete deploy step (``python -m app.db_migrate``) — a Postgres
session advisory lock serializes concurrent deployers, so it is safe even if
more than one instance starts at once (v1 ran migrations blindly on every
container start with no multi-replica safety).
"""

from __future__ import annotations

import asyncio

from alembic import command
from alembic.config import Config
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from app.core.observability import configure_logging, get_logger
from app.core.settings import get_settings

_LOCK_KEY = 727274  # arbitrary, stable per-application advisory-lock key
_log = get_logger("migrate")


def _run_upgrade() -> None:
    cfg = Config("alembic.ini")
    command.upgrade(cfg, "head")


async def migrate() -> None:
    settings = get_settings()
    engine = create_async_engine(settings.database_url, poolclass=NullPool)
    try:
        async with engine.connect() as lock_conn:
            await lock_conn.exec_driver_sql(f"SELECT pg_advisory_lock({_LOCK_KEY})")
            _log.info("migration_lock_acquired")
            try:
                await asyncio.to_thread(_run_upgrade)
                _log.info("migration_complete")
            finally:
                await lock_conn.exec_driver_sql(f"SELECT pg_advisory_unlock({_LOCK_KEY})")
    finally:
        await engine.dispose()


def run() -> None:
    configure_logging(debug=get_settings().is_dev)
    asyncio.run(migrate())


if __name__ == "__main__":
    run()

"""Retention entrypoint (``python -m app.retention``) — one purge then exit.

Runs as a k8s CronJob (decoupled from app lifecycle). In Compose the in-process
scheduler handles it; this module is for the CronJob topology / manual runs.
"""

from __future__ import annotations

import asyncio

from app.container import Container
from app.core.observability import configure_logging, get_logger
from app.core.settings import get_settings

_log = get_logger("retention-main")


async def _purge() -> None:
    container = Container(get_settings(), enable_ingest=False)
    try:
        result = await container.retention.purge()
        _log.info("retention_done", deleted=result.recognitions_deleted)
    finally:
        await container.redis.aclose()
        await container.engine.dispose()


def run() -> None:
    configure_logging(debug=get_settings().is_dev)
    asyncio.run(_purge())


if __name__ == "__main__":
    run()

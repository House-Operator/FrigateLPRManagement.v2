"""Ingest worker entrypoint (``python -m app.ingest``).

The k8s ``ingest`` workload: MQTT consumer + GarageController + outbox handler,
single replica. In Docker Compose the same work runs inside the ``app`` process
(see ``app.main``); this module is for the scale-out topology.
"""

from __future__ import annotations

import asyncio
import contextlib
import signal

from app.container import Container
from app.core.observability import configure_logging, get_logger
from app.core.settings import get_settings

_log = get_logger("ingest-main")


async def _serve() -> None:
    settings = get_settings()
    container = Container(settings, enable_ingest=True)
    await container.start()

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)

    _log.info("ingest_worker_ready")
    try:
        await stop.wait()
    finally:
        await container.stop()


def run() -> None:
    configure_logging(debug=get_settings().is_dev)
    asyncio.run(_serve())


if __name__ == "__main__":
    run()

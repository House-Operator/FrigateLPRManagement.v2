"""Observability — structured logging (with tracebacks) + Prometheus metrics."""

from __future__ import annotations

import logging
import sys

import structlog
from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

# Dedicated registry so tests can introspect / reset without touching globals.
REGISTRY = CollectorRegistry()

events_ingested = Counter(
    "lpr_events_ingested_total", "Frigate events accepted into the pipeline", registry=REGISTRY
)
events_dropped = Counter(
    "lpr_events_dropped_total",
    "Events dropped by the filter",
    ["reason"],
    registry=REGISTRY,
)
events_malformed = Counter(
    "lpr_events_malformed_total", "Events rejected as malformed", registry=REGISTRY
)
door_commands = Counter(
    "lpr_door_commands_total",
    "Garage commands issued, by source and outcome",
    ["source", "outcome"],
    registry=REGISTRY,
)
recovery_reopens = Counter(
    "lpr_recovery_reopens_total", "Stall-recovery re-open attempts", registry=REGISTRY
)
queue_depth = Gauge(
    "lpr_ingest_queue_depth", "Pending items in the ingest queue", registry=REGISTRY
)
command_latency = Histogram(
    "lpr_door_command_seconds",
    "Latency of a full garage open command",
    registry=REGISTRY,
)
dead_letters = Counter(
    "lpr_dead_letters_total", "Tasks routed to the dead-letter path", registry=REGISTRY
)


def configure_logging(*, debug: bool = False) -> None:
    """Configure structlog to emit JSON with tracebacks (no silent broad-except)."""
    level = logging.DEBUG if debug else logging.INFO
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=level)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)  # type: ignore[no-any-return]

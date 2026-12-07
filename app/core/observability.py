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
    "Time from issuing a garage open command until motion is confirmed (or it fails)",
    ["source"],
    buckets=(0.1, 0.25, 0.5, 1, 2, 5, 10, 15, 30, 60),
    registry=REGISTRY,
)
dead_letters = Counter(
    "lpr_dead_letters_total", "Tasks routed to the dead-letter path", registry=REGISTRY
)

# --- Recognitions: which plates / labels were seen --------------------------------------
# Cardinality is bounded on purpose: the ``plate`` label only ever carries REGISTERED plates
# (rows in the database); anything else is counted under result="unknown" with no plate.
recognitions = Counter(
    "lpr_recognitions_total",
    "Recognitions that passed the event filter, by how they resolved "
    "(plate_match | label_match | unknown)",
    ["result"],
    registry=REGISTRY,
)
plate_recognitions = Counter(
    "lpr_plate_recognitions_total",
    "Recognitions that resolved to a registered plate",
    ["plate", "via"],
    registry=REGISTRY,
)
label_recognitions = Counter(
    "lpr_label_recognitions_total",
    "Recognitions that resolved to a registered plate, per label of that plate",
    ["label"],
    registry=REGISTRY,
)
plate_last_seen = Gauge(
    "lpr_plate_last_seen_timestamp_seconds",
    "Unix time a registered plate was last recognised",
    ["plate"],
    registry=REGISTRY,
)

# --- HTTP (API + UI pages) ---------------------------------------------------------------
# ``route`` is the matched route TEMPLATE (e.g. /api/v1/plates/{plate_id}), never the raw
# path, so cardinality stays bounded; anything unmatched collapses into "unmatched".
http_requests = Counter(
    "lpr_http_requests_total",
    "HTTP requests handled",
    ["method", "route", "status"],
    registry=REGISTRY,
)
http_request_duration = Histogram(
    "lpr_http_request_duration_seconds",
    "HTTP request duration (time to the final response byte)",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
    registry=REGISTRY,
)
http_in_progress = Gauge(
    "lpr_http_requests_in_progress", "HTTP requests currently being handled", registry=REGISTRY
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

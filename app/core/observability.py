"""Observability — structured logging (with tracebacks) + Prometheus metrics."""

from __future__ import annotations

import contextlib
import logging
import sys
from collections import OrderedDict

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
events_ignored = Counter(
    "lpr_events_ignored_total",
    "Well-formed Frigate updates that are not LPR events (e.g. face), by type",
    ["type"],
    registry=REGISTRY,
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
# ``plate`` carries the normalised plate text. Registered plates are bounded by the database;
# UNREGISTERED plates are unbounded in principle (every passing car), so they are tracked in a
# capped, least-recently-seen-evicting set (see ``PlateMetrics``) to protect Prometheus.
recognitions = Counter(
    "lpr_recognitions_total",
    "Recognitions that passed the event filter, by how they resolved "
    "(plate_match | label_match | unknown)",
    ["result"],
    registry=REGISTRY,
)
plate_recognitions = Counter(
    "lpr_plate_recognitions_total",
    "Recognitions per plate; registered=true|false, via=text|label (matched) or none (unknown)",
    ["plate", "registered", "via"],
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
    "Unix time a plate was last recognised; registered=true|false",
    ["plate", "registered"],
    registry=REGISTRY,
)

_MAX_PLATE_LABEL_LEN = 16  # OCR garbage must not become a long label value


class PlateMetrics:
    """Records plate sightings; keeps the number of UNREGISTERED plate series bounded.

    Once more than ``max_unregistered`` distinct unregistered plates have been seen, the least
    recently seen one's series are removed (its counter restarts if it is seen again).
    ``0`` disables exporting unregistered plate text altogether.
    """

    def __init__(self, max_unregistered: int = 500) -> None:
        self._max = max_unregistered
        self._unregistered: OrderedDict[str, None] = OrderedDict()  # LRU order

    def configure(self, max_unregistered: int) -> None:
        self._max = max(0, max_unregistered)
        self._trim()

    def reset(self) -> None:
        while self._unregistered:
            self._drop(self._unregistered.popitem(last=False)[0])

    @staticmethod
    def _label(plate: str) -> str:
        return plate[:_MAX_PLATE_LABEL_LEN] or "(empty)"

    def registered(self, plate: str, via: str) -> None:
        plate = self._label(plate)
        if plate in self._unregistered:  # it has since been registered: retire the old series
            del self._unregistered[plate]
            self._drop(plate)
        plate_recognitions.labels(plate, "true", via).inc()
        plate_last_seen.labels(plate, "true").set_to_current_time()

    def unregistered(self, plate: str) -> None:
        if self._max <= 0:
            return
        plate = self._label(plate)
        self._unregistered[plate] = None
        self._unregistered.move_to_end(plate)
        plate_recognitions.labels(plate, "false", "none").inc()
        plate_last_seen.labels(plate, "false").set_to_current_time()
        self._trim()

    def _trim(self) -> None:
        while len(self._unregistered) > self._max:
            self._drop(self._unregistered.popitem(last=False)[0])

    @staticmethod
    def _drop(plate: str) -> None:
        with contextlib.suppress(KeyError):  # series already gone
            plate_recognitions.remove(plate, "false", "none")
        with contextlib.suppress(KeyError):
            plate_last_seen.remove(plate, "false")


plate_metrics = PlateMetrics()

snapshot_storage_usage = Gauge(
    "lpr_snapshot_storage_usage_ratio",
    "Fill level of the snapshot filesystem (0..1)",
    registry=REGISTRY,
)
snapshots_removed = Counter(
    "lpr_snapshots_removed_total",
    "Snapshots removed by maintenance",
    ["reason"],  # capacity | missing_file | orphan_file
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

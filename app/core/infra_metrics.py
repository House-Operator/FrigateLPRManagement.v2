"""Datastore + dependency statistics for ``/metrics`` (PostgreSQL, Redis, service reachability).

Prometheus collectors are synchronous but these numbers need async queries, so the work is split:
``Container.refresh_infra_metrics`` gathers an ``InfraSnapshot`` (cached for ``TTL_S`` so a busy
scraper cannot hammer the datastores) and ``InfraCollector`` merely renders the latest snapshot.
Nothing here is keyed by user input: every label value comes from a fixed list or a bounded enum,
so cardinality stays constant.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily
from prometheus_client.metrics_core import Metric
from prometheus_client.registry import Collector

from app.core.observability import REGISTRY

TTL_S = 15.0

# Tables whose row count is exported (fixed list -> bounded label values).
DB_TABLES: tuple[str, ...] = (
    "plate_recognitions",
    "snapshots",
    "plates",
    "users",
    "audit_log",
    "outbox",
    "passkeys",
)


@dataclass(slots=True)
class DbStats:
    up: bool = False
    ping_seconds: float = 0.0
    size_bytes: int = 0
    max_connections: int = 0
    connections: dict[str, int] = field(default_factory=dict)  # state -> count
    rows: dict[str, int] = field(default_factory=dict)  # table -> rows
    pool: dict[str, int] = field(default_factory=dict)  # size/checked_out/overflow
    commits: int = 0
    rollbacks: int = 0
    blocks_hit: int = 0
    blocks_read: int = 0
    deadlocks: int = 0


@dataclass(slots=True)
class RedisStats:
    up: bool = False
    ping_seconds: float = 0.0
    memory_used_bytes: int = 0
    memory_max_bytes: int = 0
    connected_clients: int = 0
    keys: int = 0
    uptime_seconds: int = 0
    commands_processed: int = 0
    keyspace_hits: int = 0
    keyspace_misses: int = 0
    evicted_keys: int = 0
    expired_keys: int = 0


@dataclass(slots=True)
class InfraSnapshot:
    service_up: dict[str, int] = field(default_factory=dict)  # db/redis/mqtt/esphome/frigate
    db: DbStats = field(default_factory=DbStats)
    redis: RedisStats = field(default_factory=RedisStats)


class InfraCollector(Collector):
    """Renders the most recent ``InfraSnapshot``. Emits nothing until the first refresh."""

    def __init__(self) -> None:
        self._snap: InfraSnapshot | None = None

    def update(self, snap: InfraSnapshot) -> None:
        self._snap = snap

    def reset(self) -> None:
        self._snap = None

    def describe(self) -> Iterable[Metric]:
        return []  # dynamic content: skip registry-time name checks

    def collect(self) -> Iterator[Metric]:
        snap = self._snap
        if snap is None:
            return
        up = GaugeMetricFamily(
            "lpr_service_up",
            "Dependency reachable (1) or not (0); disabled services are omitted",
            labels=["service"],
        )
        for name, value in sorted(snap.service_up.items()):
            up.add_metric([name], value)
        yield up
        yield from _db_metrics(snap.db)
        yield from _redis_metrics(snap.redis)


def _gauge(name: str, doc: str, value: float) -> GaugeMetricFamily:
    g = GaugeMetricFamily(name, doc)
    g.add_metric([], value)
    return g


def _db_metrics(db: DbStats) -> Iterator[Metric]:
    yield _gauge("lpr_db_up", "PostgreSQL reachable (1) or not (0)", int(db.up))
    if not db.up:
        return
    yield _gauge("lpr_db_ping_seconds", "Round-trip of SELECT 1", db.ping_seconds)
    yield _gauge("lpr_db_size_bytes", "Size of the application database", db.size_bytes)
    yield _gauge("lpr_db_max_connections", "Server max_connections", db.max_connections)
    conns = GaugeMetricFamily(
        "lpr_db_connections", "Server-side sessions on this database by state", labels=["state"]
    )
    for state, n in sorted(db.connections.items()):
        conns.add_metric([state], n)
    yield conns
    rows = GaugeMetricFamily("lpr_db_table_rows", "Rows per table", labels=["table"])
    for table, n in sorted(db.rows.items()):
        rows.add_metric([table], n)
    yield rows
    pool = GaugeMetricFamily(
        "lpr_db_pool_connections", "Application connection pool", labels=["state"]
    )
    for state, n in sorted(db.pool.items()):
        pool.add_metric([state], n)
    yield pool
    tx = CounterMetricFamily("lpr_db_transactions", "Transactions", labels=["result"])
    tx.add_metric(["commit"], db.commits)
    tx.add_metric(["rollback"], db.rollbacks)
    yield tx
    blocks = CounterMetricFamily("lpr_db_blocks", "Disk blocks by source", labels=["source"])
    blocks.add_metric(["hit"], db.blocks_hit)
    blocks.add_metric(["read"], db.blocks_read)
    yield blocks
    dl = CounterMetricFamily("lpr_db_deadlocks", "Deadlocks detected")
    dl.add_metric([], db.deadlocks)
    yield dl


def _redis_metrics(r: RedisStats) -> Iterator[Metric]:
    yield _gauge("lpr_redis_up", "Redis reachable (1) or not (0)", int(r.up))
    if not r.up:
        return
    yield _gauge("lpr_redis_ping_seconds", "Round-trip of PING", r.ping_seconds)
    yield _gauge("lpr_redis_memory_used_bytes", "Memory in use", r.memory_used_bytes)
    yield _gauge("lpr_redis_memory_max_bytes", "maxmemory (0 = unlimited)", r.memory_max_bytes)
    yield _gauge("lpr_redis_connected_clients", "Connected clients", r.connected_clients)
    yield _gauge("lpr_redis_keys", "Keys in the selected database", r.keys)
    yield _gauge("lpr_redis_uptime_seconds", "Server uptime", r.uptime_seconds)
    for name, doc, value in (
        ("lpr_redis_commands_processed", "Commands processed", r.commands_processed),
        ("lpr_redis_keyspace_hits", "Successful key lookups", r.keyspace_hits),
        ("lpr_redis_keyspace_misses", "Failed key lookups", r.keyspace_misses),
        ("lpr_redis_evicted_keys", "Keys evicted by maxmemory", r.evicted_keys),
        ("lpr_redis_expired_keys", "Keys expired by TTL", r.expired_keys),
    ):
        c = CounterMetricFamily(name, doc)
        c.add_metric([], value)
        yield c


infra_collector = InfraCollector()
REGISTRY.register(infra_collector)

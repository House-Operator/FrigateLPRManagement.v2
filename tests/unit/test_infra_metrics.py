"""PostgreSQL / Redis / dependency statistics exposed on /metrics (rendering of a snapshot)."""

from __future__ import annotations

import pytest

from app.core.infra_metrics import DbStats, InfraSnapshot, RedisStats, infra_collector
from app.core.observability import REGISTRY


@pytest.fixture(autouse=True)
def _clean() -> None:
    infra_collector.reset()
    yield
    infra_collector.reset()


def _v(name: str, **labels: str) -> float | None:
    return REGISTRY.get_sample_value(name, labels)


def test_nothing_is_exported_before_the_first_refresh() -> None:
    assert _v("lpr_db_up") is None
    assert _v("lpr_redis_up") is None


def test_snapshot_is_rendered_with_types_and_labels() -> None:
    infra_collector.update(
        InfraSnapshot(
            service_up={"db": 1, "redis": 1, "frigate": 0, "mqtt": 1},
            db=DbStats(
                up=True,
                ping_seconds=0.002,
                size_bytes=123_456,
                max_connections=100,
                connections={"active": 2, "idle": 5},
                rows={"plate_recognitions": 584, "snapshots": 584},
                pool={"size": 10, "checked_out": 1, "overflow": 0},
                commits=10,
                rollbacks=1,
                blocks_hit=900,
                blocks_read=100,
                deadlocks=0,
            ),
            redis=RedisStats(
                up=True,
                memory_used_bytes=2_000_000,
                connected_clients=3,
                keys=42,
                commands_processed=777,
                keyspace_hits=90,
                keyspace_misses=10,
            ),
        )
    )

    assert _v("lpr_service_up", service="frigate") == 0
    assert _v("lpr_service_up", service="db") == 1
    assert "esphome" not in {  # disabled services are omitted, not reported as down
        s.labels["service"]
        for f in REGISTRY.collect()
        if f.name == "lpr_service_up"
        for s in f.samples
    }
    assert _v("lpr_db_up") == 1
    assert _v("lpr_db_size_bytes") == 123_456
    assert _v("lpr_db_table_rows", table="plate_recognitions") == 584
    assert _v("lpr_db_connections", state="idle") == 5
    assert _v("lpr_db_pool_connections", state="checked_out") == 1
    assert _v("lpr_db_transactions_total", result="rollback") == 1
    assert _v("lpr_db_blocks_total", source="hit") == 900
    assert _v("lpr_redis_up") == 1
    assert _v("lpr_redis_memory_used_bytes") == 2_000_000
    assert _v("lpr_redis_keys") == 42
    assert _v("lpr_redis_commands_processed_total") == 777
    assert _v("lpr_redis_keyspace_hits_total") == 90


def test_a_down_datastore_exports_only_its_up_gauge() -> None:
    infra_collector.update(InfraSnapshot(db=DbStats(up=False), redis=RedisStats(up=False)))

    assert _v("lpr_db_up") == 0
    assert _v("lpr_redis_up") == 0
    assert _v("lpr_db_size_bytes") is None
    assert _v("lpr_redis_memory_used_bytes") is None

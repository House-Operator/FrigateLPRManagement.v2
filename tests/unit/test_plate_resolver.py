"""Unit tests for PlateResolver.

Resolution order under test: cache (text) -> negative-cache short-circuit ->
DB (text, write-through) -> label index.
"""

from __future__ import annotations

import pytest
from tests.fakes import FakeCache, FakeUnitOfWorkFactory

from app.domain.models.plate import NewPlate
from app.domain.services.plate_resolver import PlateResolver
from app.domain.values.match import MatchVia
from app.domain.values.plate import NOT_MONITORED, CachedPlate


@pytest.fixture
def cache() -> FakeCache:
    return FakeCache()


async def test_text_match_via_db_on_cache_miss_then_cached(
    cache: FakeCache, uow_factory: FakeUnitOfWorkFactory
) -> None:
    async with uow_factory() as uow:
        await uow.plates.create(
            NewPlate(
                plate_number="ABC-123",
                normalized_plate_number="ABC123",
                owner_name="Alice",
                allowed_labels=("car",),
            )
        )
    resolver = PlateResolver(cache=cache, uow_factory=uow_factory)

    result = await resolver.resolve("ABC123", None)

    assert result.via is MatchVia.TEXT
    assert result.is_monitored
    assert result.plate is not None
    assert result.plate.normalized_plate_number == "ABC123"
    assert result.plate.owner_name == "Alice"

    # The DB hit is written through to the cache for next time.
    cached = await cache.get("ABC123")
    assert isinstance(cached, CachedPlate)
    assert cached.normalized_plate_number == "ABC123"


async def test_cache_hit_returns_cached_plate_via_text(
    cache: FakeCache, uow_factory: FakeUnitOfWorkFactory
) -> None:
    pre = CachedPlate(
        plate_id=7,
        normalized_plate_number="XYZ789",
        owner_name="Bob",
        allowed_labels=(),
        enabled=True,
    )
    await cache.store(pre, 60)
    resolver = PlateResolver(cache=cache, uow_factory=uow_factory)

    # DB is empty, so a TEXT match can only have come from the cache.
    result = await resolver.resolve("XYZ789", None)

    assert result.via is MatchVia.TEXT
    assert result.plate == pre


async def test_negative_cache_short_circuits_db(
    cache: FakeCache, uow_factory: FakeUnitOfWorkFactory
) -> None:
    # An enabled, monitored plate DOES exist in the DB...
    async with uow_factory() as uow:
        await uow.plates.create(
            NewPlate(
                plate_number="GON-E",
                normalized_plate_number="GONE",
                owner_name="Carol",
            )
        )
    # ...but a negative cache entry says "not monitored by text".
    await cache.store_negative("GONE", 60)
    resolver = PlateResolver(cache=cache, uow_factory=uow_factory)

    result = await resolver.resolve("GONE", None)

    # Short-circuited: the DB plate is never consulted or returned.
    assert result.via is MatchVia.NONE
    assert result.plate is None
    assert not result.is_monitored


async def test_label_match_via_cache_after_reindex(
    cache: FakeCache, uow_factory: FakeUnitOfWorkFactory
) -> None:
    labeled = CachedPlate(
        plate_id=3,
        normalized_plate_number="LAB001",
        owner_name="Dave",
        allowed_labels=("red truck",),
        enabled=True,
    )
    await cache.reindex([labeled])
    resolver = PlateResolver(cache=cache, uow_factory=uow_factory)

    # Text misses (no cache entry, empty DB) but the vehicle label matches.
    result = await resolver.resolve("UNSEEN", "Red Truck")

    assert result.via is MatchVia.LABEL
    assert result.plate == labeled


async def test_disabled_plate_is_negative_cached_and_not_monitored(
    cache: FakeCache, uow_factory: FakeUnitOfWorkFactory
) -> None:
    async with uow_factory() as uow:
        await uow.plates.create(
            NewPlate(
                plate_number="OFF-1",
                normalized_plate_number="OFF1",
                owner_name="Erin",
                enabled=False,
            )
        )
    resolver = PlateResolver(cache=cache, uow_factory=uow_factory)

    result = await resolver.resolve("OFF1", None)

    assert result.via is MatchVia.NONE
    assert result.plate is None
    assert not result.is_monitored

    # A disabled plate is cached negatively so the DB isn't hit again.
    assert await cache.get("OFF1") is NOT_MONITORED

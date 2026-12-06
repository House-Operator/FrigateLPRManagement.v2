"""Redis-backed plate cache + label index.

The cache is best-effort: a Redis error degrades to a miss (the resolver then
hits the DB). This is safe because the cache never gates the actuator — the
*cooldown* does, and that fails CLOSED (see RedisCooldown).
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, cast

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.observability import get_logger
from app.domain.values.plate import NOT_MONITORED, CachedPlate, CacheLookup

_log = get_logger("cache")

_PLATE_PREFIX = "plate:"
_LABEL_HASH = "label_to_plate"
_KNOWN_LABELS = "known_labels"
_NEGATIVE = "__not_monitored__"


def _as_str(raw: object) -> str:
    # decode_responses=True => str at runtime; narrow for the type checker.
    return raw if isinstance(raw, str) else cast(bytes, raw).decode()


class RedisPlateCache:
    def __init__(self, client: Redis) -> None:
        self._r = client

    async def get(self, normalized: str) -> CacheLookup:
        try:
            raw = await self._r.get(_PLATE_PREFIX + normalized)
        except RedisError as exc:
            _log.warning("cache_get_failed", error=str(exc))
            return None
        if raw is None:
            return None
        text = _as_str(raw)
        if text == _NEGATIVE:
            return NOT_MONITORED
        try:
            return CachedPlate.from_cache(text)
        except (ValueError, KeyError):
            return None

    async def store(self, plate: CachedPlate, ttl_s: int) -> None:
        try:
            await self._r.set(
                _PLATE_PREFIX + plate.normalized_plate_number, plate.to_cache(), ex=ttl_s
            )
        except RedisError as exc:  # best-effort
            _log.warning("cache_store_failed", error=str(exc))

    async def store_negative(self, normalized: str, ttl_s: int) -> None:
        try:
            await self._r.set(_PLATE_PREFIX + normalized, _NEGATIVE, ex=ttl_s)
        except RedisError as exc:
            _log.warning("cache_store_negative_failed", error=str(exc))

    async def get_by_label(self, label: str) -> CachedPlate | None:
        try:
            raw = await self._r.hget(_LABEL_HASH, label)
        except RedisError as exc:
            _log.warning("cache_label_get_failed", error=str(exc))
            return None
        if raw is None:
            return None
        try:
            return CachedPlate.from_cache(_as_str(raw))
        except (ValueError, KeyError):
            return None

    async def invalidate(self, normalized: str) -> None:
        try:
            await self._r.delete(_PLATE_PREFIX + normalized)
        except RedisError as exc:
            _log.warning("cache_invalidate_failed", error=str(exc))

    async def reindex(self, plates: Sequence[CachedPlate]) -> None:
        """Rebuild the label index from the full set of enabled plates."""
        mapping: dict[str, str] = {}
        labels: set[str] = set()
        for plate in plates:
            payload = plate.to_cache()
            for label in {plate.owner_name.lower(), *plate.allowed_labels}:
                if label:
                    mapping[label] = payload
                    labels.add(label)
        try:
            async with self._r.pipeline(transaction=True) as pipe:
                pipe.delete(_LABEL_HASH, _KNOWN_LABELS)
                if mapping:
                    pipe.hset(_LABEL_HASH, mapping=cast("dict[Any, Any]", mapping))
                    pipe.sadd(_KNOWN_LABELS, *labels)
                await pipe.execute()
        except RedisError as exc:
            _log.warning("cache_reindex_failed", error=str(exc))

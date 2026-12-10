"""Cache / cooldown / rate-limit ports (Redis-backed in production)."""

from __future__ import annotations

from collections.abc import Awaitable, Sequence
from typing import Protocol

from app.domain.values.plate import CachedPlate, CacheLookup
from app.domain.values.results import CooldownOutcome


class PlateCachePort(Protocol):
    """Write-through plate cache + label index."""

    async def get(self, normalized: str) -> CacheLookup:
        """Return a cached plate, the negative-cache sentinel, or None (miss)."""

    async def store(self, plate: CachedPlate, ttl_s: int) -> None:
        raise NotImplementedError

    async def store_negative(self, normalized: str, ttl_s: int) -> None:
        raise NotImplementedError

    async def get_by_label(self, label: str) -> CachedPlate | None:
        raise NotImplementedError

    async def invalidate(self, normalized: str) -> None:
        raise NotImplementedError

    async def reindex(self, plates: Sequence[CachedPlate]) -> None:
        """Rebuild the label index from the full set of enabled plates."""


class CooldownPort(Protocol):
    """Single-flight dedup guard for the actuator. Fails CLOSED (v1 C3)."""

    async def acquire(self, key: str, ttl_s: int) -> CooldownOutcome:
        raise NotImplementedError

    async def release(self, key: str) -> None:
        """Release a cooldown acquired by this caller (e.g. the open failed, so
        a retry must be able to re-command the door)."""


class RateLimiterPort(Protocol):
    """Login throttle + garage min-interval debounce."""

    async def allow(self, key: str, limit: int, window_s: float) -> bool:
        """Token-bucket / fixed-window check. True == allowed."""

    async def min_interval(self, key: str, interval_s: float) -> bool:
        """Server-side debounce. True == enough time has elapsed; proceed."""


class ChallengeStorePort(Protocol):
    """Short-lived key/value store for WebAuthn challenges (Redis in production).

    Methods are declared as ``def ... -> Awaitable`` (not ``async def``) so
    redis.asyncio.Redis structurally satisfies the port — letting the domain
    depend on this protocol instead of importing the driver (hexagonal boundary).
    """

    def setex(self, name: str, time: int, value: str) -> Awaitable[object]:
        raise NotImplementedError

    def get(self, name: str) -> Awaitable[str | bytes | None]:
        raise NotImplementedError

    def delete(self, *names: str) -> Awaitable[object]:
        raise NotImplementedError

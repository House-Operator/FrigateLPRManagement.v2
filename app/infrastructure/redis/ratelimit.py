"""Redis-backed rate limiter (login throttle + garage min-interval debounce).

Fail-OPEN by design: the limiter is a convenience guard, not the safety guard.
The door's safety invariant is the fail-CLOSED cooldown; denying all logins on a
Redis blip would be a worse failure than briefly skipping the throttle.
"""

from __future__ import annotations

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.observability import get_logger

_log = get_logger("ratelimit")
_RL_PREFIX = "ratelimit:"
_INT_PREFIX = "mininterval:"


class RedisRateLimiter:
    def __init__(self, client: Redis) -> None:
        self._r = client

    async def allow(self, key: str, limit: int, window_s: float) -> bool:
        """Fixed-window counter. True == allowed."""
        redis_key = _RL_PREFIX + key
        try:
            count = await self._r.incr(redis_key)
            if count == 1:
                await self._r.expire(redis_key, int(window_s))
            return count <= limit
        except RedisError as exc:
            _log.warning("ratelimit_unavailable", error=str(exc))
            return True

    async def min_interval(self, key: str, interval_s: float) -> bool:
        """Server-side debounce. True == enough time elapsed; proceed."""
        try:
            ok = await self._r.set(
                _INT_PREFIX + key, "1", nx=True, px=max(1, int(interval_s * 1000))
            )
            return bool(ok)
        except RedisError as exc:
            _log.warning("mininterval_unavailable", error=str(exc))
            return True

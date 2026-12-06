"""Redis-backed cooldown — the single-flight actuator guard. Fails CLOSED.

v1 C3: ``acquire`` returned True on any Redis error, so a Redis outage meant
every OCR frame re-commanded the door. Here an unavailable guard denies the
actuator (``DENIED_UNAVAILABLE``) when ``fail_mode == "closed"`` (the default).
"""

from __future__ import annotations

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.observability import get_logger
from app.domain.values.results import CooldownOutcome
from app.domain.values.tuning import FailMode

_log = get_logger("cooldown")
_PREFIX = "garage:cooldown:"


class RedisCooldown:
    def __init__(self, client: Redis, *, fail_mode: FailMode = "closed") -> None:
        self._r = client
        self._fail_mode = fail_mode

    async def acquire(self, key: str, ttl_s: int) -> CooldownOutcome:
        try:
            acquired = await self._r.set(_PREFIX + key, "1", nx=True, ex=ttl_s)
        except RedisError as exc:
            _log.error("cooldown_unavailable", error=str(exc), fail_mode=self._fail_mode)
            if self._fail_mode == "closed":
                return CooldownOutcome.DENIED_UNAVAILABLE
            return CooldownOutcome.ACQUIRED
        return CooldownOutcome.ACQUIRED if acquired else CooldownOutcome.BLOCKED

    async def release(self, key: str) -> None:
        """Best-effort release so a failed open doesn't block its own retry."""
        try:
            await self._r.delete(_PREFIX + key)
        except RedisError as exc:
            _log.warning("cooldown_release_failed", error=str(exc))

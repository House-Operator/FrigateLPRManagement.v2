"""Redis session store: opaque random ids, server-side records, real revocation.

Only a SHA-256 of the id is used as the Redis key, so a Redis dump/backup does
not contain usable session tokens. Fails CLOSED: any Redis error => no session.
"""

from __future__ import annotations

import hashlib
import json
import secrets

from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.observability import get_logger
from app.domain.values.results import TransientInfra
from app.domain.values.session import AuthMethod, SessionData

_log = get_logger("sessions")
_PREFIX = "session:"
_USER_PREFIX = "user_sessions:"
_HANDOFF_PREFIX = "session_handoff:"


def _key(session_id: str) -> str:
    return _PREFIX + hashlib.sha256(session_id.encode()).hexdigest()


def _handoff_key(ticket: str) -> str:
    return _HANDOFF_PREFIX + hashlib.sha256(ticket.encode()).hexdigest()


class RedisSessionStore:
    def __init__(self, client: Redis) -> None:
        self._r = client

    async def create(self, user_id: int, method: AuthMethod, ttl_s: int) -> str:
        session_id = secrets.token_urlsafe(32)
        key = _key(session_id)
        index = f"{_USER_PREFIX}{user_id}"
        try:
            async with self._r.pipeline(transaction=True) as pipe:
                pipe.set(key, json.dumps({"uid": user_id, "m": method.value}), ex=ttl_s)
                pipe.sadd(index, key)
                pipe.expire(index, ttl_s)
                await pipe.execute()
        except RedisError as exc:
            _log.error("session_create_failed", error=str(exc))
            raise TransientInfra("could not create session") from exc
        return session_id

    async def get(self, session_id: str) -> SessionData | None:
        try:
            raw = await self._r.get(_key(session_id))
        except RedisError as exc:
            _log.warning("session_lookup_failed", error=str(exc))
            return None  # fail closed
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            return SessionData(user_id=int(data["uid"]), method=AuthMethod(data["m"]))
        except (ValueError, KeyError, TypeError):
            return None

    async def revoke(self, session_id: str) -> None:
        try:
            await self._r.delete(_key(session_id))
        except RedisError as exc:
            _log.error("session_revoke_failed", error=str(exc))
            raise TransientInfra("could not revoke session") from exc

    async def revoke_all_for_user(self, user_id: int) -> None:
        index = f"{_USER_PREFIX}{user_id}"
        try:
            keys = await self._r.smembers(index)
            if keys:
                await self._r.delete(*keys)
            await self._r.delete(index)
        except RedisError as exc:
            _log.error("session_revoke_all_failed", error=str(exc))
            raise TransientInfra("could not revoke sessions") from exc

    async def issue_handoff(self, session_id: str, browser_id: str, ttl_s: int) -> str:
        ticket = secrets.token_urlsafe(32)
        try:
            await self._r.set(
                _handoff_key(ticket),
                json.dumps({"sid": session_id, "bid": browser_id}),
                ex=ttl_s,
            )
        except RedisError as exc:
            _log.error("session_handoff_failed", error=str(exc))
            raise TransientInfra("could not create session handoff") from exc
        return ticket

    async def redeem_handoff(self, ticket: str) -> tuple[str, str] | None:
        try:
            raw = await self._r.getdel(_handoff_key(ticket))  # atomic: single use
        except RedisError as exc:
            _log.warning("session_handoff_lookup_failed", error=str(exc))
            return None  # fail closed
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            sid, bid = data["sid"], data["bid"]
        except (ValueError, KeyError, TypeError):
            return None
        return (sid, bid) if isinstance(sid, str) and isinstance(bid, str) else None

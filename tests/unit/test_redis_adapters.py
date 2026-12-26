"""Redis adapters against an in-memory fakeredis server, plus their fail-open/closed contracts."""

from __future__ import annotations

import json
from typing import Any

import fakeredis
import pytest
from cryptography.fernet import Fernet
from redis.exceptions import RedisError

from app.core.encryption import FernetSecretBox
from app.core.settings import Settings
from app.domain.values.plate import NOT_MONITORED, CachedPlate
from app.domain.values.results import CooldownOutcome, TransientInfra
from app.domain.values.session import AuthMethod
from app.infrastructure.redis.cache import RedisPlateCache
from app.infrastructure.redis.client import build_redis
from app.infrastructure.redis.cooldown import RedisCooldown
from app.infrastructure.redis.ratelimit import RedisRateLimiter
from app.infrastructure.redis.sessions import RedisSessionStore

pytestmark = pytest.mark.unit


class BrokenRedis:
    """Every command raises RedisError (Redis outage)."""

    def __getattr__(self, name: str) -> Any:
        async def _boom(*_a: Any, **_k: Any) -> Any:
            raise RedisError("down")

        return _boom

    def pipeline(self, transaction: bool = True) -> Any:
        raise RedisError("down")


@pytest.fixture
async def redis() -> Any:
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


def _plate(
    pid: int = 1, number: str = "CA1234AB", owner: str = "Ivan", labels: tuple[str, ...] = ()
):
    return CachedPlate(
        plate_id=pid,
        normalized_plate_number=number,
        owner_name=owner,
        allowed_labels=labels,
        enabled=True,
    )


async def test_cache_roundtrip_negative_and_invalidate(redis: Any) -> None:
    cache = RedisPlateCache(redis)
    assert await cache.get("X") is None
    plate = _plate()
    await cache.store(plate, 60)
    assert await cache.get(plate.normalized_plate_number) == plate
    await cache.store_negative("NOPE", 60)
    assert await cache.get("NOPE") is NOT_MONITORED
    await cache.invalidate(plate.normalized_plate_number)
    assert await cache.get(plate.normalized_plate_number) is None


async def test_cache_ignores_corrupt_entries(redis: Any) -> None:
    cache = RedisPlateCache(redis)
    await redis.set("plate:BAD", "not-json")
    assert await cache.get("BAD") is None
    await redis.hset("label_to_plate", "bad", "not-json")
    assert await cache.get_by_label("bad") is None


async def test_cache_reindex_and_label_lookup(redis: Any) -> None:
    cache = RedisPlateCache(redis)
    one = _plate(1, "A1", "Ivan", ("ivan-car",))
    two = _plate(2, "B2", "Maria")
    await cache.reindex([one, two])
    assert await cache.get_by_label("ivan") == one
    assert await cache.get_by_label("ivan-car") == one
    assert await cache.get_by_label("maria") == two
    assert await cache.get_by_label("ghost") is None
    # A reindex replaces the whole index, it does not merge.
    await cache.reindex([two])
    assert await cache.get_by_label("ivan") is None
    await cache.reindex([])
    assert await cache.get_by_label("maria") is None


async def test_cache_degrades_to_miss_on_redis_error() -> None:
    cache = RedisPlateCache(BrokenRedis())  # type: ignore[arg-type]
    assert await cache.get("X") is None
    assert await cache.get_by_label("x") is None
    # Writes are best-effort and must not raise.
    await cache.store(_plate(), 10)
    await cache.store_negative("X", 10)
    await cache.invalidate("X")
    await cache.reindex([_plate()])


async def test_cooldown_acquire_block_release(redis: Any) -> None:
    cd = RedisCooldown(redis)
    assert await cd.acquire("k", 30) is CooldownOutcome.ACQUIRED
    assert await cd.acquire("k", 30) is CooldownOutcome.BLOCKED
    await cd.release("k")
    assert await cd.acquire("k", 30) is CooldownOutcome.ACQUIRED


async def test_cooldown_fails_closed_or_open_per_mode() -> None:
    closed = RedisCooldown(BrokenRedis(), fail_mode="closed")  # type: ignore[arg-type]
    assert await closed.acquire("k", 5) is CooldownOutcome.DENIED_UNAVAILABLE
    opened = RedisCooldown(BrokenRedis(), fail_mode="open")  # type: ignore[arg-type]
    assert await opened.acquire("k", 5) is CooldownOutcome.ACQUIRED
    await closed.release("k")  # best effort, must not raise


async def test_ratelimiter_window_and_min_interval(redis: Any) -> None:
    rl = RedisRateLimiter(redis)
    assert [await rl.allow("u", 2, 60) for _ in range(3)] == [True, True, False]
    assert await rl.min_interval("m", 30) is True
    assert await rl.min_interval("m", 30) is False


async def test_ratelimiter_fails_open() -> None:
    rl = RedisRateLimiter(BrokenRedis())  # type: ignore[arg-type]
    assert await rl.allow("u", 1, 60) is True
    assert await rl.min_interval("m", 1) is True


async def test_sessions_create_get_revoke(redis: Any) -> None:
    store = RedisSessionStore(redis)
    sid = await store.create(7, AuthMethod.PASSWORD, 60)
    data = await store.get(sid)
    assert data is not None
    assert (data.user_id, data.method) == (7, AuthMethod.PASSWORD)
    # Only a hash of the id is stored, never the token itself.
    assert all(sid not in key for key in await redis.keys("*"))
    await store.revoke(sid)
    assert await store.get(sid) is None
    assert await store.get("never-issued") is None


async def test_sessions_revoke_all_for_user(redis: Any) -> None:
    store = RedisSessionStore(redis)
    a = await store.create(1, AuthMethod.PASSWORD, 60)
    b = await store.create(1, AuthMethod.PASSKEY, 60)
    other = await store.create(2, AuthMethod.PASSWORD, 60)
    await store.revoke_all_for_user(1)
    assert await store.get(a) is None
    assert await store.get(b) is None
    assert await store.get(other) is not None
    await store.revoke_all_for_user(99)  # nothing to revoke: no error


async def test_sessions_corrupt_record_is_no_session(redis: Any) -> None:
    store = RedisSessionStore(redis)
    sid = await store.create(1, AuthMethod.PASSWORD, 60)
    (key,) = await redis.keys("session:*")
    await redis.set(key, "garbage")
    assert await store.get(sid) is None
    await redis.set(key, json.dumps({"uid": "x", "m": "nope"}))
    assert await store.get(sid) is None


async def test_session_handoff_is_single_use(redis: Any) -> None:
    store = RedisSessionStore(redis)
    ticket = await store.issue_handoff("sid-1", "browser-1", 30)
    assert await store.redeem_handoff(ticket) == ("sid-1", "browser-1")
    assert await store.redeem_handoff(ticket) is None
    assert await store.redeem_handoff("unknown") is None


async def test_session_handoff_rejects_malformed_payloads(redis: Any) -> None:
    store = RedisSessionStore(redis)
    ticket = await store.issue_handoff("s", "b", 30)
    (key,) = await redis.keys("session_handoff:*")
    await redis.set(key, "garbage")
    assert await store.redeem_handoff(ticket) is None
    ticket = await store.issue_handoff("s", "b", 30)
    (key,) = await redis.keys("session_handoff:*")
    await redis.set(key, json.dumps({"sid": 1, "bid": 2}))
    assert await store.redeem_handoff(ticket) is None


async def test_sessions_fail_closed_on_redis_error() -> None:
    store = RedisSessionStore(BrokenRedis())  # type: ignore[arg-type]
    assert await store.get("sid") is None
    assert await store.redeem_handoff("t") is None
    with pytest.raises(TransientInfra):
        await store.create(1, AuthMethod.PASSWORD, 10)
    with pytest.raises(TransientInfra):
        await store.revoke("sid")
    with pytest.raises(TransientInfra):
        await store.revoke_all_for_user(1)
    with pytest.raises(TransientInfra):
        await store.issue_handoff("s", "b", 10)


def test_build_redis_uses_settings() -> None:
    settings = Settings(  # type: ignore[call-arg]
        _env_file=None,
        app_env="dev",
        redis_url="redis://example:6380/2",
        encryption_key=Fernet.generate_key().decode(),
    )
    client = build_redis(settings)
    kwargs = client.connection_pool.connection_kwargs
    assert (kwargs["host"], kwargs["port"], kwargs["db"]) == ("example", 6380, 2)
    assert kwargs["decode_responses"] is True


def test_secretbox_roundtrip_and_rotation() -> None:
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    token = FernetSecretBox([old]).encrypt("s3cret")
    rotated_box = FernetSecretBox([new, old])
    assert rotated_box.decrypt(token) == "s3cret"
    rotated = rotated_box.rotate(token)
    assert FernetSecretBox([new]).decrypt(rotated) == "s3cret"


def test_secretbox_requires_a_key() -> None:
    with pytest.raises(ValueError, match="at least one"):
        FernetSecretBox([])

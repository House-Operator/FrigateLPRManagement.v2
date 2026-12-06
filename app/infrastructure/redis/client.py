"""Redis client factory (pooled, bounded, timed)."""

from __future__ import annotations

from redis.asyncio import Redis

from app.core.settings import Settings


def build_redis(settings: Settings) -> Redis:
    return Redis.from_url(
        settings.redis_url,
        max_connections=settings.redis_max_connections,
        socket_timeout=settings.redis_socket_timeout_s,
        socket_connect_timeout=settings.redis_socket_timeout_s,
        decode_responses=True,
        health_check_interval=30,
    )

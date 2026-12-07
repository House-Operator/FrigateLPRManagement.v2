"""Resolve an admin-supplied host and apply the outbound-target policy."""

from __future__ import annotations

import asyncio
import socket
from urllib.parse import urlsplit

from app.domain.policies.outbound import blocked_reason
from app.domain.values.results import ConfigError


def host_of(value: str) -> str:
    """Host part of a URL or a bare ``host[:port]`` string."""
    parsed = urlsplit(value if "://" in value else f"//{value}")
    return parsed.hostname or ""


async def ensure_outbound_allowed(value: str, *, allow_loopback: bool = False) -> None:
    """Raise ``ConfigError`` if the host in ``value`` is, or resolves to, a blocked address.

    Unresolvable names pass (the connection test will say so). Note: this is a
    validation-time check, not a defence against DNS rebinding after the fact.
    """
    host = host_of(value)
    if not host:
        return
    reason = blocked_reason(host, allow_loopback=allow_loopback)
    if reason:
        raise ConfigError(f"Host not allowed: {reason}.")
    try:
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError:
        return
    for info in infos:
        reason = blocked_reason(str(info[4][0]), allow_loopback=allow_loopback)
        if reason:
            raise ConfigError(
                f"Host not allowed: it resolves to an address where {reason[0].lower()}{reason[1:]}"
            )

"""Outbound-target policy for admin-supplied hosts + generic connection-test errors."""

from __future__ import annotations

import socket
import ssl

import httpx
import pytest

from app.domain.policies.outbound import blocked_reason
from app.domain.values.results import ConfigError
from app.infrastructure.connectivity import _reason
from app.infrastructure.netguard import ensure_outbound_allowed, host_of


@pytest.mark.parametrize(
    "addr",
    ["127.0.0.1", "127.9.9.9", "::1", "169.254.169.254", "169.254.1.1", "fe80::1", "0.0.0.0",
     "224.0.0.1", "::ffff:127.0.0.1", "[::1]"],
)  # fmt: skip
def test_dangerous_addresses_are_blocked(addr: str) -> None:
    assert blocked_reason(addr) is not None


@pytest.mark.parametrize("addr", ["10.0.0.5", "192.168.1.20", "172.16.4.4", "8.8.8.8", "frigate"])
def test_lan_public_and_hostnames_are_allowed(addr: str) -> None:
    assert blocked_reason(addr) is None


def test_loopback_can_be_allowed_for_dev_only() -> None:
    assert blocked_reason("127.0.0.1", allow_loopback=True) is None
    assert blocked_reason("169.254.169.254", allow_loopback=True) is not None  # never allowed


@pytest.mark.parametrize(
    ("value", "host"),
    [
        ("http://frigate:5000", "frigate"),
        ("https://10.0.0.5:8971/x", "10.0.0.5"),
        ("mqtt.lan:1883", "mqtt.lan"),
        ("http://[::1]:5000", "::1"),
        ("", ""),
    ],
)
def test_host_of(value: str, host: str) -> None:
    assert host_of(value) == host


async def test_ensure_outbound_allowed_rejects_literals_and_resolved_names() -> None:
    for bad in ("http://127.0.0.1:5000", "http://169.254.169.254/latest", "localhost"):
        with pytest.raises(ConfigError):
            await ensure_outbound_allowed(bad)
    await ensure_outbound_allowed("http://192.168.1.10:5000")
    await ensure_outbound_allowed("localhost", allow_loopback=True)
    await ensure_outbound_allowed("no-such-host.invalid")  # unresolvable: left to the test


def test_connection_errors_are_reported_generically() -> None:
    secretish = "10.1.2.3:6379 refused: banner=Redis 7.2 internal"
    cases: list[Exception] = [
        TimeoutError(secretish),
        ConnectionRefusedError(secretish),
        socket.gaierror(secretish),
        ssl.SSLError(secretish),
        httpx.ConnectError(secretish),
        RuntimeError(secretish),
    ]
    for exc in cases:
        text = _reason(exc)
        assert secretish not in text and "10.1.2.3" not in text
    assert _reason(TimeoutError()) == "Timed out."

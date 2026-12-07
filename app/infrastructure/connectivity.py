"""Connection testers for the MQTT / ESPHome / Frigate integrations.

Each builds a throwaway client from a given (possibly unsaved) config and
attempts a real connection, returning a typed result. Used by the admin
"Test connection" buttons and the ``/config/*/test`` API endpoints — so an
operator can validate settings before saving them.

These never raise: any failure is reported as ``ConnectionTestResult(ok=False, …)``.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import ssl
from dataclasses import dataclass

import aiomqtt
import httpx
from aioesphomeapi import APIClient, CoverInfo

from app.core.observability import get_logger
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig

_log = get_logger("connectivity")


@dataclass(frozen=True, slots=True)
class ConnectionTestResult:
    ok: bool
    detail: str


def _reason(exc: Exception) -> str:
    """A short, GENERIC failure category for the UI/API.

    Raw exception text can reveal what is listening on internal hosts/ports (an
    oracle for probing the network). The full error goes to the server log only.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code} from the server."
    if isinstance(exc, TimeoutError | httpx.TimeoutException):
        return "Timed out."
    if isinstance(exc, ConnectionRefusedError | httpx.ConnectError):
        return "Connection refused or host unreachable."
    if isinstance(exc, socket.gaierror):
        return "Host name could not be resolved."
    if isinstance(exc, ssl.SSLError):
        return "TLS handshake failed."
    if isinstance(exc, aiomqtt.MqttError):
        return "MQTT error (check credentials / TLS settings)."
    if isinstance(exc, httpx.InvalidURL):
        return "Invalid URL."
    return "Connection failed (see server log)."


async def test_mqtt(cfg: MqttConfig, *, timeout_s: float = 8.0) -> ConnectionTestResult:
    """Open (and immediately close) a broker connection with the given settings."""
    if not cfg.host:
        return ConnectionTestResult(False, "No MQTT host configured.")
    tls_params = (
        aiomqtt.TLSParameters(ca_certs=cfg.tls_ca_cert or None) if cfg.tls_enabled else None
    )
    client = aiomqtt.Client(
        hostname=cfg.host,
        port=cfg.port,
        username=cfg.username or None,
        password=cfg.password or None,
        identifier=f"{cfg.client_id}-test",
        tls_params=tls_params,
        tls_insecure=cfg.tls_insecure if cfg.tls_enabled else None,
    )
    try:
        async with asyncio.timeout(timeout_s):
            async with client:
                return ConnectionTestResult(True, f"Connected to {cfg.host}:{cfg.port}.")
    except TimeoutError:
        return ConnectionTestResult(False, f"Timed out connecting to {cfg.host}:{cfg.port}.")
    except Exception as exc:
        _log.info("mqtt_test_failed", host=cfg.host, error=str(exc))
        return ConnectionTestResult(False, _reason(exc))


async def test_esphome(cfg: EsphomeConfig, *, timeout_s: float = 8.0) -> ConnectionTestResult:
    """Connect to the ESPHome device and confirm a cover entity is present."""
    if not cfg.host:
        return ConnectionTestResult(False, "No ESPHome host configured.")
    client = APIClient(
        address=cfg.host,
        port=cfg.port,
        password="",
        noise_psk=cfg.api_key,
        client_info="frigate-lpr-test",
    )
    try:
        async with asyncio.timeout(timeout_s):
            await client.connect(login=True)
            entities, _ = await client.list_entities_services()
        covers = [e for e in entities if isinstance(e, CoverInfo)]
        if not covers:
            return ConnectionTestResult(True, "Connected, but no cover entity was found.")
        names = ", ".join(c.name for c in covers[:3])
        return ConnectionTestResult(True, f"Connected. Cover(s): {names}.")
    except TimeoutError:
        return ConnectionTestResult(False, f"Timed out connecting to {cfg.host}:{cfg.port}.")
    except Exception as exc:
        _log.info("esphome_test_failed", host=cfg.host, error=str(exc))
        return ConnectionTestResult(False, _reason(exc))
    finally:
        with contextlib.suppress(Exception):
            await client.disconnect()


async def test_frigate(
    cfg: FrigateConfig, *, timeout_s: float = 5.0, check_config_access: bool = False
) -> ConnectionTestResult:
    """Probe the Frigate HTTP API (``/api/version``).

    With ``check_config_access`` also verify ``/api/config/raw`` is readable — the
    plate sync reads/writes ``lpr.known_plates`` through it, so a Frigate that is
    reachable but refuses the config API (e.g. auth-protected port) must fail.
    """
    base = (cfg.frigate_base_url or "").rstrip("/")
    if not base:
        return ConnectionTestResult(False, "No Frigate base URL configured.")
    try:
        async with httpx.AsyncClient(timeout=timeout_s) as client:
            resp = await client.get(f"{base}/api/version")
            resp.raise_for_status()
            if check_config_access:
                try:
                    (await client.get(f"{base}/api/config/raw")).raise_for_status()
                except httpx.HTTPStatusError as exc:
                    code = exc.response.status_code
                    return ConnectionTestResult(
                        False,
                        f"Frigate is reachable but its config API is not accessible "
                        f"(HTTP {code}); plate sync needs /api/config/raw.",
                    )
        # Cap the echoed body: the base URL is operator-supplied, so this is a
        # reachability check, not a tool for dumping arbitrary response bodies.
        version = resp.text.strip()[:64]
        return ConnectionTestResult(True, f"Connected. Frigate version {version}.")
    except Exception as exc:
        _log.info("frigate_test_failed", base_url=base, error=str(exc))
        return ConnectionTestResult(False, _reason(exc))

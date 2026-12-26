"""Filesystem storage, snapshot provider and connection testers (all offline)."""

from __future__ import annotations

import socket
import ssl
from pathlib import Path
from typing import Any, ClassVar

import aiomqtt
import httpx
import pytest
from tests.fakes import FakeClock

import app.infrastructure.connectivity as conn
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.infrastructure.frigate import snapshot as snap
from app.infrastructure.frigate.snapshot import FrigateSnapshotProvider, MqttSnapshotCache
from app.infrastructure.storage.filesystem import FilesystemSnapshotStorage

pytestmark = pytest.mark.unit


# --------------------------------------------------------------------------- storage
async def test_storage_save_load_delete_roundtrip(tmp_path: Path) -> None:
    storage = FilesystemSnapshotStorage(tmp_path)
    saved = await storage.save(42, b"jpeg-bytes", "image/jpeg")
    assert saved.storage_path.endswith("recognition-42.jpg")
    assert saved.size_bytes == len(b"jpeg-bytes")
    result = await storage.load(saved.storage_path)
    assert result == b"jpeg-bytes"
    await storage.delete(saved.storage_path)
    await storage.delete(saved.storage_path)  # idempotent
    with pytest.raises(FileNotFoundError):
        await storage.load(saved.storage_path)


@pytest.mark.parametrize(
    ("mime", "ext"), [("image/png", "png"), ("image/webp", "webp"), ("application/x", "jpg")]
)
async def test_storage_extension_from_mime(tmp_path: Path, mime: str, ext: str) -> None:
    saved = await FilesystemSnapshotStorage(tmp_path).save(1, b"x", mime)
    assert saved.storage_path.endswith(f".{ext}")


async def test_storage_blocks_path_traversal(tmp_path: Path) -> None:
    storage = FilesystemSnapshotStorage(tmp_path / "base")
    (tmp_path / "base").mkdir()
    (tmp_path / "secret.txt").write_text("nope")
    with pytest.raises(ValueError, match="escapes"):
        await storage.load("../secret.txt")
    with pytest.raises(ValueError, match="escapes"):
        await storage.delete("../../etc/passwd")


async def test_storage_availability_usage_and_listing(tmp_path: Path) -> None:
    storage = FilesystemSnapshotStorage(tmp_path)
    result = await storage.available()
    assert result is True
    result = await FilesystemSnapshotStorage(tmp_path / "missing").available()
    assert result is False
    usage = await storage.usage()
    assert usage is not None
    assert usage.total_bytes > 0
    assert 0.0 <= usage.percent <= 100.0
    result = await FilesystemSnapshotStorage(tmp_path / "missing").usage()
    assert result is None
    await storage.save(1, b"abc", "image/jpeg")
    files = await storage.list_files()
    assert [f.size_bytes for f in files] == [3]
    assert files[0].path.endswith("recognition-1.jpg")


# ------------------------------------------------------------------- snapshot cache
def test_snapshot_cache_ttl_and_bounds() -> None:
    clock = FakeClock()
    cache = MqttSnapshotCache(clock, ttl_s=10, max_entries=2)
    cache.put("a", b"1")
    cache.put("b", b"2")
    cache.put("c", b"3")  # evicts the oldest ("a")
    assert cache.get("a") is None
    assert cache.get("b") == b"2"
    clock.advance(11)
    assert cache.get("b") is None  # expired entries are dropped, not served stale


_REAL_ASYNC_CLIENT = httpx.AsyncClient


def _mock_http(monkeypatch: pytest.MonkeyPatch, module: Any, handler: Any) -> None:
    real = _REAL_ASYNC_CLIENT

    def factory(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
        kwargs["transport"] = httpx.MockTransport(handler)
        return real(*args, **kwargs)

    monkeypatch.setattr(module.httpx, "AsyncClient", factory)


async def test_provider_prefers_event_snapshot(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.url.path)
        return httpx.Response(200, content=b"event-jpg")

    _mock_http(monkeypatch, snap, handler)
    provider = FrigateSnapshotProvider(
        cache=MqttSnapshotCache(FakeClock()), base_url_source=lambda: "http://frigate:5000/"
    )
    result = await provider.fetch("garage", "ev1")
    assert result == b"event-jpg"
    assert seen == ["/api/events/ev1/snapshot.jpg"]


async def test_provider_falls_back_to_camera_then_mqtt(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        if req.url.path.startswith("/api/events"):
            return httpx.Response(404)
        return httpx.Response(200, content=b"camera-jpg")

    _mock_http(monkeypatch, snap, handler)
    cache = MqttSnapshotCache(FakeClock())
    provider = FrigateSnapshotProvider(cache=cache, base_url_source=lambda: "http://f")
    result = await provider.fetch("garage", "ev1")
    assert result == b"camera-jpg"
    assert calls == ["/api/events/ev1/snapshot.jpg", "/api/garage/car/snapshot.jpg"]

    _mock_http(monkeypatch, snap, lambda _r: httpx.Response(500))
    cache.put("garage", b"mqtt-jpg")
    result = await provider.fetch("garage", "ev1")
    assert result == b"mqtt-jpg"


async def test_provider_without_base_url_uses_mqtt_only() -> None:
    cache = MqttSnapshotCache(FakeClock())
    provider = FrigateSnapshotProvider(cache=cache, base_url_source=lambda: None)
    result = await provider.fetch("garage", "e")
    assert result is None
    cache.put("garage", b"x")
    result = await provider.fetch("garage", "e")
    assert result == b"x"


# ------------------------------------------------------------------------ _reason
@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (TimeoutError(), "Timed out."),
        (httpx.ConnectTimeout("t"), "Timed out."),
        (ConnectionRefusedError(), "Connection refused"),
        (httpx.ConnectError("c"), "Connection refused"),
        (socket.gaierror(), "could not be resolved"),
        (ssl.SSLError(), "TLS"),
        (aiomqtt.MqttError("m"), "MQTT error"),
        (httpx.InvalidURL("u"), "Invalid URL"),
        (RuntimeError("secret internal detail"), "see server log"),
    ],
)
def test_reason_is_generic(exc: Exception, expected: str) -> None:
    text = conn._reason(exc)
    assert expected in text
    assert "secret internal detail" not in text


def test_reason_http_status() -> None:
    req = httpx.Request("GET", "http://x")
    err = httpx.HTTPStatusError("bad", request=req, response=httpx.Response(503, request=req))
    assert conn._reason(err) == "HTTP 503 from the server."


# ------------------------------------------------------------------- frigate probe
async def test_frigate_probe_variants(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = await conn.test_frigate(FrigateConfig())
    assert resp.ok is False

    def ok(req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="0.16.1")

    _mock_http(monkeypatch, conn, ok)
    cfg = FrigateConfig(frigate_base_url="http://frigate:5000/")
    res = await conn.test_frigate(cfg)
    assert (res.ok, "0.16.1" in res.detail) == (True, True)
    resp = await conn.test_frigate(cfg, check_config_access=True)
    assert resp.ok is True

    def config_denied(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401 if req.url.path.endswith("raw") else 200, text="v")

    _mock_http(monkeypatch, conn, config_denied)
    denied = await conn.test_frigate(cfg, check_config_access=True)
    assert denied.ok is False
    assert "401" in denied.detail

    _mock_http(monkeypatch, conn, lambda _r: httpx.Response(500))
    failed = await conn.test_frigate(cfg)
    assert (failed.ok, failed.detail) == (False, "HTTP 500 from the server.")


# --------------------------------------------------------------------- mqtt probe
class _FakeMqttClient:
    outcome: BaseException | None = None

    def __init__(self, **_kw: Any) -> None:
        pass

    async def __aenter__(self) -> _FakeMqttClient:
        if self.outcome:
            raise self.outcome
        return self

    async def __aexit__(self, *_a: object) -> None:
        return None


async def test_mqtt_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = await conn.test_mqtt(MqttConfig())
    assert resp.ok is False
    monkeypatch.setattr(conn.aiomqtt, "Client", _FakeMqttClient)
    cfg = MqttConfig(enabled=True, host="broker", tls_enabled=True, tls_ca_cert="/ca.pem")
    _FakeMqttClient.outcome = None
    resp = await conn.test_mqtt(cfg)
    assert resp.ok is True
    _FakeMqttClient.outcome = aiomqtt.MqttError("auth")
    res = await conn.test_mqtt(cfg)
    assert (res.ok, "MQTT error" in res.detail) == (False, True)
    _FakeMqttClient.outcome = TimeoutError()
    assert "Timed out" in (await conn.test_mqtt(cfg)).detail
    _FakeMqttClient.outcome = None


# ------------------------------------------------------------------- esphome probe
class _FakeCover:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeApi:
    entities: ClassVar[list[Any]] = []
    connect_error: BaseException | None = None
    disconnected = 0

    def __init__(self, **_kw: Any) -> None:
        pass

    async def connect(self, login: bool = False) -> None:
        if self.connect_error:
            raise self.connect_error

    async def list_entities_services(self) -> tuple[list[Any], list[Any]]:
        return self.entities, []

    async def disconnect(self) -> None:
        type(self).disconnected += 1


async def test_esphome_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    resp = await conn.test_esphome(EsphomeConfig())
    assert resp.ok is False
    monkeypatch.setattr(conn, "APIClient", _FakeApi)
    monkeypatch.setattr(conn, "CoverInfo", _FakeCover)
    cfg = EsphomeConfig(host="door.local")

    _FakeApi.connect_error = None
    _FakeApi.entities = []
    res = await conn.test_esphome(cfg)
    assert (res.ok, "no cover" in res.detail) == (True, True)

    _FakeApi.entities = [_FakeCover("Garage"), object()]
    res = await conn.test_esphome(cfg)
    assert (res.ok, "Garage" in res.detail) == (True, True)

    _FakeApi.connect_error = ConnectionRefusedError()
    resp = await conn.test_esphome(cfg)
    assert resp.ok is False
    _FakeApi.connect_error = TimeoutError()
    assert "Timed out" in (await conn.test_esphome(cfg)).detail
    assert _FakeApi.disconnected == 4  # always disconnects, even on failure
    _FakeApi.connect_error = None

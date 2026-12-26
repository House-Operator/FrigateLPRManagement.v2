"""Operational endpoints and background jobs of the real container (health, schedulers, metrics)."""

from __future__ import annotations

import asyncio
import types
from typing import Any

import pytest
from httpx import AsyncClient, MockTransport, Request, Response
from tests.e2e.helpers import client_for, login_and_rotate

from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig

pytestmark = pytest.mark.e2e


async def _set_config(app: object, **configs: object) -> None:
    container = app.state.container  # type: ignore[attr-defined]
    async with container.uow_factory() as uow:
        if "mqtt" in configs:
            await uow.config.set_mqtt(configs["mqtt"])  # type: ignore[arg-type]
        if "frigate" in configs:
            await uow.config.set_frigate(configs["frigate"])  # type: ignore[arg-type]
        if "esphome" in configs:
            await uow.config.set_esphome(configs["esphome"])  # type: ignore[arg-type]
    await container._load_config()


async def test_readiness_and_status_when_nothing_is_configured(running_app: object) -> None:
    async with client_for(running_app) as client:
        resp = await client.get("/health/ready")
        assert resp.status_code == 200
        status = await client.get("/health/status")
        assert (status.status_code, status.json()) == (200, {"operational": True})
    health = await running_app.state.container.health_status()  # type: ignore[attr-defined]
    assert health["db"] == "ok"
    assert health["mqtt"] == health["frigate"] == health["esphome"] == "disabled"


async def test_readiness_goes_unavailable_when_a_configured_dependency_is_down(
    running_app: object,
) -> None:
    # An enabled MQTT broker nobody is listening on, and an unreachable ESPHome device.
    await _set_config(
        running_app,
        mqtt=MqttConfig(enabled=True, host="127.0.0.1", port=1),
        esphome=EsphomeConfig(host="127.0.0.1", port=1),
    )
    container = running_app.state.container  # type: ignore[attr-defined]
    container.cover._config = container.config.esphome
    async with client_for(running_app) as client:
        resp = await client.get("/health/ready")
        assert resp.status_code == 503
        resp = await client.get("/health/status")
        assert resp.status_code == 503
    health = await container.health_status()
    assert health["mqtt"] == "error"
    assert health["esphome"] == "error"


async def test_frigate_health_is_probed_and_cached(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    def fake(request: Request) -> Response:
        calls.append(request.url.path)
        return Response(200, text="0.16.0")

    def stub_client(*args: Any, **kwargs: Any) -> AsyncClient:
        return AsyncClient(*args, transport=MockTransport(fake), **kwargs)

    monkeypatch.setattr("app.infrastructure.connectivity.httpx.AsyncClient", stub_client)
    await _set_config(
        running_app, frigate=FrigateConfig(frigate_base_url="http://frigate.test:5000")
    )
    container = running_app.state.container  # type: ignore[attr-defined]
    health = await container.health_status()
    assert health["frigate"] == "ok"
    await container.health_status()
    assert calls.count("/api/version") == 1  # second call served from the 15 s cache


async def test_metrics_endpoint_exposes_datastore_statistics(running_app: object) -> None:
    async with client_for(running_app) as client:
        await login_and_rotate(client)
        body = (await client.get("/metrics")).text
    assert "lpr_db_up" in body
    assert "lpr_db_size_bytes" in body


async def test_scheduled_jobs_run_cleanly_on_an_empty_system(running_app: object) -> None:
    container = running_app.state.container  # type: ignore[attr-defined]
    await container._run_retention()
    await container._run_snapshot_reconcile()
    await container._run_snapshot_capacity()
    jobs = {job.id for job in container.scheduler.get_jobs()}
    assert {"retention-purge", "snapshot-capacity", "frigate-auto-sync"} <= jobs


async def test_scheduled_jobs_swallow_and_log_failures(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = running_app.state.container  # type: ignore[attr-defined]

    async def boom() -> None:
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(container.retention, "purge", boom)
    monkeypatch.setattr(container.snapshot_maintenance, "reconcile", boom)
    monkeypatch.setattr(container.snapshot_maintenance, "enforce_capacity", boom)
    # A failing job must be logged, never propagate into (and kill) the scheduler.
    await container._run_retention()
    await container._run_snapshot_capacity()


async def test_startup_frigate_sync_retries_then_gives_up(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    container = running_app.state.container  # type: ignore[attr-defined]
    from app.domain.values.plate_transfer import FrigateSyncReport, SyncStatus  # noqa: PLC0415

    attempts: list[int] = []

    async def failing(**_kw: object) -> FrigateSyncReport:
        attempts.append(1)
        return FrigateSyncReport(status=SyncStatus.FAILED, detail="down")

    async def ok(**_kw: object) -> FrigateSyncReport:
        attempts.append(1)
        return FrigateSyncReport(status=SyncStatus.OK, detail="")

    async def instant(awaitable: object, timeout: float) -> object:
        # Skip the real 5/15/45/120 s backoff but keep the "no stop signal" semantics.
        awaitable.close()  # type: ignore[attr-defined]
        raise TimeoutError

    monkeypatch.setattr(container.frigate_sync, "sync", failing)
    # Shim only the container's view of asyncio, never the real module (the lifespan
    # teardown of this very test still needs the genuine wait_for).
    shim = types.SimpleNamespace(**{**vars(asyncio), "wait_for": instant})
    monkeypatch.setattr("app.container.asyncio", shim)
    await container._startup_frigate_sync()
    assert len(attempts) == 5  # every backoff step was tried

    attempts.clear()
    monkeypatch.setattr(container.frigate_sync, "sync", ok)
    await container._startup_frigate_sync()
    assert len(attempts) == 1  # first success ends the loop

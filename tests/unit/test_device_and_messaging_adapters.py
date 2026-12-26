"""ESPHome cover, MQTT consume loop and TaskSupervisor with in-memory doubles."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any, ClassVar, cast

import aiomqtt
import pytest
from aioesphomeapi import APIConnectionError, CoverInfo, CoverOperation, CoverState

import app.infrastructure.esphome.cover as cover_mod
import app.infrastructure.mqtt.ingest as mqtt_mod
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.values.enums import DoorState
from app.domain.values.results import DeviceUnavailable, NotConfigured
from app.infrastructure.esphome.cover import EsphomeCover
from app.infrastructure.mqtt.ingest import MqttIngest, desired_subscriptions
from app.infrastructure.tasks.supervisor import TaskSupervisor

pytestmark = pytest.mark.unit


# ------------------------------------------------------------------------ ESPHome
class FakeApiClient:
    instances: ClassVar[list[FakeApiClient]] = []
    connect_error: ClassVar[BaseException | None] = None
    command_error: ClassVar[BaseException | None] = None

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.commands: list[dict[str, Any]] = []
        self.state_cb: Any = None
        self.disconnected = False
        FakeApiClient.instances.append(self)

    async def connect(self, login: bool = False) -> None:
        if FakeApiClient.connect_error:
            raise FakeApiClient.connect_error

    async def list_entities_services(self) -> tuple[list[Any], list[Any]]:
        return [CoverInfo(key=77, name="Garage Door")], []

    def subscribe_states(self, cb: Any) -> None:
        self.state_cb = cb

    def cover_command(self, **kwargs: Any) -> None:
        if FakeApiClient.command_error:
            raise FakeApiClient.command_error
        self.commands.append(kwargs)

    async def disconnect(self) -> None:
        self.disconnected = True


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch) -> type[FakeApiClient]:
    FakeApiClient.instances = []
    FakeApiClient.connect_error = None
    FakeApiClient.command_error = None
    monkeypatch.setattr(cover_mod, "APIClient", FakeApiClient)
    return FakeApiClient


def _cover_cfg(**kw: Any) -> EsphomeConfig:
    return EsphomeConfig(host="door.local", **kw)


async def test_cover_unconfigured_is_inert() -> None:
    cover = EsphomeCover(EsphomeConfig())
    assert cover.is_configured is False
    snap = await cover.get_snapshot()
    assert (snap.state, snap.connected) == (DoorState.UNKNOWN, False)
    with pytest.raises(NotConfigured):
        await cover.open()
    status = await cover.status()
    assert (status.configured, status.connected) == (False, False)


async def test_cover_connects_discovers_entity_and_sends_commands(api: type[FakeApiClient]) -> None:
    cover = EsphomeCover(_cover_cfg(device_name="garage"))
    await cover.open()
    await cover.close()
    await cover.stop()
    client = api.instances[0]
    assert client.commands == [
        {"key": 77, "position": 1.0},
        {"key": 77, "position": 0.0},
        {"key": 77, "stop": True},
    ]
    await cover.connect()  # already connected: no second client
    assert len(api.instances) == 1


@pytest.mark.parametrize(
    ("position", "operation", "expected"),
    [
        (0.5, CoverOperation.IS_OPENING, DoorState.OPENING),
        (0.5, CoverOperation.IS_CLOSING, DoorState.CLOSING),
        (0.0, CoverOperation.IDLE, DoorState.CLOSED),
        (0.01, CoverOperation.IDLE, DoorState.CLOSED),
        (1.0, CoverOperation.IDLE, DoorState.OPEN),
    ],
)
async def test_cover_maps_device_state(
    api: type[FakeApiClient], position: float, operation: CoverOperation, expected: DoorState
) -> None:
    cover = EsphomeCover(_cover_cfg(device_name="garage"))
    await cover.connect()
    client = api.instances[0]
    # A state for a different entity is ignored; ours is applied.
    client.state_cb(CoverState(key=1, position=0.9, current_operation=CoverOperation.IDLE))
    client.state_cb(CoverState(key=77, position=position, current_operation=operation))
    snap = await cover.get_snapshot()
    assert (snap.state, snap.position, snap.connected) == (expected, round(position * 100), True)
    status = await cover.status()
    assert (status.state, status.device_name, status.connect_error) == (expected, "garage", None)


async def test_cover_before_first_state_reports_disconnected(api: type[FakeApiClient]) -> None:
    cover = EsphomeCover(_cover_cfg())
    await cover.connect()
    assert (await cover.get_snapshot()).state is DoorState.DISCONNECTED


async def test_cover_connect_failure_is_reported_not_raised(api: type[FakeApiClient]) -> None:
    api.connect_error = APIConnectionError("refused")
    cover = EsphomeCover(_cover_cfg())
    await cover.connect()
    status = await cover.status()
    assert status.connected is False
    assert status.connect_error is not None
    with pytest.raises(DeviceUnavailable):
        await cover.open()


async def test_cover_command_failure_marks_disconnected(api: type[FakeApiClient]) -> None:
    cover = EsphomeCover(_cover_cfg())
    await cover.connect()
    api.command_error = OSError("broken pipe")
    with pytest.raises(DeviceUnavailable):
        await cover.open()
    api.command_error = None
    await cover.open()  # reconnects transparently
    assert len(api.instances) == 2


async def test_cover_reload_swaps_config(api: type[FakeApiClient]) -> None:
    cover = EsphomeCover(_cover_cfg())
    await cover.connect()
    first = api.instances[0]
    await cover.reload(EsphomeConfig(host="other.local"))
    assert first.disconnected is True
    assert api.instances[1].kwargs["address"] == "other.local"
    await cover.aclose()
    assert api.instances[1].disconnected is True


async def test_cover_aclose_tolerates_disconnect_errors(api: type[FakeApiClient]) -> None:
    cover = EsphomeCover(_cover_cfg())
    await cover.connect()

    async def boom() -> None:
        raise OSError("gone")

    api.instances[0].disconnect = boom  # type: ignore[method-assign]
    await cover.aclose()  # must not raise
    assert cover._client is None
    assert cover._connected is False


# ---------------------------------------------------------------------------- MQTT
class FakeMessages:
    def __init__(self, items: list[Any]) -> None:
        self._items = list(items)

    def __aiter__(self) -> AsyncIterator[Any]:
        return self._gen()

    async def _gen(self) -> AsyncIterator[Any]:
        for item in self._items:
            yield item
        await asyncio.sleep(3600)  # idle broker: the loop's 1 s poll keeps spinning


class FakeMqttClient:
    script: ClassVar[list[Any]] = []
    fail_connect: ClassVar[bool] = False
    subscribed: ClassVar[list[str]] = []
    created: ClassVar[list[dict[str, Any]]] = []

    def __init__(self, **kwargs: Any) -> None:
        FakeMqttClient.created.append(kwargs)
        self.messages = FakeMessages(FakeMqttClient.script)

    async def __aenter__(self) -> FakeMqttClient:
        if FakeMqttClient.fail_connect:
            raise aiomqtt.MqttError("refused")
        return self

    async def __aexit__(self, *_a: object) -> None:
        return None

    async def subscribe(self, topic: str) -> None:
        FakeMqttClient.subscribed.append(topic)


class Sup:
    def __init__(self) -> None:
        self.submitted: list[str] = []

    async def submit(self, key: str, _job: object) -> None:
        self.submitted.append(key)


class Cache:
    def __init__(self) -> None:
        self.items: dict[str, bytes] = {}

    def put(self, camera: str, data: bytes) -> None:
        self.items[camera] = data


def _message(topic: str, payload: Any) -> Any:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return SimpleNamespace(topic=topic, payload=body)


def _make_ingest(
    mqtt: MqttConfig,
) -> tuple[MqttIngest, Sup, Cache]:
    sup, cache = Sup(), Cache()
    ingest = MqttIngest(
        mqtt_source=lambda: mqtt,
        frigate_source=FrigateConfig,
        ingest=cast(Any, None),
        supervisor=cast(Any, sup),
        snapshot_cache=cast(Any, cache),
    )
    return ingest, sup, cache


def test_desired_subscriptions_are_declarative() -> None:
    topics = desired_subscriptions(FrigateConfig(recognition_topic="x/y"))
    assert topics == ["x/y", "frigate/+/+/snapshot"]


async def test_snapshot_and_foreign_topics_are_routed() -> None:
    ingest, sup, cache = _make_ingest(MqttConfig())
    await ingest._dispatch(_message("frigate/garage/car/snapshot", b"jpg"), FrigateConfig())
    assert cache.items == {"garage": b"jpg"}
    await ingest._dispatch(_message("frigate/garage/car/snapshot", "text"), FrigateConfig())
    await ingest._dispatch(_message("other/topic", {"type": "lpr"}), FrigateConfig())
    assert sup.submitted == []


async def test_run_waits_while_disabled_then_stops() -> None:
    ingest, _, _ = _make_ingest(MqttConfig(enabled=False))
    stop = asyncio.Event()
    task = asyncio.create_task(ingest.run(stop))
    await asyncio.sleep(0.05)
    assert ingest.is_connected() is False
    stop.set()
    await asyncio.wait_for(task, 2)


async def test_run_connects_dispatches_and_reloads(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeMqttClient.created, FakeMqttClient.subscribed = [], []
    FakeMqttClient.fail_connect = False
    FakeMqttClient.script = [
        _message(
            FrigateConfig().recognition_topic,
            {"type": "lpr", "plate": "CA1234AB", "camera": "gate", "id": "e1"},
        )
    ]
    monkeypatch.setattr(mqtt_mod.aiomqtt, "Client", FakeMqttClient)
    cfg = MqttConfig(
        enabled=True, host="broker", username="u", password="p", tls_enabled=True, tls_insecure=True
    )
    ingest, sup, _ = _make_ingest(cfg)
    stop = asyncio.Event()
    task = asyncio.create_task(ingest.run(stop))
    for _ in range(100):
        if sup.submitted:
            break
        await asyncio.sleep(0.02)
    assert sup.submitted == ["gate"]
    assert ingest.is_connected() is True
    assert FakeMqttClient.subscribed[:2] == desired_subscriptions(FrigateConfig())
    assert FakeMqttClient.created[0]["hostname"] == "broker"
    assert FakeMqttClient.created[0]["tls_insecure"] is True

    ingest.request_reload()  # reconnect with fresh subscriptions
    for _ in range(200):
        if len(FakeMqttClient.created) >= 2:
            break
        await asyncio.sleep(0.02)
    assert len(FakeMqttClient.created) >= 2

    stop.set()
    await asyncio.wait_for(task, 5)
    assert ingest.is_connected() is False


async def test_run_backs_off_after_connection_error(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeMqttClient.created = []
    FakeMqttClient.fail_connect = True
    monkeypatch.setattr(mqtt_mod.aiomqtt, "Client", FakeMqttClient)
    ingest, _, _ = _make_ingest(MqttConfig(enabled=True, host="broker"))
    stop = asyncio.Event()
    task = asyncio.create_task(ingest.run(stop))
    await asyncio.sleep(0.1)
    assert ingest.is_connected() is False
    assert ingest._attempt == 1  # escalating backoff recorded
    stop.set()
    await asyncio.wait_for(task, 5)
    FakeMqttClient.fail_connect = False


# ------------------------------------------------------------------------ supervisor
async def test_supervisor_runs_jobs_in_order_per_identity() -> None:
    sup = TaskSupervisor(workers=2, queue_max=8)
    sup.start()
    sup.start()  # idempotent
    seen: list[int] = []

    def job(n: int) -> Any:
        async def run() -> None:
            seen.append(n)

        return run

    for n in range(5):
        await sup.submit("camera-a", job(n))
    await sup.drain()
    assert seen == [0, 1, 2, 3, 4]


async def test_supervisor_survives_failing_jobs() -> None:
    sup = TaskSupervisor(workers=1)
    sup.start()
    done = asyncio.Event()

    async def bad() -> None:
        raise RuntimeError("boom")

    async def good() -> None:
        done.set()

    await sup.submit("c", bad)
    await sup.submit("c", good)
    await asyncio.wait_for(done.wait(), 2)
    await sup.drain()


async def test_supervisor_drain_timeout_cancels_stuck_workers() -> None:
    sup = TaskSupervisor(workers=1)
    sup.start()
    gate = asyncio.Event()

    async def stuck() -> None:
        await gate.wait()

    await sup.submit("c", stuck)
    await asyncio.sleep(0.01)
    await sup.drain(timeout_s=0.05)
    assert sup._workers == []
    await sup.drain()  # not started: no-op


async def test_supervisor_drain_before_start_is_a_noop() -> None:
    await TaskSupervisor().drain()


def test_supervisor_clamps_worker_count() -> None:
    assert TaskSupervisor(workers=0)._n == 1

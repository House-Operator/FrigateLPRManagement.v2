"""MQTT ingest adapter.

Thin edge: decode bytes -> validated ``FrigateEvent`` -> submit to the
TaskSupervisor, which runs the ``IngestRecognition`` use-case. Filtering is a
DOMAIN policy, not here. Subscriptions are DECLARATIVE and idempotent — the same
``desired_subscriptions()`` is used at startup and on reload, so a Frigate-config
edit can never silently drop the snapshot handler (v1 gap). Backoff escalates
and only resets after the connection has been stable (v1 reset on any connect).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import Callable

import aiomqtt

from app.core.observability import events_ignored, events_malformed, get_logger
from app.domain.models.config import FrigateConfig, MqttConfig
from app.domain.services.ingest import IngestRecognition
from app.domain.values.frigate import FrigateEvent
from app.domain.values.results import IgnoredEvent, MalformedEvent
from app.infrastructure.frigate.snapshot import MqttSnapshotCache
from app.infrastructure.tasks.supervisor import TaskSupervisor

_log = get_logger("mqtt")

_BACKOFF = (1, 2, 4, 8, 16, 30)
_STABLE_RESET_S = 60.0
_SNAPSHOT_WILDCARD = "frigate/+/+/snapshot"


def desired_subscriptions(frigate: FrigateConfig) -> list[str]:
    """Topics to subscribe to — the single source of truth for startup + reload."""
    return [frigate.recognition_topic, _SNAPSHOT_WILDCARD]


_KNOWN_IGNORED_TYPES = frozenset({"face", "classification", "audio", "object"})


def _ignored_type_label(event_type: str) -> str:
    """Bounded metric label: a broker can send any string, a label per string would leak."""
    return event_type if event_type in _KNOWN_IGNORED_TYPES else "other"


class MqttIngest:
    def __init__(
        self,
        *,
        mqtt_source: Callable[[], MqttConfig],
        frigate_source: Callable[[], FrigateConfig],
        ingest: IngestRecognition,
        supervisor: TaskSupervisor,
        snapshot_cache: MqttSnapshotCache,
    ) -> None:
        self._mqtt_source = mqtt_source
        self._frigate_source = frigate_source
        self._ingest = ingest
        self._supervisor = supervisor
        self._cache = snapshot_cache
        self._reload = asyncio.Event()
        self._connected = asyncio.Event()
        self._attempt = 0

    def is_connected(self) -> bool:
        """True while a broker connection is established (for /health/ready)."""
        return self._connected.is_set()

    def request_reload(self) -> None:
        """Signal the consume loop to reconnect with fresh config/subscriptions."""
        self._reload.set()

    async def run(self, stop: asyncio.Event) -> None:
        _log.info("mqtt_ingest_started")
        while not stop.is_set():
            config = self._mqtt_source()
            if not config.enabled or not config.host:
                await self._wait(stop, 5.0)
                continue
            try:
                await self._consume(config, stop)
            except aiomqtt.MqttError as exc:
                self._connected.clear()
                delay = _BACKOFF[min(self._attempt, len(_BACKOFF) - 1)]
                self._attempt += 1
                cause = str(exc.__cause__) if exc.__cause__ else None
                _log.warning(
                    "mqtt_connection_lost",
                    error=str(exc),
                    cause=cause,
                    retry_in_s=delay,
                )
                await self._wait(stop, delay)
        self._connected.clear()
        _log.info("mqtt_ingest_stopped")

    async def _consume(self, config: MqttConfig, stop: asyncio.Event) -> None:
        tls_params = (
            aiomqtt.TLSParameters(ca_certs=config.tls_ca_cert or None)
            if config.tls_enabled
            else None
        )
        client = aiomqtt.Client(
            hostname=config.host,
            port=config.port,
            username=config.username or None,
            password=config.password or None,
            identifier=config.client_id,
            tls_params=tls_params,
            tls_insecure=config.tls_insecure if config.tls_enabled else None,
        )
        async with client:
            frigate = self._frigate_source()
            topics = desired_subscriptions(frigate)
            for topic in topics:
                await client.subscribe(topic)
            connected_at = asyncio.get_running_loop().time()
            self._attempt = 0
            self._connected.set()
            _log.info("mqtt_connected", host=config.host, topics=topics)

            messages = client.messages.__aiter__()
            while True:
                if stop.is_set():
                    return
                if self._reload.is_set():
                    self._reload.clear()
                    _log.info("mqtt_reloading_subscriptions")
                    return
                if asyncio.get_running_loop().time() - connected_at >= _STABLE_RESET_S:
                    self._attempt = 0
                try:
                    async with asyncio.timeout(1.0):
                        message = await anext(messages)
                except TimeoutError:
                    continue
                except StopAsyncIteration:
                    return
                await self._dispatch(message, frigate)

    async def _dispatch(self, message: aiomqtt.Message, frigate: FrigateConfig) -> None:
        topic = str(message.topic)
        payload = message.payload
        if topic.endswith("/snapshot"):
            parts = topic.split("/")
            if len(parts) >= 2 and isinstance(payload, bytes | bytearray):
                self._cache.put(parts[1], bytes(payload))
            return
        if topic != frigate.recognition_topic:
            return
        try:
            data = json.loads(payload if isinstance(payload, bytes | bytearray | str) else b"{}")
            if not isinstance(data, dict):  # valid JSON, wrong shape: a list/number/string
                raise MalformedEvent(f"expected a JSON object, got {type(data).__name__}")
            event = FrigateEvent.from_frigate_payload(data)
        except IgnoredEvent as ignored:
            # Frigate also publishes face/classification/... updates on this topic. They are
            # not malformed — count them (bounded label) and move on without a warning.
            events_ignored.labels(_ignored_type_label(ignored.event_type)).inc()
            _log.debug("mqtt_event_ignored", type=ignored.event_type)
            return
        except (json.JSONDecodeError, MalformedEvent, TypeError) as exc:
            events_malformed.inc()
            _log.warning("mqtt_malformed_event", error=str(exc))
            return
        await self._supervisor.submit(event.camera, lambda: self._ingest.handle(event))

    @staticmethod
    async def _wait(stop: asyncio.Event, seconds: float) -> None:
        with contextlib.suppress(TimeoutError):  # timed out waiting for stop: just continue
            async with asyncio.timeout(seconds):
                await stop.wait()

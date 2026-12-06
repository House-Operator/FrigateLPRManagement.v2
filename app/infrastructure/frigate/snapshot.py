"""Snapshot provider: Frigate HTTP primary + MQTT in-proc cache fallback.

The domain asks ONE port (``SnapshotProviderPort.fetch``) and never knows the
source. The cache is TTL-bounded and size-capped so a stale image can't linger
and attach to a new recognition (v1: unbounded, un-TTL'd, per-process).
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable

import httpx

from app.core.observability import get_logger
from app.domain.ports.clock import Clock

_log = get_logger("snapshot")


class MqttSnapshotCache:
    """Bounded, TTL'd cache of the latest snapshot bytes per camera."""

    def __init__(self, clock: Clock, *, ttl_s: float = 10.0, max_entries: int = 32) -> None:
        self._clock = clock
        self._ttl = ttl_s
        self._max = max_entries
        self._store: OrderedDict[str, tuple[float, bytes]] = OrderedDict()

    def put(self, camera: str, data: bytes) -> None:
        now = self._clock.now().timestamp()
        self._store[camera] = (now, data)
        self._store.move_to_end(camera)
        while len(self._store) > self._max:
            self._store.popitem(last=False)

    def get(self, camera: str) -> bytes | None:
        entry = self._store.get(camera)
        if entry is None:
            return None
        ts, data = entry
        if (self._clock.now().timestamp() - ts) > self._ttl:
            self._store.pop(camera, None)
            return None
        return data


class FrigateSnapshotProvider:
    def __init__(
        self,
        *,
        cache: MqttSnapshotCache,
        base_url_source: Callable[[], str | None],
        http_timeout_s: float = 5.0,
        object_label: str = "car",
    ) -> None:
        self._cache = cache
        self._base_url_source = base_url_source
        self._timeout = http_timeout_s
        self._label = object_label

    async def fetch(self, camera: str, event_id: str) -> bytes | None:
        base_url = self._base_url_source()
        if base_url:
            # Event-correlated snapshot (v1-review C9/C11): ask Frigate for the
            # image of THIS event, not the camera's latest frame, so a stale image
            # from a different event can't attach to this recognition.
            data = await self._fetch_http(base_url, event_id, camera)
            if data is not None:
                return data
        # MQTT fallback is camera-keyed and best-effort (short TTL bounds staleness).
        return self._cache.get(camera)

    async def _fetch_http(self, base_url: str, event_id: str, camera: str) -> bytes | None:
        base = base_url.rstrip("/")
        # Prefer the event endpoint; fall back to the per-camera object snapshot
        # when the event id is a synthetic one (no real Frigate event).
        urls = [
            f"{base}/api/events/{event_id}/snapshot.jpg",
            f"{base}/api/{camera}/{self._label}/snapshot.jpg",
        ]
        for url in urls:
            try:
                async with httpx.AsyncClient(timeout=self._timeout) as client:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    return resp.content
            except (httpx.HTTPError, httpx.InvalidURL) as exc:
                _log.warning("frigate_http_snapshot_failed", url=url, error=str(exc))
        return None

"""ESPHome/ratgdo garage-cover adapter (implements GarageCoverPort).

Returns a typed ``DoorSnapshot`` — the lossy ``>5% == open`` judgement is NOT
here; the domain decides "fully open". Every device call is wrapped in
``asyncio.timeout`` -> ``DeviceTimeout`` (v1 had no per-call timeouts). The
connection is rebuilt atomically on ``reload`` (no None-window TOCTOU — the
GarageController holds its lock across reload).
"""

from __future__ import annotations

import asyncio

from aioesphomeapi import (
    APIClient,
    APIConnectionError,
    CoverInfo,
    CoverOperation,
    CoverState,
    EntityState,
)

from app.core.observability import get_logger
from app.domain.models.config import EsphomeConfig
from app.domain.values.door import CoverStatus, DoorSnapshot
from app.domain.values.enums import DoorState
from app.domain.values.results import DeviceUnavailable, NotConfigured

_log = get_logger("esphome")


class EsphomeCover:
    def __init__(self, config: EsphomeConfig, *, call_timeout_s: float = 10.0) -> None:
        self._config = config
        self._timeout = call_timeout_s
        self._client: APIClient | None = None
        self._connected = False
        self._cover_key: int | None = config.cover_entity_key
        self._latest: CoverState | None = None
        self._connect_error: str | None = None

    @property
    def is_configured(self) -> bool:
        return bool(self._config.host)

    async def connect(self) -> None:
        if not self.is_configured or self._connected:
            return
        client = APIClient(
            address=self._config.host,
            port=self._config.port,
            password="",
            noise_psk=self._config.api_key,
            client_info="frigate-lpr",
        )
        try:
            async with asyncio.timeout(self._timeout):
                await client.connect(login=True)
                entities, _ = await client.list_entities_services()
            if self._cover_key is None:
                for entity in entities:
                    if isinstance(entity, CoverInfo):
                        self._cover_key = entity.key
                        break
            client.subscribe_states(self._on_state)
        except (APIConnectionError, TimeoutError, OSError) as exc:
            _log.warning("esphome_connect_failed", host=self._config.host, error=str(exc))
            self._connect_error = str(exc)
            self._connected = False
            return
        self._client = client
        self._connected = True
        self._connect_error = None
        _log.info("esphome_connected", host=self._config.host, cover_key=self._cover_key)

    def _on_state(self, state: EntityState) -> None:
        if isinstance(state, CoverState) and (
            self._cover_key is None or state.key == self._cover_key
        ):
            self._latest = state

    async def open(self) -> None:
        await self._command(position=1.0)

    async def close(self) -> None:
        await self._command(position=0.0)

    async def stop(self) -> None:
        await self._command(stop=True)

    async def _command(self, **kwargs: object) -> None:
        if not self.is_configured:
            raise NotConfigured("esphome cover not configured")
        await self._ensure_connected()
        if self._client is None or self._cover_key is None:
            raise DeviceUnavailable("esphome cover unavailable")
        try:
            # cover_command is synchronous (queues the frame on the connection).
            self._client.cover_command(key=self._cover_key, **kwargs)
        except (APIConnectionError, OSError) as exc:
            self._connected = False
            raise DeviceUnavailable(str(exc)) from exc

    async def get_snapshot(self) -> DoorSnapshot:
        if not self.is_configured:
            return DoorSnapshot(DoorState.UNKNOWN, None, connected=False)
        await self._ensure_connected()
        if not self._connected or self._latest is None:
            return DoorSnapshot(DoorState.DISCONNECTED, None, connected=self._connected)
        position = round(self._latest.position * 100)
        return DoorSnapshot(
            state=self._map_state(self._latest, position),
            position=position,
            connected=True,
        )

    async def status(self) -> CoverStatus:
        snap = await self.get_snapshot()
        return CoverStatus(
            configured=self.is_configured,
            connected=snap.connected,
            state=snap.state,
            position=snap.position,
            device_name=self._config.device_name or None,
            connect_error=self._connect_error,
        )

    async def reload(self, config: EsphomeConfig) -> None:
        await self.aclose()
        self._config = config
        self._cover_key = config.cover_entity_key
        self._latest = None
        self._connect_error = None
        await self.connect()

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                async with asyncio.timeout(self._timeout):
                    await self._client.disconnect()
            except (APIConnectionError, TimeoutError, OSError) as exc:
                _log.warning("esphome_disconnect_failed", error=str(exc))
        self._client = None
        self._connected = False

    # -- helpers ------------------------------------------------------------
    async def _ensure_connected(self) -> None:
        if not self._connected:
            await self.connect()

    @staticmethod
    def _map_state(state: CoverState, position: int) -> DoorState:
        op = state.current_operation
        if op == CoverOperation.IS_OPENING:
            return DoorState.OPENING
        if op == CoverOperation.IS_CLOSING:
            return DoorState.CLOSING
        if position <= 1:
            return DoorState.CLOSED
        return DoorState.OPEN

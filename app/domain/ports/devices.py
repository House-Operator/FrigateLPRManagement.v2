"""Device ports — the garage cover."""

from __future__ import annotations

from typing import Protocol

from app.domain.models.config import EsphomeConfig
from app.domain.values.door import CoverStatus, DoorSnapshot


class GarageCoverPort(Protocol):
    """A garage-door cover (ratgdo via ESPHome in production).

    Every method may raise ``DeviceUnavailable``/``DeviceTimeout``; adapters
    wrap each device call in ``asyncio.timeout`` (v1 gap: no device timeouts).
    """

    @property
    def is_configured(self) -> bool:
        raise NotImplementedError

    async def open(self) -> None:
        raise NotImplementedError

    async def close(self) -> None:
        raise NotImplementedError

    async def stop(self) -> None:
        raise NotImplementedError

    async def get_snapshot(self) -> DoorSnapshot:
        """Return the current typed door state/position."""

    async def status(self) -> CoverStatus:
        """Return a richer status snapshot for the UI/API."""

    async def reload(self, config: EsphomeConfig) -> None:
        """Atomically re-point the adapter at a new device configuration."""

    async def aclose(self) -> None:
        """Disconnect and release device resources."""

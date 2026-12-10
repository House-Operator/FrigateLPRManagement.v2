"""Port to Frigate's ``lpr.known_plates`` configuration."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Protocol


class FrigateKnownPlatesPort(Protocol):
    @property
    def is_configured(self) -> bool:
        raise NotImplementedError

    async def read(self) -> dict[str, tuple[str, ...]]:
        """Current ``known_plates`` ({} when absent). Raises ``FrigateSyncError``."""

    async def add(self, wanted: Mapping[str, Sequence[str]], *, restart: bool = False) -> int:
        """Merge ``wanted`` into Frigate's config, preserving everything else.

        Re-reads the live config, adds only what is missing (dedup by normalized
        plate), writes only if something changed, and returns the number of plate
        entries added. With ``restart`` the save also restarts Frigate so the new
        plates take effect (only when something was written). Raises ``FrigateSyncError``.
        """

    async def restart(self) -> None:
        """Restart Frigate now (``POST /api/restart``). Raises ``FrigateSyncError``."""

"""Door-related value objects. The adapter returns structured state; the
*domain* decides "fully open" from an owned threshold (v1 lossy >5% removed)."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.values.enums import DoorState


@dataclass(frozen=True, slots=True)
class DoorSnapshot:
    """A point-in-time reading from the garage cover.

    ``position`` is 0-100 (closed-open) or ``None`` when the device does not
    report a position. ``connected`` is False when the ESPHome link is down.
    """

    state: DoorState
    position: int | None
    connected: bool

    @property
    def is_moving(self) -> bool:
        return self.state in (DoorState.OPENING, DoorState.CLOSING)

    def at_least(self, threshold: int) -> bool:
        """True if the door is open to at least ``threshold`` percent."""
        if self.position is not None:
            return self.position >= threshold
        return self.state is DoorState.OPEN


@dataclass(frozen=True, slots=True)
class CoverStatus:
    """A richer status snapshot surfaced to the UI/API."""

    configured: bool
    connected: bool
    state: DoorState
    position: int | None
    device_name: str | None = None
    connect_error: str | None = None

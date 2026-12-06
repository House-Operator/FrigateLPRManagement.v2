"""Door "fully open" judgement (pure). The threshold lives in the domain, not
the adapter — v1's lossy ``position > 5% == open`` is removed."""

from __future__ import annotations

from app.domain.values.door import DoorSnapshot
from app.domain.values.tuning import GarageTuning


def is_fully_open(snapshot: DoorSnapshot, tuning: GarageTuning) -> bool:
    """True when the door is open to at least the configured threshold."""
    return snapshot.at_least(tuning.open_position)

"""Plate-resolution result (cache -> DB -> label match)."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.domain.values.plate import CachedPlate


class MatchVia(StrEnum):
    TEXT = "text"  # normalized OCR text matched a monitored plate
    LABEL = "label"  # Frigate vehicle label matched owner_name/allowed_labels
    NONE = "none"  # no match — unknown vehicle


@dataclass(frozen=True, slots=True)
class MatchResult:
    """Outcome of resolving a recognition against monitored plates."""

    normalized: str
    plate: CachedPlate | None
    via: MatchVia

    @property
    def is_monitored(self) -> bool:
        return self.plate is not None

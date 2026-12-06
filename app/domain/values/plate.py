"""Cached-plate value object and the negative-cache sentinel.

Replaces v1's magic ``{"monitored": False}`` dict with a typed sentinel, and the
stringly-keyed cache dict with a typed object that owns its (de)serialization.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Final


@dataclass(frozen=True, slots=True)
class CachedPlate:
    """A monitored plate as held in the cache / resolved by the resolver."""

    plate_id: int
    normalized_plate_number: str
    owner_name: str
    allowed_labels: tuple[str, ...]
    enabled: bool
    user_owner_id: int | None = None

    @property
    def cooldown_key(self) -> str:
        """Stable per-vehicle cooldown key (OCR variants share one window)."""
        return f"plate:{self.plate_id}"

    def to_cache(self) -> str:
        return json.dumps(
            {
                "plate_id": self.plate_id,
                "normalized_plate_number": self.normalized_plate_number,
                "owner_name": self.owner_name,
                "allowed_labels": list(self.allowed_labels),
                "enabled": self.enabled,
                "user_owner_id": self.user_owner_id,
            }
        )

    @classmethod
    def from_cache(cls, raw: str) -> CachedPlate:
        data = json.loads(raw)
        return cls(
            plate_id=int(data["plate_id"]),
            normalized_plate_number=str(data["normalized_plate_number"]),
            owner_name=str(data.get("owner_name", "")),
            allowed_labels=tuple(data.get("allowed_labels", [])),
            enabled=bool(data.get("enabled", True)),
            user_owner_id=data.get("user_owner_id"),
        )


class _NotMonitored:
    """Sentinel: this plate was looked up and is NOT monitored (negative cache)."""

    __slots__ = ()
    _TOKEN: Final = "__not_monitored__"  # noqa: S105 - sentinel token, not a secret

    def to_cache(self) -> str:
        return self._TOKEN

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return "NOT_MONITORED"


NOT_MONITORED: Final = _NotMonitored()

# What the cache layer may return: a hit (CachedPlate), a negative hit, or a miss.
CacheLookup = CachedPlate | _NotMonitored | None

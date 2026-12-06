"""Plate domain entity and partial-update spec."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


@dataclass(frozen=True, slots=True)
class Plate:
    """A monitored (or disabled) license plate."""

    id: int
    plate_number: str
    normalized_plate_number: str
    owner_name: str
    apartment: str | None
    building: str | None
    enabled: bool
    allowed_labels: tuple[str, ...]
    user_owner_id: int | None
    created_by: int | None
    created_at: datetime
    updated_at: datetime


@dataclass(frozen=True, slots=True)
class NewPlate:
    """Data required to create a plate."""

    plate_number: str
    normalized_plate_number: str
    owner_name: str
    apartment: str | None = None
    building: str | None = None
    enabled: bool = True
    allowed_labels: tuple[str, ...] = field(default_factory=tuple)
    user_owner_id: int | None = None
    created_by: int | None = None


class PlateUpdate(BaseModel):
    """A partial update. Only fields *explicitly set* are applied.

    ``changed_fields()`` uses pydantic's ``model_fields_set`` so an empty string
    or empty list counts as a provided value — fixing v1's ``X or existing.X``
    falsy-revert bug.
    """

    model_config = ConfigDict(extra="forbid")

    plate_number: str | None = None
    owner_name: str | None = None
    apartment: str | None = None
    building: str | None = None
    enabled: bool | None = None
    allowed_labels: tuple[str, ...] | None = None
    user_owner_id: int | None = None

    def changed_fields(self) -> dict[str, Any]:
        """Return only the fields the caller explicitly provided."""
        return {name: getattr(self, name) for name in self.model_fields_set}

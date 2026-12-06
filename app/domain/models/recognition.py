"""Recognition + snapshot domain entities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from app.domain.values.enums import AuditAction, GarageActionStatus


@dataclass(frozen=True, slots=True)
class PlateRecognition:
    """One recognition event (known or unknown vehicle)."""

    id: int
    plate_id: int | None
    plate_number: str
    vehicle_name: str | None
    camera: str
    event_id: str | None
    recognized_at: datetime
    garage_action: AuditAction | None
    garage_action_status: GarageActionStatus | None
    snapshot_id: int | None
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NewRecognition:
    """Data required to record a recognition."""

    plate_number: str
    camera: str
    event_id: str
    plate_id: int | None = None
    vehicle_name: str | None = None
    garage_action: AuditAction | None = None
    garage_action_status: GarageActionStatus | None = None


@dataclass(frozen=True, slots=True)
class Snapshot:
    """A stored camera snapshot linked to a recognition."""

    id: int
    recognition_id: int
    storage_path: str
    mime_type: str
    size_bytes: int
    created_at: datetime

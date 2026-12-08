"""API request/response schemas (pydantic). Secrets are write-only."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, EmailStr, Field

from app.domain.models.config import (
    DEFAULT_AUTO_SYNC_INTERVAL_MIN,
    MAX_AUTO_SYNC_INTERVAL_MIN,
    MIN_AUTO_SYNC_INTERVAL_MIN,
)
from app.domain.values.enums import Role, SyncDirection


class LoginRequest(BaseModel):
    email: EmailStr = Field(max_length=254)
    password: str = Field(max_length=128)  # bound before argon2 sees it


class ChangePasswordRequest(BaseModel):
    new_password: str = Field(min_length=12, max_length=128)


class UserOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    email: str
    role: Role
    is_active: bool
    must_change_password: bool
    created_at: datetime


class SessionUserOut(UserOut):
    """The signed-in user as this session sees them (role may be capped)."""

    restricted: bool = False  # True => password-only session, privileged role capped
    auth_method: str = "password"


class UserCreate(BaseModel):
    email: EmailStr
    password: str = Field(min_length=12, max_length=128)
    role: Role = Role.VIEWER


class UserUpdate(BaseModel):
    role: Role | None = None
    is_active: bool | None = None


class PlateOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    plate_number: str
    normalized_plate_number: str
    owner_name: str
    apartment: str | None
    building: str | None
    enabled: bool
    allowed_labels: list[str]
    user_owner_id: int | None
    created_at: datetime
    updated_at: datetime


class PlateCreate(BaseModel):
    plate_number: str = Field(min_length=1, max_length=32)
    owner_name: str = Field(default="", max_length=255)
    apartment: str | None = None
    building: str | None = None
    enabled: bool = True
    allowed_labels: list[str] = Field(default_factory=list)
    user_owner_id: int | None = None


class PlatePatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plate_number: str | None = None
    owner_name: str | None = None
    apartment: str | None = None
    building: str | None = None
    enabled: bool | None = None
    allowed_labels: list[str] | None = None
    user_owner_id: int | None = None


class ImportReportOut(BaseModel):
    created: int
    updated: int
    unchanged: int
    duplicates_merged: int


class FrigateSyncOut(BaseModel):
    status: str
    detail: str
    summary: str
    imported: ImportReportOut | None
    exported: int
    already_in_frigate: int
    skipped_entries: list[str]
    unlabeled: int
    restarted: bool = False


class PlateImportOut(ImportReportOut):
    """JSON import result; ``frigate`` is null when reconciliation was not requested."""

    frigate: FrigateSyncOut | None = None


class RecognitionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: int
    plate_id: int | None
    plate_number: str
    vehicle_name: str | None
    camera: str
    recognized_at: datetime
    garage_action: str | None
    garage_action_status: str | None
    snapshot_id: int | None


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


class GarageStatusOut(BaseModel):
    configured: bool
    connected: bool
    state: str
    position: int | None
    device_name: str | None


class GarageActionOut(BaseModel):
    status: str
    detail: str


class MqttConfigIn(BaseModel):
    enabled: bool = False
    host: str = ""
    port: int = 1883
    username: str | None = None
    password: str | None = None  # write-only; omit to keep existing
    client_id: str = "frigate-lpr"
    tls_enabled: bool = False
    tls_ca_cert: str | None = None
    tls_insecure: bool = False


class MqttConfigOut(BaseModel):
    enabled: bool
    host: str
    port: int
    username: str | None
    password_configured: bool
    client_id: str
    tls_enabled: bool


class CameraIn(BaseModel):
    name: str
    min_score: float = 0.0


class FrigateConfigIn(BaseModel):
    recognition_topic: str = "frigate/tracked_object_update"
    frigate_base_url: str | None = None
    cameras: list[CameraIn] = Field(default_factory=list)
    global_min_score: float = 0.0
    # Plate sync with Frigate's lpr.known_plates (all off by default).
    auto_sync_enabled: bool = False
    auto_sync_direction: SyncDirection = SyncDirection.BOTH
    auto_sync_interval_minutes: int = Field(
        DEFAULT_AUTO_SYNC_INTERVAL_MIN, ge=MIN_AUTO_SYNC_INTERVAL_MIN, le=MAX_AUTO_SYNC_INTERVAL_MIN
    )
    push_on_plate_change: bool = False
    restart_after_change: bool = False


class FrigateConfigOut(FrigateConfigIn):
    pass


class EsphomeConfigIn(BaseModel):
    host: str = ""
    port: int = 6053
    api_key: str | None = None  # write-only; omit to keep existing
    device_name: str = ""
    cover_entity_key: int | None = None


class EsphomeConfigOut(BaseModel):
    host: str
    port: int
    api_key_configured: bool
    device_name: str
    cover_entity_key: int | None


class ConnectionTestOut(BaseModel):
    ok: bool
    detail: str

"""Integration config domain models (MQTT / Frigate / ESPHome).

These carry *decrypted* secret values for use by adapters. The API/UI layer
returns only ``*_configured`` booleans — secrets are write-only (never read back).
Connection settings live in the DB and are edited via the admin UI (as in v1).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.domain.values.enums import SyncDirection
from app.domain.values.tuning import CameraFilter

# Defaults declared ONCE here, referenced everywhere (v1 had divergent defaults).
DEFAULT_RECOGNITION_TOPIC = "frigate/tracked_object_update"
DEFAULT_MQTT_PORT = 1883
DEFAULT_ESPHOME_PORT = 6053
DEFAULT_AUTO_SYNC_INTERVAL_MIN = 15
MIN_AUTO_SYNC_INTERVAL_MIN = 1
MAX_AUTO_SYNC_INTERVAL_MIN = 1440


@dataclass(frozen=True, slots=True)
class MqttConfig:
    enabled: bool = False
    host: str = ""
    port: int = DEFAULT_MQTT_PORT
    username: str | None = None
    password: str | None = None
    client_id: str = "frigate-lpr"
    tls_enabled: bool = False
    tls_ca_cert: str | None = None
    tls_insecure: bool = False

    @property
    def password_configured(self) -> bool:
        return bool(self.password)


@dataclass(frozen=True, slots=True)
class FrigateConfig:
    recognition_topic: str = DEFAULT_RECOGNITION_TOPIC
    frigate_base_url: str | None = None
    cameras: tuple[CameraFilter, ...] = field(default_factory=tuple)
    global_min_score: float = 0.0
    # --- plate sync with Frigate's lpr.known_plates (all opt-in) -------------
    auto_sync_enabled: bool = False  # periodic background sync
    auto_sync_direction: SyncDirection = SyncDirection.BOTH
    auto_sync_interval_minutes: int = DEFAULT_AUTO_SYNC_INTERVAL_MIN
    push_on_plate_change: bool = False  # push a plate to Frigate soon after it is added/edited
    restart_after_change: bool = False  # restart Frigate whenever plates were added to its config


@dataclass(frozen=True, slots=True)
class EsphomeConfig:
    host: str = ""
    port: int = DEFAULT_ESPHOME_PORT
    api_key: str | None = None
    device_name: str = ""
    cover_entity_key: int | None = None

    @property
    def configured(self) -> bool:
        return bool(self.host)

    @property
    def api_key_configured(self) -> bool:
        return bool(self.api_key)

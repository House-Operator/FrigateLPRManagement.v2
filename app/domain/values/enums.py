"""Enumerations shared across the domain (typed, never bare strings)."""

from __future__ import annotations

from enum import StrEnum


class Role(StrEnum):
    """User role. Ordering: ADMIN > OPERATOR > VIEWER."""

    ADMIN = "admin"
    OPERATOR = "operator"
    VIEWER = "viewer"

    @property
    def rank(self) -> int:
        return {Role.VIEWER: 1, Role.OPERATOR: 2, Role.ADMIN: 3}[self]

    def satisfies(self, required: Role) -> bool:
        """True if this role is at least as privileged as ``required``."""
        return self.rank >= required.rank


class DoorState(StrEnum):
    """Physical door state as reported by the ESPHome cover adapter."""

    OPENING = "opening"
    CLOSING = "closing"
    OPEN = "open"
    CLOSED = "closed"
    DISCONNECTED = "disconnected"
    RESTARTING = "restarting"
    UNKNOWN = "unknown"


class OpenSource(StrEnum):
    """Why an open command was issued."""

    AUTO = "auto"
    MANUAL = "manual"


class GarageActionStatus(StrEnum):
    """Terminal outcome of a garage command, recorded on the recognition."""

    SUCCESS = "success"
    PARTIAL = "partial"
    IN_PROGRESS = "in_progress"
    COOLDOWN = "cooldown"
    NOT_CONFIGURED = "not_configured"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"


class SyncDirection(StrEnum):
    """Which way an automatic Frigate plate sync moves data."""

    BOTH = "both"
    TO_FRIGATE = "to_frigate"  # app DB -> Frigate known_plates
    FROM_FRIGATE = "from_frigate"  # Frigate known_plates -> app DB


class AuditAction(StrEnum):
    """Audit-log action names (the activity filter derives from this enum)."""

    GARAGE_OPEN_AUTO = "garage_open_auto"
    GARAGE_OPEN_MANUAL = "garage_open_manual"
    GARAGE_CLOSE_MANUAL = "garage_close_manual"
    PLATE_CREATED = "plate_created"
    PLATE_UPDATED = "plate_updated"
    PLATE_DELETED = "plate_deleted"
    PLATES_IMPORTED = "plates_imported"
    PLATES_EXPORTED = "plates_exported"
    PLATES_FRIGATE_SYNC = "plates_frigate_sync"
    FRIGATE_RESTARTED = "frigate_restarted"
    USER_CREATED = "user_created"
    USER_UPDATED = "user_updated"
    USER_DELETED = "user_deleted"
    CONFIG_UPDATED = "config_updated"  # kept for backward-compat with existing rows
    CONFIG_MQTT_UPDATED = "config_mqtt_updated"
    CONFIG_FRIGATE_UPDATED = "config_frigate_updated"
    CONFIG_ESPHOME_UPDATED = "config_esphome_updated"
    RETENTION_PURGE = "retention_purge"
    RETENTION_SNAPSHOT_CLEANUP = "retention_snapshot_cleanup"
    RECOGNITION_DELETED = "recognition_deleted"
    RECOGNITIONS_CLEARED = "recognitions_cleared"
    LOGIN_SUCCESS = "login_success"
    LOGIN_FAILURE = "login_failure"
    LOGOUT = "logout"
    PASSWORD_CHANGED = "password_changed"  # noqa: S105
    PASSKEY_REGISTERED = "passkey_registered"
    PASSKEY_DELETED = "passkey_deleted"
    PASSKEY_LOGIN = "passkey_login"

    @classmethod
    def garage_actions(cls) -> tuple[AuditAction, ...]:
        """Actions shown on the garage activity feed."""
        return (cls.GARAGE_OPEN_AUTO, cls.GARAGE_OPEN_MANUAL, cls.GARAGE_CLOSE_MANUAL)

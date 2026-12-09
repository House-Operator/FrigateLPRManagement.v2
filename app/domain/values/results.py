"""Typed domain errors and command outcomes.

One error convention across the whole domain: *expected* outcomes are typed
results/optionals; *exceptional* states are ``DomainError`` subclasses,
translated to HTTP/UI at the edge. No ``dict[str, Any]`` ever crosses a layer.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto

from app.domain.values.enums import GarageActionStatus


class DomainError(Exception):
    """Base class for all domain-level errors."""


class ConfigError(DomainError):
    """A required integration/config value is missing or invalid."""


class NotConfigured(ConfigError):
    """A device/integration has not been configured yet."""


class DeviceUnavailable(DomainError):
    """The physical device could not be reached or is disconnected."""


class DeviceTimeout(DeviceUnavailable):
    """A device call exceeded its per-call timeout."""


class TransientInfra(DomainError):
    """A transient infrastructure failure (Redis/DB blip) — retryable."""


class MalformedEvent(DomainError):
    """An ingest payload failed validation and was rejected."""


class IgnoredEvent(DomainError):
    """A well-formed Frigate message that is not for us (e.g. ``type: face``) — skip quietly."""

    def __init__(self, event_type: str) -> None:
        super().__init__(f"not an LPR event: {event_type!r}")
        self.event_type = event_type


class PlateAlreadyExists(DomainError):
    """A plate with the same normalized number already exists."""


class EntityNotFound(DomainError):
    """A requested entity does not exist."""


class PermissionDenied(DomainError):
    """The actor is not authorized for the requested object/action."""


class AuthenticationError(DomainError):
    """Login failed or the session/token is invalid."""


class RateLimited(DomainError):
    """A rate limit or minimum-interval guard rejected the request."""

    def __init__(self, retry_after_s: float = 0.0, message: str = "rate limited") -> None:
        super().__init__(message)
        self.retry_after_s = retry_after_s


class ProtectedAdminError(DomainError):
    """Refused: would remove/demote the last protected admin."""


class PasswordPolicyViolation(DomainError):
    """A password failed the strength or policy check."""


# ---------------------------------------------------------------------------
# Cooldown outcome (fail-closed by default — v1 C3)
# ---------------------------------------------------------------------------
class CooldownOutcome(StrEnum):
    ACQUIRED = auto()  # the caller owns the cooldown window; proceed
    BLOCKED = auto()  # a previous open still holds the window; skip
    DENIED_UNAVAILABLE = auto()  # fail-closed: guard unavailable, deny the actuator


# ---------------------------------------------------------------------------
# Garage command result
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class GarageResult:
    """Outcome of a garage open/close command."""

    status: GarageActionStatus
    detail: str = ""

    @property
    def is_success(self) -> bool:
        return self.status is GarageActionStatus.SUCCESS


class InvalidImport(DomainError):
    """An imported document failed validation (nothing was written)."""


class FrigateSyncError(DomainError):
    """Frigate could not be read/written (unreachable, rejected, unexpected shape)."""

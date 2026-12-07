"""Server-side session value objects."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from app.domain.models.user import User


class AuthMethod(StrEnum):
    """How the session's user proved who they are."""

    PASSWORD = "password"  # noqa: S105 - enum label, not a credential
    PASSKEY = "passkey"


@dataclass(frozen=True, slots=True)
class SessionData:
    user_id: int
    method: AuthMethod


@dataclass(frozen=True, slots=True)
class ResolvedSession:
    """A live session: the *effective* user (possibly downgraded) + how they signed in."""

    user: User
    method: AuthMethod
    restricted: bool  # True => role was capped because the session is password-only

"""User domain entity."""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime

from app.domain.values.enums import Role


@dataclass(frozen=True, slots=True)
class User:
    """An application user. ``hashed_password`` is argon2; never the plaintext."""

    id: int
    email: str
    role: Role
    is_active: bool
    hashed_password: str
    must_change_password: bool
    created_at: datetime

    def with_role(self, role: Role) -> User:
        return replace(self, role=role)


@dataclass(frozen=True, slots=True)
class NewUser:
    """Data required to create a user (no id yet)."""

    email: str
    role: Role
    hashed_password: str
    is_active: bool = True
    must_change_password: bool = True

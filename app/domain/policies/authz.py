"""Centralized authorization (pure). One object-level check reused by every
plate/recognition/snapshot handler — closes v1's snapshot IDOR."""

from __future__ import annotations

from app.domain.models.user import User
from app.domain.values.enums import Role
from app.domain.values.results import PermissionDenied


def ensure_role(actor: User, required: Role) -> None:
    if not actor.role.satisfies(required):
        raise PermissionDenied(f"requires role >= {required.value}")


def can_access_owned(actor: User, owner_id: int | None) -> bool:
    """True if the actor may access an object owned by ``owner_id``."""
    if actor.role is Role.ADMIN:
        return True
    return owner_id is not None and owner_id == actor.id


def ensure_can_access_owned(actor: User, owner_id: int | None) -> None:
    if not can_access_owned(actor, owner_id):
        raise PermissionDenied("not authorized for this object")


def scope_owner_filter(actor: User) -> int | None:
    """Owner id to filter list queries by (None = unrestricted, for admins)."""
    return None if actor.role is Role.ADMIN else actor.id

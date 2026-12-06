"""AuthService — login, bootstrap admin, password change.

Server-side sessions (handled by the UI/API edge) mean logout/deactivation are
real revocations; this service only owns credential verification + user state.
"""

from __future__ import annotations

import secrets
from dataclasses import dataclass

from app.core.security import (
    WeakPasswordError,
    hash_password,
    needs_rehash,
    validate_password_strength,
    verify_password,
)
from app.domain.models.audit import NewAuditLog
from app.domain.models.user import NewUser, User
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction, Role
from app.domain.values.results import AuthenticationError, EntityNotFound, PasswordPolicyViolation


@dataclass(frozen=True, slots=True)
class BootstrapResult:
    user: User
    generated_password: str | None  # printed ONCE to logs when auto-generated


class AuthService:
    def __init__(self, *, uow_factory: UnitOfWorkFactory) -> None:
        self._uow_factory = uow_factory

    async def authenticate(self, email: str, password: str) -> User:
        async with self._uow_factory() as uow:
            user = await uow.users.get_by_email(email.strip().lower())
            # Verify even when the user is missing to reduce timing oracles.
            reference = user.hashed_password if user else hash_password("invalid")
            ok = verify_password(reference, password)
            if user is None or not ok or not user.is_active:
                await uow.audit.record(
                    NewAuditLog(action=AuditAction.LOGIN_FAILURE, notes=email.strip().lower())
                )
                raise AuthenticationError("invalid credentials")
            if needs_rehash(user.hashed_password):
                await uow.users.update(user.id, {"hashed_password": hash_password(password)})
            await uow.audit.record(
                NewAuditLog(action=AuditAction.LOGIN_SUCCESS, actor_id=user.id, notes=user.email)
            )
            return user

    async def load_user(self, user_id: int) -> User | None:
        """Load the live user for a session (enforces deactivation on each request)."""
        async with self._uow_factory() as uow:
            return await uow.users.get(user_id)

    async def change_password(self, user_id: int, new_password: str) -> None:
        try:
            validate_password_strength(new_password)
        except WeakPasswordError as exc:
            raise PasswordPolicyViolation(str(exc)) from exc
        async with self._uow_factory() as uow:
            user = await uow.users.get(user_id)
            if user is None:
                raise EntityNotFound("user not found")
            await uow.users.update(
                user_id,
                {"hashed_password": hash_password(new_password), "must_change_password": False},
            )
            await uow.audit.record(
                NewAuditLog(action=AuditAction.PASSWORD_CHANGED, actor_id=user_id, notes=user.email)
            )

    async def record_logout(self, user_id: int) -> None:
        async with self._uow_factory() as uow:
            user = await uow.users.get(user_id)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.LOGOUT,
                    actor_id=user_id,
                    notes=user.email if user else None,
                )
            )

    async def bootstrap_admin(self, email: str, password: str | None) -> BootstrapResult | None:
        """Create the first admin if no users exist. Returns the generated
        password (if any) so the caller can print it ONCE. Idempotent: returns
        None when users already exist."""
        async with self._uow_factory() as uow:
            if await uow.users.count() > 0:
                return None
            generated: str | None = None
            if not password:
                generated = secrets.token_urlsafe(18)
                password = generated
            else:
                # An operator-supplied bootstrap password must meet the policy,
                # else refuse to boot (v1-review C6) — matching the secret validator.
                try:
                    validate_password_strength(password)
                except WeakPasswordError as exc:
                    raise PasswordPolicyViolation(str(exc)) from exc
            user = await uow.users.create(
                NewUser(
                    email=email.strip().lower(),
                    role=Role.ADMIN,
                    hashed_password=hash_password(password),
                    is_active=True,
                    must_change_password=True,
                )
            )
        return BootstrapResult(user=user, generated_password=generated)

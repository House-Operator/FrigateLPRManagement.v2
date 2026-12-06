"""UserService — admin user management with the protected-admin invariant.

The "can't remove/demote the last admin" rule is an explicit domain invariant,
not v1's magic ``user_id == 1`` check.
"""

from __future__ import annotations

from app.core.security import WeakPasswordError, hash_password, validate_password_strength
from app.domain.models.audit import NewAuditLog
from app.domain.models.user import NewUser, User
from app.domain.policies.authz import ensure_role
from app.domain.ports.uow import UnitOfWork, UnitOfWorkFactory
from app.domain.values.enums import AuditAction, Role
from app.domain.values.results import EntityNotFound, PasswordPolicyViolation, ProtectedAdminError


class UserService:
    def __init__(self, *, uow_factory: UnitOfWorkFactory) -> None:
        self._uow_factory = uow_factory

    async def list(self, actor: User, *, limit: int = 100, offset: int = 0) -> list[User]:
        ensure_role(actor, Role.ADMIN)
        async with self._uow_factory() as uow:
            return await uow.users.list_all(limit=limit, offset=offset)

    async def create(self, actor: User, *, email: str, password: str, role: Role) -> User:
        ensure_role(actor, Role.ADMIN)
        try:
            validate_password_strength(password)
        except WeakPasswordError as exc:
            raise PasswordPolicyViolation(str(exc)) from exc
        async with self._uow_factory() as uow:
            user = await uow.users.create(
                NewUser(
                    email=email.strip().lower(),
                    role=role,
                    hashed_password=hash_password(password),
                    is_active=True,
                    must_change_password=True,
                )
            )
            await uow.audit.record(
                NewAuditLog(action=AuditAction.USER_CREATED, actor_id=actor.id, notes=user.email)
            )
        return user

    async def update(
        self,
        actor: User,
        user_id: int,
        *,
        role: Role | None = None,
        is_active: bool | None = None,
    ) -> User:
        ensure_role(actor, Role.ADMIN)
        async with self._uow_factory() as uow:
            target = await uow.users.get(user_id)
            if target is None:
                raise EntityNotFound("user not found")
            demoting = role is not None and role is not Role.ADMIN and target.role is Role.ADMIN
            deactivating = is_active is False and target.is_active
            if (demoting or deactivating) and target.role is Role.ADMIN:
                await self._guard_last_admin(uow)
            changes: dict[str, object] = {}
            if role is not None:
                changes["role"] = role
            if is_active is not None:
                changes["is_active"] = is_active
            user = await uow.users.update(user_id, changes)
            await uow.audit.record(
                NewAuditLog(action=AuditAction.USER_UPDATED, actor_id=actor.id, notes=user.email)
            )
        return user

    async def delete(self, actor: User, user_id: int) -> None:
        ensure_role(actor, Role.ADMIN)
        async with self._uow_factory() as uow:
            target = await uow.users.get(user_id)
            if target is None:
                raise EntityNotFound("user not found")
            if target.role is Role.ADMIN:
                await self._guard_last_admin(uow)
            await uow.users.delete(user_id)
            await uow.audit.record(
                NewAuditLog(action=AuditAction.USER_DELETED, actor_id=actor.id, notes=target.email)
            )

    @staticmethod
    async def _guard_last_admin(uow: UnitOfWork) -> None:
        active_admins = await uow.users.count_active_admins()
        if active_admins <= 1:
            raise ProtectedAdminError("cannot remove or demote the last active admin")

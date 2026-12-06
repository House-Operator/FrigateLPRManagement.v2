"""UserService — admin-only mutations and the protected-admin invariant.

The "can't remove/demote the last active admin" rule is a domain invariant,
enforced via ``count_active_admins`` rather than a magic ``user_id == 1`` check.
"""

from __future__ import annotations

import pytest
from tests.fakes import FakeUnitOfWorkFactory

from app.core.security import hash_password
from app.domain.models.user import NewUser, User
from app.domain.services.user_service import UserService
from app.domain.values.enums import Role
from app.domain.values.results import PermissionDenied, ProtectedAdminError

STRONG_PASSWORD = "sup3r-secret-passphrase"


async def _seed_user(
    uow_factory: FakeUnitOfWorkFactory,
    *,
    email: str,
    role: Role,
    is_active: bool = True,
) -> User:
    async with uow_factory() as uow:
        return await uow.users.create(
            NewUser(
                email=email,
                role=role,
                hashed_password=hash_password(STRONG_PASSWORD),
                is_active=is_active,
            )
        )


async def test_create_requires_admin(uow_factory: FakeUnitOfWorkFactory) -> None:
    viewer = await _seed_user(uow_factory, email="viewer@example.com", role=Role.VIEWER)
    service = UserService(uow_factory=uow_factory)

    with pytest.raises(PermissionDenied):
        await service.create(
            viewer, email="new@example.com", password=STRONG_PASSWORD, role=Role.OPERATOR
        )

    assert await uow_factory().users.count() == 1


async def test_create_as_admin_makes_a_user(uow_factory: FakeUnitOfWorkFactory) -> None:
    admin = await _seed_user(uow_factory, email="admin@example.com", role=Role.ADMIN)
    service = UserService(uow_factory=uow_factory)

    created = await service.create(
        admin, email="Operator@Example.com", password=STRONG_PASSWORD, role=Role.OPERATOR
    )

    assert created.id != admin.id
    assert created.email == "operator@example.com"  # normalized to lowercase
    assert created.role is Role.OPERATOR
    assert created.is_active is True
    assert await uow_factory().users.get(created.id) is not None


async def test_demote_last_admin_raises(uow_factory: FakeUnitOfWorkFactory) -> None:
    admin = await _seed_user(uow_factory, email="admin@example.com", role=Role.ADMIN)
    service = UserService(uow_factory=uow_factory)

    with pytest.raises(ProtectedAdminError):
        await service.update(admin, admin.id, role=Role.VIEWER)

    assert (await uow_factory().users.get(admin.id)).role is Role.ADMIN


async def test_deactivate_last_admin_raises(uow_factory: FakeUnitOfWorkFactory) -> None:
    admin = await _seed_user(uow_factory, email="admin@example.com", role=Role.ADMIN)
    service = UserService(uow_factory=uow_factory)

    with pytest.raises(ProtectedAdminError):
        await service.update(admin, admin.id, is_active=False)

    assert (await uow_factory().users.get(admin.id)).is_active is True


async def test_delete_last_admin_raises(uow_factory: FakeUnitOfWorkFactory) -> None:
    admin = await _seed_user(uow_factory, email="admin@example.com", role=Role.ADMIN)
    service = UserService(uow_factory=uow_factory)

    with pytest.raises(ProtectedAdminError):
        await service.delete(admin, admin.id)

    assert await uow_factory().users.get(admin.id) is not None


async def test_demote_one_of_two_admins_succeeds(uow_factory: FakeUnitOfWorkFactory) -> None:
    admin = await _seed_user(uow_factory, email="admin@example.com", role=Role.ADMIN)
    other = await _seed_user(uow_factory, email="other@example.com", role=Role.ADMIN)
    service = UserService(uow_factory=uow_factory)

    updated = await service.update(admin, other.id, role=Role.VIEWER)

    assert updated.role is Role.VIEWER
    assert await uow_factory().users.count_active_admins() == 1

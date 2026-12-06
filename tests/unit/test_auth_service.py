"""Unit tests for AuthService: bootstrap, authenticate, change_password."""

from __future__ import annotations

import pytest
from tests.fakes import FakeUnitOfWorkFactory

from app.core.security import hash_password, verify_password
from app.domain.models.user import NewUser
from app.domain.services.auth import AuthService
from app.domain.values.enums import Role
from app.domain.values.results import AuthenticationError, PasswordPolicyViolation


async def _seed_user(
    uow_factory: FakeUnitOfWorkFactory,
    *,
    email: str,
    password: str,
    role: Role = Role.OPERATOR,
    is_active: bool = True,
    must_change_password: bool = False,
) -> int:
    async with uow_factory() as uow:
        user = await uow.users.create(
            NewUser(
                email=email,
                role=role,
                hashed_password=hash_password(password),
                is_active=is_active,
                must_change_password=must_change_password,
            )
        )
    return user.id


async def test_bootstrap_admin_empty_db_generates_password(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    service = AuthService(uow_factory=uow_factory)

    result = await service.bootstrap_admin("Admin@Example.COM", None)

    assert result is not None
    assert result.generated_password is not None
    assert result.user.role is Role.ADMIN
    assert result.user.must_change_password is True
    assert result.user.email == "admin@example.com"
    # The stored hash must verify against the generated password.
    assert verify_password(result.user.hashed_password, result.generated_password)


async def test_bootstrap_admin_with_given_password_returns_none_generated(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    service = AuthService(uow_factory=uow_factory)

    result = await service.bootstrap_admin("admin@example.com", "a-strong-password")

    assert result is not None
    assert result.generated_password is None
    assert verify_password(result.user.hashed_password, "a-strong-password")


async def test_bootstrap_admin_is_idempotent(uow_factory: FakeUnitOfWorkFactory) -> None:
    await _seed_user(uow_factory, email="someone@example.com", password="correct-horse-battery")
    service = AuthService(uow_factory=uow_factory)

    result = await service.bootstrap_admin("admin@example.com", None)

    assert result is None


async def test_authenticate_success_returns_user(uow_factory: FakeUnitOfWorkFactory) -> None:
    user_id = await _seed_user(
        uow_factory, email="user@example.com", password="correct-horse-battery"
    )
    service = AuthService(uow_factory=uow_factory)

    user = await service.authenticate("User@Example.com", "correct-horse-battery")

    assert user.id == user_id
    assert user.email == "user@example.com"


async def test_authenticate_wrong_password_raises(uow_factory: FakeUnitOfWorkFactory) -> None:
    await _seed_user(uow_factory, email="user@example.com", password="correct-horse-battery")
    service = AuthService(uow_factory=uow_factory)

    with pytest.raises(AuthenticationError):
        await service.authenticate("user@example.com", "wrong-password-value")


async def test_authenticate_inactive_user_raises(uow_factory: FakeUnitOfWorkFactory) -> None:
    await _seed_user(
        uow_factory,
        email="user@example.com",
        password="correct-horse-battery",
        is_active=False,
    )
    service = AuthService(uow_factory=uow_factory)

    with pytest.raises(AuthenticationError):
        await service.authenticate("user@example.com", "correct-horse-battery")


async def test_change_password_updates_hash_and_clears_flag(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    user_id = await _seed_user(
        uow_factory,
        email="user@example.com",
        password="original-password",
        must_change_password=True,
    )
    service = AuthService(uow_factory=uow_factory)

    await service.change_password(user_id, "brand-new-password")

    async with uow_factory() as uow:
        updated = await uow.users.get(user_id)
    assert updated is not None
    assert updated.must_change_password is False
    assert verify_password(updated.hashed_password, "brand-new-password")
    assert not verify_password(updated.hashed_password, "original-password")


async def test_change_password_rejects_weak_password(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    user_id = await _seed_user(uow_factory, email="user@example.com", password="original-password")
    service = AuthService(uow_factory=uow_factory)

    with pytest.raises(PasswordPolicyViolation):
        await service.change_password(user_id, "short")

    # The original hash must be untouched after a rejected change.
    async with uow_factory() as uow:
        unchanged = await uow.users.get(user_id)
    assert unchanged is not None
    assert verify_password(unchanged.hashed_password, "original-password")

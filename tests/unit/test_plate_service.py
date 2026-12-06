"""PlateService — plate CRUD with ownership scoping, audit, and cache maintenance.

Covers: create() normalizes/lowercases/strips + audits + requires OPERATOR;
update() applies only set fields and persists FALSY values (the v1 revert-bug fix);
non-admin ownership scoping (PermissionDenied for other owners);
delete() audits + invalidates cache; list/count honor owner scoping.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from tests.fakes import FakeCache, FakeUnitOfWorkFactory

from app.core.security import hash_password
from app.domain.models.plate import PlateUpdate
from app.domain.models.user import User
from app.domain.services.plate_service import PlateService
from app.domain.values.enums import AuditAction, Role
from app.domain.values.plate import CachedPlate
from app.domain.values.results import PermissionDenied


def _make_user(user_id: int, role: Role, email: str) -> User:
    return User(
        id=user_id,
        email=email,
        role=role,
        is_active=True,
        hashed_password=hash_password("correct horse battery staple"),
        must_change_password=False,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def admin() -> User:
    return _make_user(1, Role.ADMIN, "admin@example.com")


@pytest.fixture
def operator() -> User:
    return _make_user(10, Role.OPERATOR, "operator@example.com")


@pytest.fixture
def viewer() -> User:
    return _make_user(99, Role.VIEWER, "viewer@example.com")


@pytest.fixture
def cache() -> FakeCache:
    return FakeCache()


@pytest.fixture
def service(uow_factory: FakeUnitOfWorkFactory, cache: FakeCache) -> PlateService:
    return PlateService(uow_factory=uow_factory, cache=cache)


async def test_create_normalizes_lowercases_strips_and_audits(
    service: PlateService,
    admin: User,
    uow_factory: FakeUnitOfWorkFactory,
    cache: FakeCache,
) -> None:
    plate = await service.create(
        admin,
        plate_number="ab 12-cd",
        owner_name="  Bob  ",
        allowed_labels=("Car", "FOO"),
        user_owner_id=42,
    )

    assert plate.plate_number == "ab 12-cd"  # raw trimmed, not uppercased
    assert plate.normalized_plate_number == "AB12CD"
    assert plate.owner_name == "Bob"  # stripped
    assert plate.allowed_labels == ("car", "foo")  # lowercased
    assert plate.user_owner_id == 42  # admin may set the owner explicitly

    # Audit recorded.
    audit = uow_factory.db.audit
    assert len(audit) == 1
    assert audit[0].action is AuditAction.PLATE_CREATED
    assert audit[0].actor_id == admin.id
    assert audit[0].plate_number == "ab 12-cd"

    # Cache label index was rebuilt from the new plate.
    assert await cache.get_by_label("bob") is not None
    assert await cache.get_by_label("car") is not None


async def test_create_requires_operator_viewer_denied(
    service: PlateService, viewer: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    with pytest.raises(PermissionDenied):
        await service.create(viewer, plate_number="XYZ 1", owner_name="Eve")

    # Nothing was written.
    assert uow_factory.db.plates == {}
    assert uow_factory.db.audit == []


async def test_operator_create_forces_self_ownership(service: PlateService, operator: User) -> None:
    # A non-admin cannot assign ownership to someone else; it is forced to self.
    plate = await service.create(operator, plate_number="OWN 1", owner_name="Me", user_owner_id=777)
    assert plate.user_owner_id == operator.id


async def test_update_applies_only_set_fields_and_persists_falsy(
    service: PlateService, admin: User
) -> None:
    created = await service.create(
        admin,
        plate_number="AAA 111",
        owner_name="Alice",
        apartment="12B",
        allowed_labels=("delivery",),
    )

    # Only owner_name + allowed_labels are explicitly set — to FALSY values.
    update = PlateUpdate(owner_name="", allowed_labels=())
    assert update.changed_fields() == {"owner_name": "", "allowed_labels": ()}

    updated = await service.update(admin, created.id, update)

    # The falsy values actually persist (no revert to the old value).
    assert updated.owner_name == ""
    assert updated.allowed_labels == ()
    # Unset fields are left untouched.
    assert updated.apartment == "12B"
    assert updated.plate_number == "AAA 111"
    assert updated.normalized_plate_number == "AAA111"


async def test_update_renormalizes_and_lowercases_changed_fields(
    service: PlateService, admin: User
) -> None:
    created = await service.create(admin, plate_number="AAA 111", owner_name="Alice")

    updated = await service.update(
        admin,
        created.id,
        PlateUpdate(plate_number="bb-22 cc", allowed_labels=("Guest", "VIP")),
    )
    assert updated.normalized_plate_number == "BB22CC"
    assert updated.allowed_labels == ("guest", "vip")


async def test_update_audits(
    service: PlateService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    created = await service.create(admin, plate_number="AAA 111", owner_name="Alice")
    await service.update(admin, created.id, PlateUpdate(owner_name="Bob"))

    actions = [a.action for a in uow_factory.db.audit]
    assert actions == [AuditAction.PLATE_CREATED, AuditAction.PLATE_UPDATED]


async def test_non_admin_cannot_access_other_owners_plate(
    service: PlateService, admin: User, operator: User
) -> None:
    # Admin creates a plate owned by a different user (id 500).
    other = await service.create(
        admin, plate_number="OTH 1", owner_name="Someone", user_owner_id=500
    )

    with pytest.raises(PermissionDenied):
        await service.update(operator, other.id, PlateUpdate(owner_name="Hijack"))

    with pytest.raises(PermissionDenied):
        await service.delete(operator, other.id)

    with pytest.raises(PermissionDenied):
        await service.get(operator, other.id)


async def test_non_admin_can_access_own_plate(service: PlateService, operator: User) -> None:
    mine = await service.create(operator, plate_number="MINE 1", owner_name="Me")
    fetched = await service.get(operator, mine.id)
    assert fetched.id == mine.id


async def test_delete_audits_and_invalidates_cache(
    service: PlateService,
    admin: User,
    uow_factory: FakeUnitOfWorkFactory,
    cache: FakeCache,
) -> None:
    created = await service.create(admin, plate_number="DEL 1", owner_name="Dana")

    # Seed the write-through positive cache entry for this plate.
    await cache.store(
        CachedPlate(
            plate_id=created.id,
            normalized_plate_number=created.normalized_plate_number,
            owner_name=created.owner_name,
            allowed_labels=created.allowed_labels,
            enabled=created.enabled,
            user_owner_id=created.user_owner_id,
        ),
        ttl_s=60,
    )
    assert await cache.get(created.normalized_plate_number) is not None

    await service.delete(admin, created.id)

    # Plate gone, delete audited, and the cache entry invalidated.
    assert uow_factory.db.plates == {}
    actions = [a.action for a in uow_factory.db.audit]
    assert actions == [AuditAction.PLATE_CREATED, AuditAction.PLATE_DELETED]
    assert await cache.get(created.normalized_plate_number) is None


async def test_list_and_count_honor_owner_scoping(
    service: PlateService, admin: User, operator: User
) -> None:
    # operator owns one; admin creates another owned by a different user (id 500).
    await service.create(operator, plate_number="OP 1", owner_name="Op")
    await service.create(admin, plate_number="ADMN 1", owner_name="Adm", user_owner_id=500)

    # Admin sees everything.
    assert await service.count(admin) == 2
    assert len(await service.list(admin)) == 2

    # Operator is scoped to only their own plate.
    assert await service.count(operator) == 1
    op_plates = await service.list(operator)
    assert len(op_plates) == 1
    assert op_plates[0].user_owner_id == operator.id

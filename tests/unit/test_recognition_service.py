"""RecognitionService — owner-scoped reads and the IDOR-safe snapshot fix (v2).

The snapshot endpoint must be guarded exactly like the detail endpoint: a
non-owner, non-admin user is denied on BOTH ``get()`` and ``snapshot_bytes()``
(v1 leaked snapshots because only the detail path checked ownership).
"""

from __future__ import annotations

import pytest
from tests.fakes import FakeStorage, FakeUnitOfWorkFactory

from app.core.security import hash_password
from app.domain.models.plate import NewPlate
from app.domain.models.recognition import NewRecognition
from app.domain.models.user import NewUser
from app.domain.services.recognition_service import RecognitionService
from app.domain.values.enums import Role
from app.domain.values.results import EntityNotFound, PermissionDenied

SNAPSHOT_BYTES = b"\xff\xd8\xff-jpeg-body"
MIME = "image/jpeg"


async def _seed_user(uow_factory: FakeUnitOfWorkFactory, email: str, role: Role):
    async with uow_factory() as uow:
        return await uow.users.create(
            NewUser(email=email, role=role, hashed_password=hash_password("pw"))
        )


async def _seed_plate(uow_factory: FakeUnitOfWorkFactory, *, owner_id: int):
    async with uow_factory() as uow:
        return await uow.plates.create(
            NewPlate(
                plate_number="ABC-123",
                normalized_plate_number="ABC123",
                owner_name="Alice",
                user_owner_id=owner_id,
            )
        )


async def _seed_recognition(
    uow_factory: FakeUnitOfWorkFactory, storage: FakeStorage, *, plate_id: int | None
):
    """Create a recognition and attach a stored snapshot (bytes saved first)."""
    async with uow_factory() as uow:
        rec = await uow.recognitions.create(
            NewRecognition(
                plate_number="ABC-123",
                camera="driveway",
                event_id="evt-1",
                plate_id=plate_id,
            )
        )
        stored = await storage.save(rec.id, SNAPSHOT_BYTES, MIME)
        await uow.recognitions.attach_snapshot(rec.id, stored)
    return rec


@pytest.fixture
def storage() -> FakeStorage:
    return FakeStorage()


@pytest.fixture
def service(uow_factory: FakeUnitOfWorkFactory, storage: FakeStorage) -> RecognitionService:
    return RecognitionService(uow_factory=uow_factory, storage=storage)


async def test_owner_can_get_and_read_snapshot(uow_factory, storage, service):
    owner = await _seed_user(uow_factory, "a@example.com", Role.OPERATOR)
    plate = await _seed_plate(uow_factory, owner_id=owner.id)
    rec = await _seed_recognition(uow_factory, storage, plate_id=plate.id)

    got = await service.get(owner, rec.id)
    assert got.id == rec.id

    data, mime = await service.snapshot_bytes(owner, rec.id)
    assert data == SNAPSHOT_BYTES
    assert mime == MIME


async def test_other_user_denied_on_both_get_and_snapshot(uow_factory, storage, service):
    """IDOR fix: a non-owner is denied on detail AND on the snapshot endpoint."""
    owner = await _seed_user(uow_factory, "a@example.com", Role.OPERATOR)
    other = await _seed_user(uow_factory, "b@example.com", Role.OPERATOR)
    plate = await _seed_plate(uow_factory, owner_id=owner.id)
    rec = await _seed_recognition(uow_factory, storage, plate_id=plate.id)

    with pytest.raises(PermissionDenied):
        await service.get(other, rec.id)

    with pytest.raises(PermissionDenied):
        await service.snapshot_bytes(other, rec.id)


async def test_admin_can_access_any_recognition(uow_factory, storage, service):
    owner = await _seed_user(uow_factory, "a@example.com", Role.OPERATOR)
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    plate = await _seed_plate(uow_factory, owner_id=owner.id)
    rec = await _seed_recognition(uow_factory, storage, plate_id=plate.id)

    got = await service.get(admin, rec.id)
    assert got.id == rec.id

    data, _ = await service.snapshot_bytes(admin, rec.id)
    assert data == SNAPSHOT_BYTES


async def test_unknown_vehicle_recognition_admin_only(uow_factory, storage, service):
    """plate_id=None (unknown vehicle): non-admin denied, admin allowed."""
    user = await _seed_user(uow_factory, "a@example.com", Role.OPERATOR)
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    rec = await _seed_recognition(uow_factory, storage, plate_id=None)

    with pytest.raises(PermissionDenied):
        await service.get(user, rec.id)
    with pytest.raises(PermissionDenied):
        await service.snapshot_bytes(user, rec.id)

    got = await service.get(admin, rec.id)
    assert got.id == rec.id
    data, _ = await service.snapshot_bytes(admin, rec.id)
    assert data == SNAPSHOT_BYTES


async def test_delete_requires_admin(uow_factory, storage, service):
    owner = await _seed_user(uow_factory, "a@example.com", Role.OPERATOR)
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    plate = await _seed_plate(uow_factory, owner_id=owner.id)
    rec = await _seed_recognition(uow_factory, storage, plate_id=plate.id)

    with pytest.raises(PermissionDenied):
        await service.delete(owner, rec.id)

    # Admin deletes successfully; the recognition is then gone.
    await service.delete(admin, rec.id)
    with pytest.raises(EntityNotFound):
        await service.get(admin, rec.id)


async def test_snapshot_file_gone_is_a_not_found_not_a_crash(uow_factory, storage, service):
    """The DB row exists but the file vanished (e.g. non-persistent volume): 404, not 500."""
    admin = await _seed_user(uow_factory, "root@example.com", Role.ADMIN)
    rec = await _seed_recognition(uow_factory, storage, plate_id=None)
    storage.saved.clear()  # the volume lost the file

    with pytest.raises(EntityNotFound, match="no longer available"):
        await service.snapshot_bytes(admin, rec.id)


async def test_admin_delete_removes_row_snapshot_row_and_file(uow_factory, storage, service):
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    rec = await _seed_recognition(uow_factory, storage, plate_id=None)
    assert len(storage.saved) == 1

    await service.delete(admin, rec.id)

    assert rec.id not in uow_factory.db.recognitions
    assert uow_factory.db.snapshots == {}
    assert storage.saved == {}  # the file is unlinked too, not just the row


async def test_delete_unknown_recognition_is_not_found(uow_factory, storage, service):
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    with pytest.raises(EntityNotFound):
        await service.delete(admin, 999)


async def test_delete_succeeds_even_if_the_file_is_already_gone(uow_factory, storage, service):
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    rec = await _seed_recognition(uow_factory, storage, plate_id=None)
    storage.saved.clear()  # volume lost the file earlier

    await service.delete(admin, rec.id)  # must not raise

    assert rec.id not in uow_factory.db.recognitions


async def test_delete_all_clears_rows_and_files_and_is_admin_only(uow_factory, storage, service):
    operator = await _seed_user(uow_factory, "op@example.com", Role.OPERATOR)
    admin = await _seed_user(uow_factory, "admin@example.com", Role.ADMIN)
    for _ in range(3):
        await _seed_recognition(uow_factory, storage, plate_id=None)

    with pytest.raises(PermissionDenied):
        await service.delete_all(operator)
    assert len(uow_factory.db.recognitions) == 3

    assert await service.delete_all(admin) == 3
    assert uow_factory.db.recognitions == {}
    assert uow_factory.db.snapshots == {}
    assert storage.saved == {}
    assert uow_factory.db.audit[-1].action.value == "recognitions_cleared"

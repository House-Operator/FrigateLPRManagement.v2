"""JSON import/export: strict validation of untrusted input, dedup, permissions."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from tests.fakes import FakeCache, FakeClock, FakeUnitOfWorkFactory

from app.core.security import hash_password
from app.domain.models.user import User
from app.domain.services.plate_service import PlateService
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.values.enums import AuditAction, Role
from app.domain.values.plate_transfer import MAX_IMPORT_BYTES, parse_plate_document
from app.domain.values.results import InvalidImport, PermissionDenied


def _user(uid: int, role: Role) -> User:
    return User(
        id=uid,
        email=f"u{uid}@example.com",
        role=role,
        is_active=True,
        hashed_password=hash_password("correct horse battery staple"),
        must_change_password=False,
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def admin() -> User:
    return _user(1, Role.ADMIN)


@pytest.fixture
def uow_factory() -> FakeUnitOfWorkFactory:
    return FakeUnitOfWorkFactory()


@pytest.fixture
def svc(uow_factory: FakeUnitOfWorkFactory) -> PlateTransferService:
    plates = PlateService(uow_factory=uow_factory, cache=FakeCache())
    return PlateTransferService(uow_factory=uow_factory, plates=plates, clock=FakeClock())


def _doc(*plates: dict[str, object]) -> bytes:
    return json.dumps({"version": 1, "plates": list(plates)}).encode()


# -- validation --------------------------------------------------------------
def test_valid_document_is_normalized() -> None:
    doc = parse_plate_document(
        _doc({"plate_number": " cb 8789-pe ", "allowed_labels": ["BMWX1", "bmwx1", " Cars "]})
    )
    rec = doc.plates[0]
    assert rec.plate_number == "cb 8789-pe"
    assert rec.normalized == "CB8789PE"
    assert rec.allowed_labels == ("bmwx1", "cars")  # lowercased, de-duplicated
    assert rec.enabled is True and rec.owner_name == ""


@pytest.mark.parametrize(
    "bad",
    [
        {"plate_number": ""},
        {"plate_number": "---"},  # nothing left after normalization
        {"plate_number": "A" * 33},
        {"plate_number": "AB\x00CD"},
        {"plate_number": "AB1", "enabled": "yes"},  # no truthy coercion
        {"plate_number": "AB1", "owner_name": "x" * 256},
        {"plate_number": "AB1", "allowed_labels": ["ok", ""]},
        {"plate_number": "AB1", "allowed_labels": ["x" * 101]},
        {"plate_number": "AB1", "allowed_labels": ["bad\nlabel"]},
        {"plate_number": "AB1", "allowed_labels": [f"l{i}" for i in range(51)]},
        {"plate_number": "AB1", "is_admin": True},  # unknown field rejected
        {"plate_number": 12345},
    ],
)
def test_invalid_records_are_rejected(bad: dict[str, object]) -> None:
    with pytest.raises(InvalidImport):
        parse_plate_document(_doc(bad))


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"not json",
        b"[]",
        b'{"version": 2, "plates": []}',
        b'{"plates": "x"}',
        b'{"plates": [], "extra": 1}',
        b"\xff\xfe\x00",
        b"[" * 100_000,  # nesting bomb must not blow the stack
    ],
)
def test_malformed_documents_are_rejected(raw: bytes) -> None:
    with pytest.raises(InvalidImport):
        parse_plate_document(raw)


def test_oversized_document_is_rejected() -> None:
    with pytest.raises(InvalidImport, match="too large"):
        parse_plate_document(b" " * (MAX_IMPORT_BYTES + 1))


def test_error_message_does_not_echo_input() -> None:
    secret = "SUPER-SECRET-VALUE-" + "x" * 40
    with pytest.raises(InvalidImport) as err:
        parse_plate_document(_doc({"plate_number": secret}))
    assert secret not in str(err.value)


# -- service -------------------------------------------------------------------
async def test_import_requires_admin(svc: PlateTransferService) -> None:
    for role in (Role.VIEWER, Role.OPERATOR):
        with pytest.raises(PermissionDenied):
            await svc.import_json(_user(5, role), _doc({"plate_number": "AB1"}))
        with pytest.raises(PermissionDenied):
            await svc.export_document(_user(5, role))


async def test_import_creates_and_dedups_within_file(
    svc: PlateTransferService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    report = await svc.import_json(
        admin,
        _doc(
            {"plate_number": "CB 8789 PE", "allowed_labels": ["a"]},
            {"plate_number": "cb8789pe", "allowed_labels": ["b"]},
            {"plate_number": "EA0470AA"},
        ),
    )
    assert (report.created, report.duplicates_merged) == (2, 1)
    plates = list(uow_factory.db.plates.values())
    assert len(plates) == 2
    merged = next(p for p in plates if p.normalized_plate_number == "CB8789PE")
    assert merged.allowed_labels == ("a", "b")
    assert any(a.action is AuditAction.PLATES_IMPORTED for a in uow_factory.db.audit)


async def test_reimport_is_idempotent_and_merge_keeps_existing_fields(
    svc: PlateTransferService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    await svc.import_json(admin, _doc({"plate_number": "AB123", "owner_name": "Ann"}))
    again = await svc.import_json(admin, _doc({"plate_number": "AB123", "owner_name": "Eve"}))
    assert (again.created, again.updated, again.unchanged) == (0, 0, 1)
    (plate,) = uow_factory.db.plates.values()
    assert plate.owner_name == "Ann"  # merge never rewrites other fields

    merged = await svc.import_json(admin, _doc({"plate_number": "AB123", "allowed_labels": ["x"]}))
    assert merged.updated == 1
    (plate,) = uow_factory.db.plates.values()
    assert plate.allowed_labels == ("x",)


async def test_overwrite_replaces_fields(
    svc: PlateTransferService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    await svc.import_json(admin, _doc({"plate_number": "AB123", "owner_name": "Ann"}))
    rep = await svc.import_json(
        admin,
        _doc({"plate_number": "AB123", "owner_name": "Eve", "enabled": False}),
        overwrite=True,
    )
    assert rep.updated == 1
    (plate,) = uow_factory.db.plates.values()
    assert (plate.owner_name, plate.enabled) == ("Eve", False)


async def test_invalid_file_writes_nothing(
    svc: PlateTransferService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    with pytest.raises(InvalidImport):
        await svc.import_json(admin, _doc({"plate_number": "GOOD1"}, {"plate_number": ""}))
    assert not uow_factory.db.plates


async def test_export_roundtrips_through_import(
    svc: PlateTransferService, admin: User, uow_factory: FakeUnitOfWorkFactory
) -> None:
    await svc.import_json(
        admin,
        _doc(
            {
                "plate_number": "CB8789PE",
                "owner_name": "O",
                "apartment": "13",
                "building": "B",
                "allowed_labels": ["bmwx1"],
            },
            {"plate_number": "EA8919AE", "enabled": False},
        ),
    )
    exported = (await svc.export_document(admin)).model_dump_json().encode()
    uow_factory.db.plates.clear()
    report = await svc.import_json(admin, exported)
    assert report.created == 2
    by_norm = {p.normalized_plate_number: p for p in uow_factory.db.plates.values()}
    assert by_norm["CB8789PE"].apartment == "13"
    assert by_norm["EA8919AE"].enabled is False

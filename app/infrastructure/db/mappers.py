"""ORM -> domain mappers (one place; v1 duplicated hand-built mappers)."""

from __future__ import annotations

from app.domain.models.audit import AuditLog
from app.domain.models.passkey import Passkey
from app.domain.models.plate import Plate
from app.domain.models.recognition import PlateRecognition, Snapshot
from app.domain.models.user import User
from app.domain.values.enums import AuditAction, GarageActionStatus, Role
from app.infrastructure.db.orm import (
    AuditLogORM,
    PasskeyORM,
    PlateORM,
    PlateRecognitionORM,
    SnapshotORM,
    UserORM,
)


def user_to_domain(row: UserORM) -> User:
    return User(
        id=row.id,
        email=row.email,
        role=Role(row.role),
        is_active=row.is_active,
        hashed_password=row.hashed_password,
        must_change_password=row.must_change_password,
        created_at=row.created_at,
    )


def plate_to_domain(row: PlateORM) -> Plate:
    return Plate(
        id=row.id,
        plate_number=row.plate_number,
        normalized_plate_number=row.normalized_plate_number,
        owner_name=row.owner_name,
        apartment=row.apartment,
        building=row.building,
        enabled=row.enabled,
        allowed_labels=tuple(row.allowed_labels or ()),
        user_owner_id=row.user_owner_id,
        created_by=row.created_by,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def recognition_to_domain(row: PlateRecognitionORM) -> PlateRecognition:
    return PlateRecognition(
        id=row.id,
        plate_id=row.plate_id,
        plate_number=row.plate_number,
        vehicle_name=row.vehicle_name,
        camera=row.camera,
        event_id=row.event_id,
        recognized_at=row.recognized_at,
        garage_action=AuditAction(row.garage_action) if row.garage_action else None,
        garage_action_status=(
            GarageActionStatus(row.garage_action_status) if row.garage_action_status else None
        ),
        snapshot_id=row.snapshot_id,
        created_at=row.created_at,
    )


def snapshot_to_domain(row: SnapshotORM) -> Snapshot:
    return Snapshot(
        id=row.id,
        recognition_id=row.recognition_id,
        storage_path=row.storage_path,
        mime_type=row.mime_type,
        size_bytes=row.size_bytes,
        created_at=row.created_at,
    )


def audit_to_domain(row: AuditLogORM) -> AuditLog:
    return AuditLog(
        id=row.id,
        actor_id=row.actor_id,
        action=AuditAction(row.action),
        plate_number=row.plate_number,
        recognition_id=row.recognition_id,
        notes=row.notes,
        created_at=row.created_at,
    )


def passkey_to_domain(row: PasskeyORM) -> Passkey:
    return Passkey(
        id=row.id,
        user_id=row.user_id,
        credential_id=row.credential_id,
        public_key=row.public_key,
        sign_count=row.sign_count,
        device_name=row.device_name,
        created_at=row.created_at,
    )

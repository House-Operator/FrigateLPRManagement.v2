"""SQLAlchemy ORM models.

``ondelete`` rules live IN the models (v1 had them only in a migration, so
``create_all`` didn't reproduce them). The circular ``plate_recognitions <->
snapshots`` FK uses ``use_alter`` so the schema is reproducible.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    ARRAY,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    func,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from app.domain.values.enums import Role


class Base(DeclarativeBase):
    pass


class UserORM(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(
        String(16), default=Role.VIEWER.value, server_default=Role.VIEWER.value
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    must_change_password: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlateORM(Base):
    __tablename__ = "plates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plate_number: Mapped[str] = mapped_column(String(32))
    normalized_plate_number: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    owner_name: Mapped[str] = mapped_column(String(255), default="")
    apartment: Mapped[str | None] = mapped_column(String(64), nullable=True)
    building: Mapped[str | None] = mapped_column(String(64), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    allowed_labels: Mapped[list[str]] = mapped_column(
        ARRAY(String(100)), default=list, server_default="{}"
    )
    user_owner_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_by: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class PlateRecognitionORM(Base):
    __tablename__ = "plate_recognitions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    plate_id: Mapped[int | None] = mapped_column(
        ForeignKey("plates.id", ondelete="SET NULL"), nullable=True, index=True
    )
    plate_number: Mapped[str] = mapped_column(String(32))
    vehicle_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    camera: Mapped[str] = mapped_column(String(128), index=True)  # v2: indexed (v1 gap)
    event_id: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    recognized_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )
    garage_action: Mapped[str | None] = mapped_column(String(32), nullable=True)
    garage_action_status: Mapped[str | None] = mapped_column(String(32), nullable=True)
    snapshot_id: Mapped[int | None] = mapped_column(
        ForeignKey("snapshots.id", ondelete="SET NULL", use_alter=True, name="fk_rec_snapshot"),
        nullable=True,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    snapshot: Mapped[SnapshotORM | None] = relationship(
        foreign_keys=[snapshot_id], post_update=True
    )


class SnapshotORM(Base):
    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    recognition_id: Mapped[int] = mapped_column(
        ForeignKey("plate_recognitions.id", ondelete="CASCADE"), index=True
    )
    storage_path: Mapped[str] = mapped_column(String(512))
    mime_type: Mapped[str] = mapped_column(String(64), default="image/jpeg")
    size_bytes: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class AuditLogORM(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[int | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    action: Mapped[str] = mapped_column(String(48), index=True)  # v2: indexed (v1 gap)
    plate_number: Mapped[str | None] = mapped_column(String(32), nullable=True)
    recognition_id: Mapped[int | None] = mapped_column(
        ForeignKey("plate_recognitions.id", ondelete="SET NULL"), nullable=True
    )
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True
    )


class OutboxORM(Base):
    """Record-intent-then-act queue. ``event_id`` unique => idempotent opens."""

    __tablename__ = "outbox"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    recognition_id: Mapped[int] = mapped_column(Integer)
    normalized_plate: Mapped[str] = mapped_column(String(32))
    cooldown_key: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(16), default="auto")
    status: Mapped[str] = mapped_column(
        String(16), default="pending", server_default="pending", index=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PasskeyORM(Base):
    __tablename__ = "passkeys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    credential_id: Mapped[str] = mapped_column(Text, unique=True, index=True)
    public_key: Mapped[str] = mapped_column(Text, nullable=False)
    sign_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    device_name: Mapped[str] = mapped_column(String(128), default="", server_default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class MqttConfigORM(Base):
    __tablename__ = "mqtt_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    host: Mapped[str] = mapped_column(String(255), default="")
    port: Mapped[int] = mapped_column(Integer, default=1883)
    username: Mapped[str | None] = mapped_column(String(255), nullable=True)
    password_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    client_id: Mapped[str] = mapped_column(String(128), default="frigate-lpr")
    tls_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    tls_ca_cert: Mapped[str | None] = mapped_column(Text, nullable=True)
    tls_insecure: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class FrigateConfigORM(Base):
    __tablename__ = "frigate_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    recognition_topic: Mapped[str] = mapped_column(
        String(255), default="frigate/tracked_object_update"
    )
    frigate_base_url: Mapped[str | None] = mapped_column(String(512), nullable=True)
    cameras: Mapped[str] = mapped_column(Text, default="[]", server_default="[]")
    global_min_score: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    auto_sync_enabled: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    auto_sync_direction: Mapped[str] = mapped_column(
        String(16), default="both", server_default="both"
    )
    auto_sync_interval_minutes: Mapped[int] = mapped_column(
        Integer, default=15, server_default="15"
    )
    push_on_plate_change: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    restart_after_change: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="false"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class EsphomeConfigORM(Base):
    __tablename__ = "esphome_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    host: Mapped[str] = mapped_column(String(255), default="")
    port: Mapped[int] = mapped_column(Integer, default=6053)
    api_key_encrypted: Mapped[str | None] = mapped_column(Text, nullable=True)
    device_name: Mapped[str] = mapped_column(String(128), default="")
    cover_entity_key: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )

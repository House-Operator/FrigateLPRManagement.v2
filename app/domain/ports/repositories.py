"""Repository ports + outbox. Every method returns typed domain entities,
never ORM rows or ``dict[str, Any]``."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any, Protocol

from app.domain.models.audit import AuditLog, NewAuditLog
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.models.passkey import NewPasskey, Passkey
from app.domain.models.plate import NewPlate, Plate
from app.domain.models.recognition import NewRecognition, PlateRecognition, Snapshot
from app.domain.models.user import NewUser, User
from app.domain.values.enums import AuditAction, GarageActionStatus
from app.domain.values.outbox import OpenGarageCommand, OutboxEntry
from app.domain.values.storage import PurgeResult, StoredSnapshot


class PlateRepoPort(Protocol):
    async def get(self, plate_id: int) -> Plate | None:
        raise NotImplementedError

    async def get_by_normalized(self, normalized: str) -> Plate | None:
        raise NotImplementedError

    async def list_all(
        self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0
    ) -> list[Plate]:
        raise NotImplementedError

    async def count(self, *, owner_id: int | None = None) -> int:
        raise NotImplementedError

    async def create(self, data: NewPlate) -> Plate:
        """Raise ``PlateAlreadyExists`` on a unique-constraint violation."""

    async def update(self, plate_id: int, changes: dict[str, Any]) -> Plate:
        raise NotImplementedError

    async def delete(self, plate_id: int) -> None:
        raise NotImplementedError

    async def all_enabled(self) -> list[Plate]:
        """Every enabled plate — used to rebuild the cache label index."""

    async def all(self) -> list[Plate]:
        """Every plate (enabled or not), ordered by id — used by export/sync."""


class RecognitionRepoPort(Protocol):
    async def create(self, data: NewRecognition) -> PlateRecognition:
        raise NotImplementedError

    async def get(self, recognition_id: int) -> PlateRecognition | None:
        raise NotImplementedError

    async def list_all(
        self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0
    ) -> list[PlateRecognition]:
        raise NotImplementedError

    async def count(self, *, owner_id: int | None = None) -> int:
        raise NotImplementedError

    async def set_garage_outcome(
        self, recognition_id: int, action: AuditAction | None, status: GarageActionStatus
    ) -> None:
        raise NotImplementedError

    async def attach_snapshot(self, recognition_id: int, stored: StoredSnapshot) -> Snapshot:
        raise NotImplementedError

    async def get_snapshot(self, recognition_id: int) -> Snapshot | None:
        raise NotImplementedError

    async def delete(self, recognition_id: int) -> str | None:
        """Delete a recognition; return its snapshot storage path (to unlink)."""

    async def purge_older_than(self, cutoff: datetime) -> PurgeResult:
        raise NotImplementedError

    async def delete_all(self) -> PurgeResult:
        """Delete EVERY recognition (and its snapshot rows); paths are returned to unlink."""
        raise NotImplementedError

    async def list_snapshots(self) -> list[Snapshot]:
        """Every snapshot row (to reconcile against the files on disk)."""
        raise NotImplementedError

    async def oldest_snapshots(self, limit: int) -> list[Snapshot]:
        """The ``limit`` oldest snapshot rows, oldest first (capacity eviction)."""
        raise NotImplementedError

    async def drop_snapshots(self, snapshot_ids: Sequence[int]) -> None:
        """Delete snapshot rows and detach them from their recognitions (which are kept)."""
        raise NotImplementedError


class AuditPort(Protocol):
    async def record(self, data: NewAuditLog) -> AuditLog:
        raise NotImplementedError

    async def list_all(
        self, *, actions: Sequence[AuditAction] | None = None, limit: int = 50
    ) -> list[AuditLog]:
        raise NotImplementedError


class UserRepoPort(Protocol):
    async def get(self, user_id: int) -> User | None:
        raise NotImplementedError

    async def get_by_email(self, email: str) -> User | None:
        raise NotImplementedError

    async def list_all(self, *, limit: int = 50, offset: int = 0) -> list[User]:
        raise NotImplementedError

    async def count(self) -> int:
        raise NotImplementedError

    async def count_active_admins(self) -> int:
        raise NotImplementedError

    async def create(self, data: NewUser) -> User:
        raise NotImplementedError

    async def update(self, user_id: int, changes: dict[str, Any]) -> User:
        raise NotImplementedError

    async def delete(self, user_id: int) -> None:
        raise NotImplementedError


class ConfigRepoPort(Protocol):
    """Loads/saves integration config, (de)crypting secrets via the SecretBox."""

    async def get_mqtt(self) -> MqttConfig:
        raise NotImplementedError

    async def set_mqtt(self, config: MqttConfig) -> None:
        raise NotImplementedError

    async def get_frigate(self) -> FrigateConfig:
        raise NotImplementedError

    async def set_frigate(self, config: FrigateConfig) -> None:
        raise NotImplementedError

    async def get_esphome(self) -> EsphomeConfig:
        raise NotImplementedError

    async def set_esphome(self, config: EsphomeConfig) -> None:
        raise NotImplementedError


class OutboxPort(Protocol):
    """Idempotent (per event id) garage-open command queue."""

    async def enqueue(self, command: OpenGarageCommand) -> OutboxEntry:
        """Insert, or return the existing entry if ``event_id`` already queued."""

    async def claim_pending(self, limit: int = 20) -> list[OutboxEntry]:
        raise NotImplementedError

    async def mark_done(self, entry_id: int) -> None:
        raise NotImplementedError

    async def mark_failed(self, entry_id: int, *, dead_letter: bool = False) -> None:
        raise NotImplementedError


class PasskeyRepoPort(Protocol):
    async def get_by_credential_id(self, credential_id: str) -> Passkey | None:
        raise NotImplementedError

    async def list_for_user(self, user_id: int) -> list[Passkey]:
        raise NotImplementedError

    async def create(self, data: NewPasskey) -> Passkey:
        raise NotImplementedError

    async def update_sign_count(self, credential_id: str, sign_count: int) -> None:
        raise NotImplementedError

    async def delete(self, passkey_id: int) -> None:
        raise NotImplementedError

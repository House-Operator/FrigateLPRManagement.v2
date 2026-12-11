"""In-memory test doubles for the domain ports.

These let us unit-test services and policies with NO I/O and NO monkeypatching
of module globals (the v1 testing anti-pattern the v2 spec calls out).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

from app.domain.models.audit import AuditLog, NewAuditLog
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.models.plate import NewPlate, Plate
from app.domain.models.recognition import NewRecognition, PlateRecognition, Snapshot
from app.domain.models.user import NewUser, User
from app.domain.values.door import CoverStatus, DoorSnapshot
from app.domain.values.enums import AuditAction, DoorState, GarageActionStatus, Role
from app.domain.values.outbox import OpenGarageCommand, OutboxEntry, OutboxStatus
from app.domain.values.plate import NOT_MONITORED, CachedPlate, CacheLookup
from app.domain.values.results import (
    CooldownOutcome,
    EntityNotFound,
    PlateAlreadyExists,
)
from app.domain.values.storage import PurgeResult, StorageUsage, StoredFile, StoredSnapshot


class FakeClock:
    def __init__(self, start: datetime | None = None) -> None:
        self._now = start or datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)


class FakeCooldown:
    """Scriptable cooldown. ``outcome`` controls what ``acquire`` returns."""

    def __init__(self, outcome: CooldownOutcome = CooldownOutcome.ACQUIRED) -> None:
        self.outcome = outcome
        self.calls: list[str] = []
        self._seen: set[str] = set()

    async def acquire(self, key: str, ttl_s: int) -> CooldownOutcome:
        self.calls.append(key)
        if self.outcome is CooldownOutcome.ACQUIRED:
            # Behave like a real NX lock: first call acquires, repeats are blocked.
            if key in self._seen:
                return CooldownOutcome.BLOCKED
            self._seen.add(key)
            return CooldownOutcome.ACQUIRED
        return self.outcome

    async def release(self, key: str) -> None:
        self._seen.discard(key)
        self.released = getattr(self, "released", [])
        self.released.append(key)


class FakeRateLimiter:
    def __init__(self, *, allowed: bool = True, interval_ok: bool = True) -> None:
        self._allowed = allowed
        self._interval_ok = interval_ok

    async def allow(self, key: str, limit: int, window_s: float) -> bool:
        return self._allowed

    async def min_interval(self, key: str, interval_s: float) -> bool:
        return self._interval_ok


class FakeCover:
    """Scriptable cover. ``snapshots`` is a queue of states returned in order;
    the last is repeated. ``open_calls`` counts physical opens."""

    def __init__(
        self, snapshots: list[DoorSnapshot] | None = None, *, configured: bool = True
    ) -> None:
        self._snapshots = snapshots or [DoorSnapshot(DoorState.OPEN, 100, True)]
        self._idx = 0
        self._configured = configured
        self.open_calls = 0
        self.close_calls = 0

    @property
    def is_configured(self) -> bool:
        return self._configured

    async def open(self) -> None:
        self.open_calls += 1

    async def close(self) -> None:
        self.close_calls += 1

    async def stop(self) -> None:
        return None

    async def get_snapshot(self) -> DoorSnapshot:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        self._idx += 1
        return snap

    async def status(self) -> CoverStatus:
        snap = self._snapshots[min(self._idx, len(self._snapshots) - 1)]
        return CoverStatus(self._configured, snap.connected, snap.state, snap.position, "fake")

    async def reload(self, config: EsphomeConfig) -> None:
        return None

    async def aclose(self) -> None:
        return None


class FakeCache:
    def __init__(self) -> None:
        self._store: dict[str, CachedPlate | str] = {}
        self._labels: dict[str, CachedPlate] = {}

    async def get(self, normalized: str) -> CacheLookup:
        val = self._store.get(normalized)
        if val is None:
            return None
        if val == "__neg__":
            return NOT_MONITORED
        assert isinstance(val, CachedPlate)
        return val

    async def store(self, plate: CachedPlate, ttl_s: int) -> None:
        self._store[plate.normalized_plate_number] = plate

    async def store_negative(self, normalized: str, ttl_s: int) -> None:
        self._store[normalized] = "__neg__"

    async def get_by_label(self, label: str) -> CachedPlate | None:
        return self._labels.get(label)

    async def invalidate(self, normalized: str) -> None:
        self._store.pop(normalized, None)

    async def reindex(self, plates: Any) -> None:
        self._labels.clear()
        for p in plates:
            for label in {p.owner_name.lower(), *p.allowed_labels}:
                if label:
                    self._labels[label] = p


class FakeSnapshotProvider:
    def __init__(self, data: bytes | None = b"jpeg") -> None:
        self._data = data

    async def fetch(self, camera: str, event_id: str) -> bytes | None:
        return self._data


class FakeStorage:
    """In-memory snapshot store. ``capacity_bytes`` makes ``usage()`` real: it is the sum of the
    stored bytes over the capacity, so deleting files lowers it exactly like a filesystem."""

    def __init__(self, capacity_bytes: int = 1000) -> None:
        self.saved: dict[str, bytes] = {}
        self.mtimes: dict[str, datetime] = {}
        self.capacity_bytes = capacity_bytes
        self.root_available = True

    async def save(self, recognition_id: int, data: bytes, mime_type: str) -> StoredSnapshot:
        path = f"fake/recognition-{recognition_id}.jpg"
        self.saved[path] = data
        self.mtimes[path] = datetime.now(UTC)
        return StoredSnapshot(storage_path=path, size_bytes=len(data), mime_type=mime_type)

    async def load(self, storage_path: str) -> bytes:
        try:
            return self.saved[storage_path]
        except KeyError:
            raise FileNotFoundError(storage_path) from None

    async def delete(self, storage_path: str) -> None:
        self.saved.pop(storage_path, None)
        self.mtimes.pop(storage_path, None)

    async def available(self) -> bool:
        return self.root_available

    async def usage(self) -> StorageUsage | None:
        if not self.root_available:
            return None
        used = sum(len(b) for b in self.saved.values())
        return StorageUsage(
            total_bytes=self.capacity_bytes,
            used_bytes=used,
            percent=used / self.capacity_bytes * 100,
        )

    async def list_files(self) -> list[StoredFile]:
        return [
            StoredFile(path=p, size_bytes=len(b), modified_at=self.mtimes[p])
            for p, b in self.saved.items()
        ]


# ---------------------------------------------------------------------------
# In-memory database + repositories + Unit-of-Work
# ---------------------------------------------------------------------------
class FakeDB:
    def __init__(self) -> None:
        self.users: dict[int, User] = {}
        self.plates: dict[int, Plate] = {}
        self.recognitions: dict[int, PlateRecognition] = {}
        self.snapshots: dict[int, Snapshot] = {}
        self.audit: list[AuditLog] = []
        self.outbox: dict[int, OutboxEntry] = {}
        self.mqtt = MqttConfig()
        self.frigate = FrigateConfig()
        self.esphome = EsphomeConfig()
        self._seq = 0

    def next_id(self) -> int:
        self._seq += 1
        return self._seq


def _now() -> datetime:
    return datetime(2026, 1, 1, tzinfo=UTC)


class _FakePlateRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def get(self, plate_id: int) -> Plate | None:
        return self._db.plates.get(plate_id)

    async def get_by_normalized(self, normalized: str) -> Plate | None:
        return next(
            (p for p in self._db.plates.values() if p.normalized_plate_number == normalized), None
        )

    async def list_all(self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0):
        rows = sorted(self._db.plates.values(), key=lambda p: p.id)
        if owner_id is not None:
            rows = [p for p in rows if p.user_owner_id == owner_id]
        return rows[offset : offset + limit]

    async def count(self, *, owner_id: int | None = None) -> int:
        rows = list(self._db.plates.values())
        if owner_id is not None:
            rows = [p for p in rows if p.user_owner_id == owner_id]
        return len(rows)

    async def create(self, data: NewPlate) -> Plate:
        if any(
            p.normalized_plate_number == data.normalized_plate_number
            for p in self._db.plates.values()
        ):
            raise PlateAlreadyExists(data.normalized_plate_number)
        pid = self._db.next_id()
        plate = Plate(
            id=pid,
            plate_number=data.plate_number,
            normalized_plate_number=data.normalized_plate_number,
            owner_name=data.owner_name,
            apartment=data.apartment,
            building=data.building,
            enabled=data.enabled,
            allowed_labels=data.allowed_labels,
            user_owner_id=data.user_owner_id,
            created_by=data.created_by,
            created_at=_now(),
            updated_at=_now(),
        )
        self._db.plates[pid] = plate
        return plate

    async def update(self, plate_id: int, changes: dict[str, Any]) -> Plate:
        plate = self._db.plates.get(plate_id)
        if plate is None:
            raise EntityNotFound("plate not found")
        updated = replace(plate, **changes, updated_at=_now())
        self._db.plates[plate_id] = updated
        return updated

    async def delete(self, plate_id: int) -> None:
        self._db.plates.pop(plate_id, None)

    async def all_enabled(self) -> list[Plate]:
        return [p for p in self._db.plates.values() if p.enabled]

    async def all(self) -> list[Plate]:
        return sorted(self._db.plates.values(), key=lambda p: p.id)


class _FakeRecognitionRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def create(self, data: NewRecognition) -> PlateRecognition:
        rid = self._db.next_id()
        rec = PlateRecognition(
            id=rid,
            plate_id=data.plate_id,
            plate_number=data.plate_number,
            vehicle_name=data.vehicle_name,
            camera=data.camera,
            event_id=data.event_id,
            recognized_at=_now(),
            garage_action=data.garage_action,
            garage_action_status=data.garage_action_status,
            snapshot_id=None,
            created_at=_now(),
        )
        self._db.recognitions[rid] = rec
        return rec

    async def get(self, recognition_id: int) -> PlateRecognition | None:
        return self._db.recognitions.get(recognition_id)

    async def list_all(self, *, owner_id: int | None = None, limit: int = 50, offset: int = 0):
        rows = sorted(self._db.recognitions.values(), key=lambda r: r.id, reverse=True)
        if owner_id is not None:
            owned = {p.id for p in self._db.plates.values() if p.user_owner_id == owner_id}
            rows = [r for r in rows if r.plate_id in owned]
        return rows[offset : offset + limit]

    async def count(self, *, owner_id: int | None = None) -> int:
        return len(await self.list_all(owner_id=owner_id, limit=10**9))

    async def set_garage_outcome(
        self, recognition_id: int, action: AuditAction | None, status: GarageActionStatus
    ) -> None:
        rec = self._db.recognitions[recognition_id]
        self._db.recognitions[recognition_id] = replace(
            rec, garage_action=action, garage_action_status=status
        )

    async def attach_snapshot(self, recognition_id: int, stored: StoredSnapshot) -> Snapshot:
        sid = self._db.next_id()
        snap = Snapshot(
            id=sid,
            recognition_id=recognition_id,
            storage_path=stored.storage_path,
            mime_type=stored.mime_type,
            size_bytes=stored.size_bytes,
            created_at=_now(),
        )
        self._db.snapshots[sid] = snap
        rec = self._db.recognitions[recognition_id]
        self._db.recognitions[recognition_id] = replace(rec, snapshot_id=sid)
        return snap

    async def get_snapshot(self, recognition_id: int) -> Snapshot | None:
        return next(
            (s for s in self._db.snapshots.values() if s.recognition_id == recognition_id), None
        )

    async def delete(self, recognition_id: int) -> str | None:
        self._db.recognitions.pop(recognition_id, None)
        snap = next(
            (s for s in self._db.snapshots.values() if s.recognition_id == recognition_id), None
        )
        if snap:
            self._db.snapshots.pop(snap.id, None)  # ON DELETE CASCADE
        return snap.storage_path if snap else None

    async def delete_all(self) -> PurgeResult:
        paths = tuple(s.storage_path for s in self._db.snapshots.values())
        count = len(self._db.recognitions)
        self._db.recognitions.clear()
        self._db.snapshots.clear()
        return PurgeResult(recognitions_deleted=count, snapshot_paths=paths)

    async def list_snapshots(self) -> list[Snapshot]:
        return sorted(self._db.snapshots.values(), key=lambda s: s.id)

    async def oldest_snapshots(self, limit: int) -> list[Snapshot]:
        return (await self.list_snapshots())[:limit]

    async def drop_snapshots(self, snapshot_ids: Sequence[int]) -> None:
        ids = set(snapshot_ids)
        for rid, rec in list(self._db.recognitions.items()):
            if rec.snapshot_id in ids:
                self._db.recognitions[rid] = replace(rec, snapshot_id=None)
        for sid in ids:
            self._db.snapshots.pop(sid, None)

    async def purge_older_than(self, cutoff: datetime) -> PurgeResult:
        old = [r for r in self._db.recognitions.values() if r.recognized_at < cutoff]
        paths = []
        for rec in old:
            snap = next(
                (s for s in self._db.snapshots.values() if s.recognition_id == rec.id), None
            )
            if snap:
                paths.append(snap.storage_path)
            self._db.recognitions.pop(rec.id, None)
        return PurgeResult(recognitions_deleted=len(old), snapshot_paths=tuple(paths))


class _FakeAuditRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def record(self, data: NewAuditLog) -> AuditLog:
        aid = self._db.next_id()
        log = AuditLog(
            id=aid,
            actor_id=data.actor_id,
            action=data.action,
            plate_number=data.plate_number,
            recognition_id=data.recognition_id,
            notes=data.notes,
            created_at=_now(),
        )
        self._db.audit.append(log)
        return log

    async def list_all(self, *, actions: Any = None, limit: int = 50):
        rows = list(reversed(self._db.audit))
        if actions:
            allowed = set(actions)
            rows = [a for a in rows if a.action in allowed]
        return rows[:limit]


class _FakeUserRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def get(self, user_id: int) -> User | None:
        return self._db.users.get(user_id)

    async def get_by_email(self, email: str) -> User | None:
        return next((u for u in self._db.users.values() if u.email == email), None)

    async def list_all(self, *, limit: int = 50, offset: int = 0):
        return sorted(self._db.users.values(), key=lambda u: u.id)[offset : offset + limit]

    async def count(self) -> int:
        return len(self._db.users)

    async def count_active_admins(self) -> int:
        return sum(1 for u in self._db.users.values() if u.role is Role.ADMIN and u.is_active)

    async def create(self, data: NewUser) -> User:
        uid = self._db.next_id()
        user = User(
            id=uid,
            email=data.email,
            role=data.role,
            is_active=data.is_active,
            hashed_password=data.hashed_password,
            must_change_password=data.must_change_password,
            created_at=_now(),
        )
        self._db.users[uid] = user
        return user

    async def update(self, user_id: int, changes: dict[str, Any]) -> User:
        user = self._db.users.get(user_id)
        if user is None:
            raise EntityNotFound("user not found")
        updated = replace(user, **changes)
        self._db.users[user_id] = updated
        return updated

    async def delete(self, user_id: int) -> None:
        self._db.users.pop(user_id, None)


class _FakeConfigRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def get_mqtt(self) -> MqttConfig:
        return self._db.mqtt

    async def set_mqtt(self, config: MqttConfig) -> None:
        self._db.mqtt = config

    async def get_frigate(self) -> FrigateConfig:
        return self._db.frigate

    async def set_frigate(self, config: FrigateConfig) -> None:
        self._db.frigate = config

    async def get_esphome(self) -> EsphomeConfig:
        return self._db.esphome

    async def set_esphome(self, config: EsphomeConfig) -> None:
        self._db.esphome = config


class _FakeOutboxRepo:
    def __init__(self, db: FakeDB) -> None:
        self._db = db

    async def enqueue(self, command: OpenGarageCommand) -> OutboxEntry:
        existing = next(
            (e for e in self._db.outbox.values() if e.command.event_id == command.event_id), None
        )
        if existing:
            return existing
        oid = self._db.next_id()
        entry = OutboxEntry(
            id=oid, command=command, status=OutboxStatus.PENDING, attempts=0, created_at=_now()
        )
        self._db.outbox[oid] = entry
        return entry

    async def claim_pending(self, limit: int = 20) -> list[OutboxEntry]:
        claimed: list[OutboxEntry] = []
        for oid, e in list(self._db.outbox.items()):
            if e.status is OutboxStatus.PENDING and len(claimed) < limit:
                updated = replace(e, status=OutboxStatus.CLAIMED)
                self._db.outbox[oid] = updated
                claimed.append(updated)
        return claimed

    async def mark_done(self, entry_id: int) -> None:
        entry = self._db.outbox[entry_id]
        self._db.outbox[entry_id] = replace(entry, status=OutboxStatus.DONE)

    async def mark_failed(self, entry_id: int, *, dead_letter: bool = False) -> None:
        entry = self._db.outbox[entry_id]
        status = OutboxStatus.FAILED if dead_letter else OutboxStatus.PENDING
        self._db.outbox[entry_id] = replace(entry, status=status, attempts=entry.attempts + 1)


class FakeUnitOfWork:
    def __init__(self, db: FakeDB) -> None:
        self._db = db
        self.plates = _FakePlateRepo(db)
        self.recognitions = _FakeRecognitionRepo(db)
        self.audit = _FakeAuditRepo(db)
        self.users = _FakeUserRepo(db)
        self.config = _FakeConfigRepo(db)
        self.outbox = _FakeOutboxRepo(db)
        self.committed = 0

    async def __aenter__(self) -> FakeUnitOfWork:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def commit(self) -> None:
        self.committed += 1

    async def rollback(self) -> None:
        return None


class FakeUnitOfWorkFactory:
    def __init__(self, db: FakeDB | None = None) -> None:
        self.db = db or FakeDB()

    def __call__(self) -> FakeUnitOfWork:
        return FakeUnitOfWork(self.db)


async def gather_opens(*coros: Any) -> list[Any]:
    """Helper: run coroutines concurrently (for the single-open invariant test)."""
    return list(await asyncio.gather(*coros))

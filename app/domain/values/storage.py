"""Snapshot storage value object."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    """Result of persisting a snapshot blob to the storage backend."""

    storage_path: str
    size_bytes: int
    mime_type: str


@dataclass(frozen=True, slots=True)
class StorageUsage:
    """Fill level of the filesystem that holds the snapshots (``df``-style percent)."""

    total_bytes: int
    used_bytes: int
    percent: float


@dataclass(frozen=True, slots=True)
class StoredFile:
    """One file found in the snapshot storage (for reconciling against the database)."""

    path: str
    size_bytes: int
    modified_at: datetime


@dataclass(frozen=True, slots=True)
class ReconcileResult:
    """Outcome of one DB <-> filesystem reconciliation."""

    skipped: bool = False  # storage root not available: nothing was touched
    missing_files_dropped: int = 0  # DB snapshot rows whose file no longer exists
    orphan_files_deleted: int = 0  # files that no DB snapshot row points at
    bytes_freed: int = 0


@dataclass(frozen=True, slots=True)
class CapacityResult:
    """Outcome of one capacity check."""

    usage_percent: float | None  # None: storage not available
    snapshots_evicted: int = 0
    bytes_freed: int = 0


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """Outcome of a retention purge."""

    recognitions_deleted: int
    snapshot_paths: tuple[str, ...]

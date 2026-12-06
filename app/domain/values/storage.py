"""Snapshot storage value object."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class StoredSnapshot:
    """Result of persisting a snapshot blob to the storage backend."""

    storage_path: str
    size_bytes: int
    mime_type: str


@dataclass(frozen=True, slots=True)
class PurgeResult:
    """Outcome of a retention purge."""

    recognitions_deleted: int
    snapshot_paths: tuple[str, ...]

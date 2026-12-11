"""Snapshot ports — provider (fetch from Frigate) + storage (persist blob)."""

from __future__ import annotations

from typing import Protocol

from app.domain.values.storage import StorageUsage, StoredFile, StoredSnapshot


class SnapshotProviderPort(Protocol):
    """Fetches a camera snapshot for a recognition. The domain asks ONE port and
    never knows whether it came from Frigate HTTP or the MQTT cache fallback."""

    async def fetch(self, camera: str, event_id: str) -> bytes | None:
        raise NotImplementedError


class SnapshotStoragePort(Protocol):
    """Persists/loads snapshot blobs. Swap filesystem <-> S3 with no domain change."""

    async def save(self, recognition_id: int, data: bytes, mime_type: str) -> StoredSnapshot:
        raise NotImplementedError

    async def load(self, storage_path: str) -> bytes:
        raise NotImplementedError

    async def delete(self, storage_path: str) -> None:
        raise NotImplementedError

    async def available(self) -> bool:
        """False when the storage root is missing (unmounted / wrong path): never clean then."""
        raise NotImplementedError

    async def usage(self) -> StorageUsage | None:
        """Fill level of the backing filesystem, or None if the storage is unavailable."""
        raise NotImplementedError

    async def list_files(self) -> list[StoredFile]:
        """Every stored file with size and mtime (to reconcile against the database)."""
        raise NotImplementedError

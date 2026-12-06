"""Filesystem snapshot storage with path containment (v1 traversal gap closed).

Layout: ``<base>/YYYY/MM/DD/recognition-<id>.jpg`` (id-derived path — never
derived from untrusted input). All reads/writes are asserted to stay under base.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from pathlib import Path

from app.domain.values.storage import StoredSnapshot

_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}


class FilesystemSnapshotStorage:
    def __init__(self, base_dir: Path | str) -> None:
        self._base = Path(base_dir).resolve()

    async def save(self, recognition_id: int, data: bytes, mime_type: str) -> StoredSnapshot:
        now = datetime.now(UTC)
        ext = _EXT.get(mime_type, "jpg")
        rel = Path(f"{now:%Y/%m/%d}") / f"recognition-{int(recognition_id)}.{ext}"
        target = self._resolve(rel)
        await asyncio.to_thread(self._write, target, data)
        return StoredSnapshot(storage_path=str(rel), size_bytes=len(data), mime_type=mime_type)

    async def load(self, storage_path: str) -> bytes:
        target = self._resolve(Path(storage_path))
        return await asyncio.to_thread(target.read_bytes)

    async def delete(self, storage_path: str) -> None:
        target = self._resolve(Path(storage_path))
        await asyncio.to_thread(target.unlink, True)  # missing_ok=True

    # -- helpers ------------------------------------------------------------
    def _resolve(self, rel: Path) -> Path:
        candidate = (self._base / rel).resolve()
        if not candidate.is_relative_to(self._base):
            raise ValueError(f"path escapes snapshot base: {rel}")
        return candidate

    @staticmethod
    def _write(target: Path, data: bytes) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)

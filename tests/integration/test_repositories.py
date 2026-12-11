"""Integration tests for the SQLAlchemy repositories against a REAL Postgres.

These skip unless ``DATABASE_URL`` is set. They build a fresh, Fake-free real
stack (engine + session factory + FernetSecretBox), create the schema with
``Base.metadata.create_all``, and drop it in teardown. Each test uses unique
normalized plate numbers so it stays isolated even if a prior drop was skipped.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta

import pytest
from tests.conftest import require_database_url

from app.core.encryption import FernetSecretBox
from app.core.settings import get_settings
from app.domain.models.plate import NewPlate
from app.domain.models.recognition import NewRecognition, PlateRecognition, Snapshot
from app.domain.values.enums import OpenSource
from app.domain.values.outbox import OpenGarageCommand
from app.domain.values.results import PlateAlreadyExists
from app.domain.values.storage import StoredSnapshot
from app.infrastructure.db.engine import build_engine, build_session_factory
from app.infrastructure.db.orm import Base
from app.infrastructure.db.uow import SqlAlchemyUnitOfWork

pytestmark = pytest.mark.integration


@contextlib.asynccontextmanager
async def real_stack(url: str) -> AsyncIterator[Callable[[], SqlAlchemyUnitOfWork]]:
    """Yield a Unit-of-Work factory wired to the real Postgres at ``url``.

    Schema is created on entry and dropped (plus the engine disposed) on exit.
    """
    settings = get_settings()
    assert settings.database_url == url
    engine = build_engine(settings)
    session_factory = build_session_factory(engine)
    secret_box = FernetSecretBox(settings.encryption_key_list())

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    try:
        yield lambda: SqlAlchemyUnitOfWork(session_factory, secret_box)
    finally:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


def _new_plate(normalized: str) -> NewPlate:
    return NewPlate(
        plate_number=normalized,
        normalized_plate_number=normalized,
        owner_name="Owner",
    )


async def test_plate_create_and_duplicate_normalized_raises() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        async with uow_factory() as uow:
            created = await uow.plates.create(_new_plate("INTPLATE001"))
        assert created.id > 0
        assert created.normalized_plate_number == "INTPLATE001"

        fetched_via_new_session = None
        async with uow_factory() as uow:
            fetched_via_new_session = await uow.plates.get_by_normalized("INTPLATE001")
        assert fetched_via_new_session is not None
        assert fetched_via_new_session.id == created.id

        with pytest.raises(PlateAlreadyExists):
            async with uow_factory() as uow:
                await uow.plates.create(_new_plate("INTPLATE001"))


async def test_recognition_create_attach_snapshot_and_delete() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        async with uow_factory() as uow:
            rec = await uow.recognitions.create(
                NewRecognition(
                    plate_number="INTPLATE002",
                    camera="front_door",
                    event_id="int-event-002",
                )
            )
        assert rec.id > 0
        assert rec.snapshot_id is None

        async with uow_factory() as uow:
            snap = await uow.recognitions.attach_snapshot(
                rec.id,
                StoredSnapshot(
                    storage_path=f"snapshots/{rec.id}.jpg",
                    size_bytes=4,
                    mime_type="image/jpeg",
                ),
            )
        assert snap.recognition_id == rec.id

        async with uow_factory() as uow:
            linked = await uow.recognitions.get(rec.id)
            assert linked is not None
            assert linked.snapshot_id == snap.id

        # Circular FK (recognition.snapshot_id <-> snapshot.recognition_id):
        # delete must succeed and return the stored path.
        async with uow_factory() as uow:
            deleted_path = await uow.recognitions.delete(rec.id)
        assert deleted_path == f"snapshots/{rec.id}.jpg"

        async with uow_factory() as uow:
            gone = await uow.recognitions.get(rec.id)
        assert gone is None


async def _recognition_with_snapshot(
    uow_factory: Callable[[], SqlAlchemyUnitOfWork], n: int
) -> tuple[PlateRecognition, Snapshot]:
    async with uow_factory() as uow:
        rec = await uow.recognitions.create(
            NewRecognition(
                plate_number=f"INTSNAP{n:03d}", camera="garage", event_id=f"int-snap-{n}"
            )
        )
        snap = await uow.recognitions.attach_snapshot(
            rec.id,
            StoredSnapshot(
                storage_path=f"2026/12/11/recognition-{rec.id}.jpg",
                size_bytes=7,
                mime_type="image/jpeg",
            ),
        )
    return rec, snap


async def test_snapshot_maintenance_queries_and_drop() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        made = [await _recognition_with_snapshot(uow_factory, i) for i in range(3)]

        async with uow_factory() as uow:
            listed = await uow.recognitions.list_snapshots()
            oldest = await uow.recognitions.oldest_snapshots(2)
        assert [s.id for s in listed] == [snap.id for _, snap in made]
        assert [s.id for s in oldest] == [made[0][1].id, made[1][1].id]  # oldest first

        # Dropping detaches the image from the recognition but keeps the recognition itself.
        async with uow_factory() as uow:
            await uow.recognitions.drop_snapshots([s.id for s in oldest])
            await uow.recognitions.drop_snapshots([])  # no-op, must not error
        async with uow_factory() as uow:
            left = await uow.recognitions.list_snapshots()
            first = await uow.recognitions.get(made[0][0].id)
            last = await uow.recognitions.get(made[2][0].id)
        assert [s.id for s in left] == [made[2][1].id]
        assert first is not None and first.snapshot_id is None
        assert last is not None and last.snapshot_id == made[2][1].id


async def test_delete_all_removes_every_recognition_and_snapshot_row() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        made = [await _recognition_with_snapshot(uow_factory, 10 + i) for i in range(2)]
        async with uow_factory() as uow:
            await uow.recognitions.create(
                NewRecognition(plate_number="INTSNAP099", camera="garage", event_id="int-snap-99")
            )  # one without a snapshot

        async with uow_factory() as uow:
            result = await uow.recognitions.delete_all()
        assert result.recognitions_deleted == 3
        assert set(result.snapshot_paths) == {snap.storage_path for _, snap in made}

        async with uow_factory() as uow:
            assert await uow.recognitions.count() == 0
            assert await uow.recognitions.list_snapshots() == []


async def test_outbox_enqueue_is_idempotent_per_event_id() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        command = OpenGarageCommand(
            event_id="int-event-outbox-003",
            recognition_id=999,
            normalized_plate="INTPLATE003",
            cooldown_key="cool-003",
            source=OpenSource.AUTO,
        )

        async with uow_factory() as uow:
            first = await uow.outbox.enqueue(command)
        async with uow_factory() as uow:
            second = await uow.outbox.enqueue(command)

        assert first.id == second.id
        assert first.command.event_id == "int-event-outbox-003"

        async with uow_factory() as uow:
            pending = await uow.outbox.claim_pending(limit=100)
        matching = [e for e in pending if e.command.event_id == "int-event-outbox-003"]
        assert len(matching) == 1


async def test_purge_older_than_respects_cutoff() -> None:
    url = require_database_url()
    async with real_stack(url) as uow_factory:
        async with uow_factory() as uow:
            rec = await uow.recognitions.create(
                NewRecognition(
                    plate_number="INTPLATE004",
                    camera="front_door",
                    event_id="int-event-004",
                )
            )
            await uow.recognitions.attach_snapshot(
                rec.id,
                StoredSnapshot(
                    storage_path=f"snapshots/{rec.id}.jpg",
                    size_bytes=4,
                    mime_type="image/jpeg",
                ),
            )

        # A cutoff in the past is before this recognition: nothing purged.
        async with uow_factory() as uow:
            kept = await uow.recognitions.purge_older_than(datetime.now(UTC) - timedelta(days=1))
        assert kept.recognitions_deleted == 0
        assert kept.snapshot_paths == ()

        async with uow_factory() as uow:
            assert await uow.recognitions.get(rec.id) is not None

        # A cutoff in the future is after it: purged, with its snapshot path returned.
        async with uow_factory() as uow:
            purged = await uow.recognitions.purge_older_than(datetime.now(UTC) + timedelta(days=1))
        assert purged.recognitions_deleted == 1
        assert f"snapshots/{rec.id}.jpg" in purged.snapshot_paths

        async with uow_factory() as uow:
            assert await uow.recognitions.get(rec.id) is None

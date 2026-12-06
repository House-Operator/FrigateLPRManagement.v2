"""RecognitionRecorder + IngestRecognition — the record-intent/outbox pipeline.

Covers: monitored recognition enqueues exactly one outbox OpenGarageCommand keyed
by event_id; unmonitored recognition is SKIPPED with no outbox entry; snapshot
capture stores bytes and attaches them (best-effort — a None provider stores
nothing and never raises); and the ingest use-case drops filtered-out events while
recording accepted ones.
"""

from __future__ import annotations

from tests.fakes import (
    FakeCache,
    FakeSnapshotProvider,
    FakeStorage,
    FakeUnitOfWorkFactory,
)

from app.domain.services.ingest import IngestRecognition
from app.domain.services.plate_resolver import PlateResolver
from app.domain.services.recognition_recorder import RecognitionRecorder
from app.domain.values.enums import GarageActionStatus
from app.domain.values.frigate import FrigateEvent
from app.domain.values.match import MatchResult, MatchVia
from app.domain.values.plate import CachedPlate
from app.domain.values.tuning import CameraFilter, EventFilterPolicy


def _event(camera: str = "driveway", plate: str = "AB-123-CD") -> FrigateEvent:
    return FrigateEvent(
        plate=plate,
        camera=camera,
        score=0.9,
        vehicle_name=None,
        event_id="evt-1",
    )


def _cached_plate() -> CachedPlate:
    return CachedPlate(
        plate_id=7,
        normalized_plate_number="AB123CD",
        owner_name="Alice",
        allowed_labels=(),
        enabled=True,
        user_owner_id=1,
    )


def _recorder(
    uow_factory: FakeUnitOfWorkFactory, provider: FakeSnapshotProvider, storage: FakeStorage
) -> RecognitionRecorder:
    return RecognitionRecorder(
        uow_factory=uow_factory,
        snapshot_provider=provider,
        storage=storage,
    )


# --------------------------------------------------------------------------- #
# RecognitionRecorder.record_intent
# --------------------------------------------------------------------------- #
async def test_record_intent_monitored_enqueues_outbox(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    recorder = _recorder(uow_factory, FakeSnapshotProvider(), FakeStorage())
    match = MatchResult("AB123CD", _cached_plate(), MatchVia.TEXT)

    rec_id = await recorder.record_intent(_event(), match)

    rec = uow_factory.db.recognitions[rec_id]
    assert rec.plate_id == 7
    # One outbox command, keyed by the originating event_id.
    assert len(uow_factory.db.outbox) == 1
    entry = next(iter(uow_factory.db.outbox.values()))
    assert entry.command.event_id == "evt-1"
    assert entry.command.recognition_id == rec_id
    assert entry.command.cooldown_key == "plate:7"
    # Monitored recognitions are not pre-marked SKIPPED.
    assert rec.garage_action_status is None


async def test_record_intent_unmonitored_is_skipped_no_outbox(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    recorder = _recorder(uow_factory, FakeSnapshotProvider(), FakeStorage())
    match = MatchResult("AB123CD", None, MatchVia.NONE)

    rec_id = await recorder.record_intent(_event(), match)

    rec = uow_factory.db.recognitions[rec_id]
    assert rec.plate_id is None
    assert rec.garage_action_status is GarageActionStatus.SKIPPED
    assert len(uow_factory.db.outbox) == 0


# --------------------------------------------------------------------------- #
# RecognitionRecorder.capture_snapshot
# --------------------------------------------------------------------------- #
async def test_capture_snapshot_stores_and_attaches(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    storage = FakeStorage()
    recorder = _recorder(uow_factory, FakeSnapshotProvider(b"jpeg-bytes"), storage)
    match = MatchResult("AB123CD", _cached_plate(), MatchVia.TEXT)
    rec_id = await recorder.record_intent(_event(), match)

    await recorder.capture_snapshot(rec_id, "driveway", "evt-1")

    assert len(storage.saved) == 1
    assert b"jpeg-bytes" in storage.saved.values()
    # Snapshot row created and linked back to the recognition.
    rec = uow_factory.db.recognitions[rec_id]
    assert rec.snapshot_id is not None
    snap = uow_factory.db.snapshots[rec.snapshot_id]
    assert snap.recognition_id == rec_id


async def test_capture_snapshot_none_provider_stores_nothing(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    storage = FakeStorage()
    recorder = _recorder(uow_factory, FakeSnapshotProvider(None), storage)
    match = MatchResult("AB123CD", _cached_plate(), MatchVia.TEXT)
    rec_id = await recorder.record_intent(_event(), match)

    # Best-effort: no bytes available -> no store, no attach, no raise.
    await recorder.capture_snapshot(rec_id, "driveway", "evt-1")

    assert storage.saved == {}
    assert uow_factory.db.recognitions[rec_id].snapshot_id is None


# --------------------------------------------------------------------------- #
# IngestRecognition.handle (real PlateResolver + RecognitionRecorder, fakes)
# --------------------------------------------------------------------------- #
def _ingest(uow_factory: FakeUnitOfWorkFactory, policy: EventFilterPolicy) -> IngestRecognition:
    resolver = PlateResolver(cache=FakeCache(), uow_factory=uow_factory)
    recorder = _recorder(uow_factory, FakeSnapshotProvider(), FakeStorage())
    return IngestRecognition(
        resolver=resolver,
        recorder=recorder,
        policy_source=lambda: policy,
    )


async def test_handle_drops_filtered_out_event(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    # Policy only monitors a different camera than the event's.
    policy = EventFilterPolicy(cameras=(CameraFilter(name="backyard"),))
    ingest = _ingest(uow_factory, policy)

    await ingest.handle(_event(camera="driveway"))

    assert uow_factory.db.recognitions == {}


async def test_handle_records_accepted_event(
    uow_factory: FakeUnitOfWorkFactory,
) -> None:
    policy = EventFilterPolicy(cameras=(CameraFilter(name="driveway"),))
    ingest = _ingest(uow_factory, policy)

    await ingest.handle(_event(camera="driveway"))

    assert len(uow_factory.db.recognitions) == 1
    rec = next(iter(uow_factory.db.recognitions.values()))
    assert rec.camera == "driveway"
    assert rec.event_id == "evt-1"

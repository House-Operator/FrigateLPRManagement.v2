"""RecognitionRecorder — persist the recognition (+ snapshot) in SHORT
transactions and enqueue the garage-open command in the outbox (v1 C4 fix).

The DB session is never held across device or HTTP I/O: snapshot bytes are
fetched and stored *outside* the transaction that creates the recognition.
"""

from __future__ import annotations

from typing import Any

from app.core.observability import get_logger
from app.domain.models.recognition import NewRecognition
from app.domain.ports.snapshots import SnapshotProviderPort, SnapshotStoragePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import GarageActionStatus
from app.domain.values.frigate import FrigateEvent
from app.domain.values.match import MatchResult
from app.domain.values.outbox import OpenGarageCommand

_log = get_logger("recorder")


class RecognitionRecorder:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        snapshot_provider: SnapshotProviderPort,
        storage: SnapshotStoragePort,
    ) -> None:
        self._uow_factory = uow_factory
        self._provider = snapshot_provider
        self._storage = storage

    async def record_intent(self, event: FrigateEvent, match: MatchResult) -> int:
        """Create the recognition row and, if monitored, enqueue the open command.

        Returns the new recognition id. One short transaction.
        """
        monitored = match.is_monitored
        new = NewRecognition(
            plate_number=event.plate,
            camera=event.camera,
            event_id=event.event_id,
            plate_id=match.plate.plate_id if match.plate else None,
            vehicle_name=event.vehicle_name,
            garage_action_status=None if monitored else GarageActionStatus.SKIPPED,
        )
        async with self._uow_factory() as uow:
            recognition = await uow.recognitions.create(new)
            if monitored and match.plate is not None:
                await uow.outbox.enqueue(
                    OpenGarageCommand(
                        event_id=event.event_id,
                        recognition_id=recognition.id,
                        normalized_plate=match.normalized,
                        cooldown_key=match.plate.cooldown_key,
                    )
                )
        return recognition.id

    async def capture_snapshot(self, recognition_id: int, camera: str, event_id: str) -> None:
        """Fetch + store a snapshot OUTSIDE any recognition transaction.

        Failures only warn — a recognition without a snapshot is still valid.
        """
        try:
            data = await self._provider.fetch(camera, event_id)
        except Exception as exc:
            _log.warning("snapshot_fetch_failed", camera=camera, error=str(exc))
            return
        if not data:
            return
        try:
            stored = await self._storage.save(recognition_id, data, "image/jpeg")
            async with self._uow_factory() as uow:
                await uow.recognitions.attach_snapshot(recognition_id, stored)
        except Exception as exc:
            _log.warning("snapshot_store_failed", recognition_id=recognition_id, error=str(exc))

    async def set_outcome(
        self, recognition_id: int | None, action: Any, status: GarageActionStatus
    ) -> None:
        if recognition_id is None:
            return
        async with self._uow_factory() as uow:
            await uow.recognitions.set_garage_outcome(recognition_id, action, status)

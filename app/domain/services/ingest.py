"""IngestRecognition — the recognition pipeline use-case.

filter (pure) -> resolve -> record intent (short tx + outbox) -> capture snapshot.
The actual door open happens asynchronously via the outbox processor, so no
device/HTTP I/O ever runs inside a DB transaction (v1 C4).
"""

from __future__ import annotations

from collections.abc import Callable

from app.core.observability import events_dropped, events_ingested, get_logger
from app.domain.policies.event_filter import event_filter
from app.domain.policies.normalize import normalize_plate
from app.domain.services.plate_resolver import PlateResolver
from app.domain.services.recognition_recorder import RecognitionRecorder
from app.domain.values.frigate import FrigateEvent
from app.domain.values.tuning import EventFilterPolicy

_log = get_logger("ingest")


class IngestRecognition:
    def __init__(
        self,
        *,
        resolver: PlateResolver,
        recorder: RecognitionRecorder,
        policy_source: Callable[[], EventFilterPolicy],
    ) -> None:
        self._resolver = resolver
        self._recorder = recorder
        self._policy_source = policy_source

    async def handle(self, event: FrigateEvent) -> None:
        decision = event_filter(event, self._policy_source())
        if not decision:
            events_dropped.labels(reason=decision.reason.split()[0]).inc()
            _log.debug("event_dropped", camera=event.camera, reason=decision.reason)
            return

        events_ingested.inc()
        normalized = normalize_plate(event.plate)
        match = await self._resolver.resolve(normalized, event.vehicle_name)
        recognition_id = await self._recorder.record_intent(event, match)
        await self._recorder.capture_snapshot(recognition_id, event.camera, event.event_id)

        _log.info(
            "recognition_processed",
            recognition_id=recognition_id,
            normalized=normalized,
            camera=event.camera,
            monitored=match.is_monitored,
            via=match.via.value,
        )

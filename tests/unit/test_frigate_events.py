"""Frigate ``tracked_object_update`` handling: LPR accepted, other types ignored quietly,
genuinely broken payloads still malformed."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from app.core.observability import REGISTRY, events_malformed
from app.domain.models.config import FrigateConfig
from app.domain.values.frigate import FrigateEvent
from app.domain.values.results import IgnoredEvent, MalformedEvent
from app.infrastructure.mqtt.ingest import MqttIngest

TOPIC = FrigateConfig().recognition_topic


# -- parsing ------------------------------------------------------------------
def test_lpr_payload_is_accepted() -> None:
    ev = FrigateEvent.from_frigate_payload(
        {"type": "lpr", "plate": "CB8789PE", "camera": "gate", "id": "e1", "score": 0.9}
    )
    assert ev.plate == "CB8789PE" and ev.camera == "gate"


@pytest.mark.parametrize("kind", ["face", "classification", "something_new"])
def test_other_valid_types_are_ignored_not_malformed(kind: str) -> None:
    with pytest.raises(IgnoredEvent) as err:
        FrigateEvent.from_frigate_payload({"type": kind, "camera": "gate", "id": "x"})
    assert err.value.event_type == kind
    assert not isinstance(err.value, MalformedEvent)


@pytest.mark.parametrize("payload", [{}, {"type": None}, {"type": 7}, {"type": ["lpr"]}])
def test_missing_or_non_string_type_is_malformed(payload: dict[str, Any]) -> None:
    with pytest.raises(MalformedEvent):
        FrigateEvent.from_frigate_payload(payload)


def test_lpr_with_bad_fields_is_still_malformed() -> None:
    with pytest.raises(MalformedEvent):
        FrigateEvent.from_frigate_payload({"type": "lpr", "plate": "", "camera": "gate"})


# -- MQTT dispatch --------------------------------------------------------------
class _Supervisor:
    def __init__(self) -> None:
        self.submitted: list[str] = []

    async def submit(self, key: str, _job: object) -> None:
        self.submitted.append(key)


def _ingest() -> tuple[MqttIngest, _Supervisor]:
    sup = _Supervisor()
    mi = MqttIngest(
        mqtt_source=lambda: cast(Any, None),
        frigate_source=FrigateConfig,
        ingest=cast(Any, None),
        supervisor=cast(Any, sup),
        snapshot_cache=cast(Any, None),
    )
    return mi, sup


def _msg(payload: object) -> Any:
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    return SimpleNamespace(topic=TOPIC, payload=body)


def _ignored(kind: str) -> float:
    return REGISTRY.get_sample_value("lpr_events_ignored_total", {"type": kind}) or 0.0


async def test_face_update_is_ignored_and_metered_not_malformed() -> None:
    mi, sup = _ingest()
    ignored_before, bad_before = _ignored("face"), events_malformed._value.get()
    await mi._dispatch(_msg({"type": "face", "camera": "gate", "id": "f1"}), FrigateConfig())
    assert _ignored("face") == ignored_before + 1
    assert events_malformed._value.get() == bad_before  # the malformed alert must not fire
    assert sup.submitted == []


async def test_unknown_type_label_is_bounded() -> None:
    mi, _ = _ingest()
    before = _ignored("other")
    await mi._dispatch(_msg({"type": "x-random-123"}), FrigateConfig())
    assert _ignored("other") == before + 1
    assert _ignored("x-random-123") == 0.0  # arbitrary broker strings never become labels


async def test_lpr_update_is_submitted() -> None:
    mi, sup = _ingest()
    await mi._dispatch(
        _msg({"type": "lpr", "plate": "AB1234", "camera": "gate", "id": "e1"}), FrigateConfig()
    )
    assert sup.submitted == ["gate"]


@pytest.mark.parametrize("payload", [b"not json", b"{}", b'{"type": 5}', b"[1, 2]"])
async def test_broken_payloads_are_still_counted_as_malformed(payload: bytes) -> None:
    mi, sup = _ingest()
    before = events_malformed._value.get()
    await mi._dispatch(_msg(payload), FrigateConfig())
    assert events_malformed._value.get() == before + 1
    assert sup.submitted == []

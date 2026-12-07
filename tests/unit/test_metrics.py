"""Prometheus metrics: HTTP request metering, plate/label recognition counters, door latency."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from tests.fakes import (
    FakeCache,
    FakeCooldown,
    FakeCover,
    FakeSnapshotProvider,
    FakeStorage,
    FakeUnitOfWorkFactory,
)

import app.domain.services.garage_controller as gc_module
from app.core.observability import REGISTRY, plate_metrics
from app.domain.services.garage_controller import GarageController
from app.domain.services.ingest import IngestRecognition
from app.domain.services.plate_resolver import PlateResolver
from app.domain.services.recognition_recorder import RecognitionRecorder
from app.domain.values.door import DoorSnapshot
from app.domain.values.enums import DoorState, OpenSource
from app.domain.values.frigate import FrigateEvent
from app.domain.values.plate import CachedPlate
from app.domain.values.tuning import CameraFilter, EventFilterPolicy
from app.interfaces.api.metrics_middleware import HttpMetricsMiddleware


def _value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


# -- HTTP ---------------------------------------------------------------------------------
async def _item(request: Request) -> PlainTextResponse:
    return PlainTextResponse(request.path_params["item_id"])


async def _boom(request: Request) -> PlainTextResponse:
    raise RuntimeError("boom")


async def _ok(request: Request) -> PlainTextResponse:
    return PlainTextResponse("ok")


def _http_app() -> Starlette:
    app = Starlette(
        routes=[
            Route("/items/{item_id}", _item),
            Route("/boom", _boom),
            Route("/metrics", _ok),
            Route("/health/live", _ok),
        ]
    )
    app.add_middleware(HttpMetricsMiddleware)
    return app


async def test_http_requests_are_counted_by_route_template_not_raw_path() -> None:
    labels = {"method": "GET", "route": "/items/{item_id}", "status": "200"}
    before = _value("lpr_http_requests_total", **labels)
    async with AsyncClient(transport=ASGITransport(app=_http_app()), base_url="http://t") as c:
        for item in ("1", "2", "3"):
            assert (await c.get(f"/items/{item}")).status_code == 200
    assert _value("lpr_http_requests_total", **labels) - before == 3
    # one series for the template — never one per raw path (cardinality bound)
    assert not any(
        s.labels.get("route") == "/items/1"
        for m in REGISTRY.collect()
        for s in m.samples
        if m.name.startswith("lpr_http_requests")
    )
    assert _value("lpr_http_request_duration_seconds_count", method="GET", route="/items/{item_id}")


async def test_unmatched_paths_collapse_into_one_label() -> None:
    labels = {"method": "GET", "route": "unmatched", "status": "404"}
    before = _value("lpr_http_requests_total", **labels)
    async with AsyncClient(transport=ASGITransport(app=_http_app()), base_url="http://t") as c:
        for path in ("/nope/1", "/nope/2", "/wp-admin"):
            assert (await c.get(path)).status_code == 404
    assert _value("lpr_http_requests_total", **labels) - before == 3


async def test_unhandled_exception_is_counted_as_500_and_inflight_returns_to_zero() -> None:
    labels = {"method": "GET", "route": "/boom", "status": "500"}
    before = _value("lpr_http_requests_total", **labels)
    in_flight = _value("lpr_http_requests_in_progress")
    app = _http_app()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        assert (await c.get("/boom")).status_code == 500
    assert _value("lpr_http_requests_total", **labels) - before == 1
    assert _value("lpr_http_requests_in_progress") == in_flight


async def test_scrapes_and_probes_are_not_metered() -> None:
    def total() -> float:
        return sum(
            s.value
            for m in REGISTRY.collect()
            for s in m.samples
            if s.name == "lpr_http_requests_total"
        )

    before = total()
    async with AsyncClient(transport=ASGITransport(app=_http_app()), base_url="http://t") as c:
        await c.get("/metrics")
        await c.get("/health/live")
    assert total() == before


def test_route_template_restores_the_router_prefix_without_leaking_param_values() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from app.interfaces.api.metrics_middleware import _route_template  # noqa: PLC0415

    def scope(route: str | None, path: str) -> dict[str, object]:
        return {"route": SimpleNamespace(path=route) if route else None, "path": path}

    # FastAPI keeps nested routers un-flattened: route.path is relative to the router
    assert (
        _route_template(scope("/plates/{plate_id}", "/api/v1/plates/12345"))
        == "/api/v1/plates/{plate_id}"
    )
    assert _route_template(scope("/auth/me", "/api/v1/auth/me")) == "/api/v1/auth/me"
    assert _route_template(scope("/login", "/login")) == "/login"
    assert _route_template(scope("/", "/")) == "/"
    # catch-all params could span segments: never derive a prefix from them
    assert _route_template(scope("/static/{p:path}", "/x/y/static/a/b/c")) == "/static/{p:path}"
    assert _route_template(scope(None, "/whatever/123")) == "unmatched"


# -- recognitions (plates / labels) -------------------------------------------------------
def _plate(
    plate_id: int, number: str, labels: tuple[str, ...], owner: str = "Alice"
) -> CachedPlate:
    return CachedPlate(
        plate_id=plate_id,
        normalized_plate_number=number,
        owner_name=owner,
        allowed_labels=labels,
        enabled=True,
        user_owner_id=1,
    )


async def _ingest(plates: list[CachedPlate]) -> IngestRecognition:
    uow = FakeUnitOfWorkFactory()
    cache = FakeCache()
    for p in plates:
        await cache.store(p, 60)
    await cache.reindex(plates)
    return IngestRecognition(
        resolver=PlateResolver(cache=cache, uow_factory=uow),
        recorder=RecognitionRecorder(
            uow_factory=uow, snapshot_provider=FakeSnapshotProvider(), storage=FakeStorage()
        ),
        policy_source=lambda: EventFilterPolicy(cameras=(CameraFilter(name="driveway"),)),
    )


def _event(plate: str, vehicle: str | None = None, event_id: str = "e1") -> FrigateEvent:
    return FrigateEvent(
        plate=plate, camera="driveway", score=0.9, vehicle_name=vehicle, event_id=event_id
    )


async def test_known_plate_counts_plate_label_and_last_seen() -> None:
    ingest = await _ingest([_plate(1, "TESTA11", ("neighbors", "guests"))])
    before = {
        "plate": _value(
            "lpr_plate_recognitions_total", plate="TESTA11", registered="true", via="text"
        ),
        "match": _value("lpr_recognitions_total", result="text_match"),
        "n": _value("lpr_label_recognitions_total", label="neighbors"),
        "g": _value("lpr_label_recognitions_total", label="guests"),
    }
    await ingest.handle(_event("TEST-A11"))
    assert (
        _value("lpr_plate_recognitions_total", plate="TESTA11", registered="true", via="text")
        - before["plate"]
        == 1
    )
    assert _value("lpr_recognitions_total", result="text_match") - before["match"] == 1
    assert _value("lpr_label_recognitions_total", label="neighbors") - before["n"] == 1
    assert _value("lpr_label_recognitions_total", label="guests") - before["g"] == 1
    assert (
        _value("lpr_plate_last_seen_timestamp_seconds", plate="TESTA11", registered="true")
        > 1_700_000_000
    )


async def test_label_match_is_counted_as_label_match() -> None:
    ingest = await _ingest([_plate(2, "TESTB22", ("bmwx1",), owner="Bob")])
    before = _value("lpr_plate_recognitions_total", plate="TESTB22", registered="true", via="label")
    await ingest.handle(_event("UNREADABLE9", vehicle="bmwx1", event_id="e2"))
    assert (
        _value("lpr_plate_recognitions_total", plate="TESTB22", registered="true", via="label")
        - before
        == 1
    )


@pytest.fixture
def plate_cap():  # type: ignore[no-untyped-def]
    """Reset the shared unregistered-plate tracker around a test."""
    plate_metrics.reset()
    plate_metrics.configure(500)
    yield plate_metrics
    plate_metrics.reset()
    plate_metrics.configure(500)


async def test_unregistered_plate_text_is_exported_with_registered_false(plate_cap) -> None:  # type: ignore[no-untyped-def]
    ingest = await _ingest([_plate(3, "TESTC33", ("neighbors",))])
    before = _value("lpr_recognitions_total", result="unknown")
    await ingest.handle(_event("ZZ-999-ZZ", event_id="e3"))
    await ingest.handle(_event("ZZ-999-ZZ", event_id="e4"))
    assert _value("lpr_recognitions_total", result="unknown") - before == 2
    assert (
        _value("lpr_plate_recognitions_total", plate="ZZ999ZZ", registered="false", via="none") == 2
    )
    assert _value("lpr_plate_last_seen_timestamp_seconds", plate="ZZ999ZZ", registered="false") > 0
    # unregistered plates carry no labels
    assert not any(
        s.labels.get("label") for m in REGISTRY.collect() for s in m.samples if "ZZ999ZZ" in str(s)
    )


def _series_plates(registered: str) -> set[str]:
    return {
        s.labels["plate"]
        for m in REGISTRY.collect()
        for s in m.samples
        if s.name == "lpr_plate_recognitions_total" and s.labels.get("registered") == registered
    }


def test_unregistered_series_are_capped_and_least_recently_seen_is_evicted(plate_cap) -> None:  # type: ignore[no-untyped-def]
    plate_cap.configure(3)
    for plate in ("AAA1", "BBB2", "CCC3"):
        plate_cap.unregistered(plate)
    plate_cap.unregistered("AAA1")  # AAA1 is now the most recent; BBB2 the oldest
    plate_cap.unregistered("DDD4")  # over the cap -> evict BBB2
    assert _series_plates("false") == {"AAA1", "CCC3", "DDD4"}
    assert _value("lpr_plate_last_seen_timestamp_seconds", plate="BBB2", registered="false") == 0
    for i in range(50):  # a busy street never grows beyond the cap
        plate_cap.unregistered(f"CAR{i}")
    assert len(_series_plates("false")) == 3


def test_cap_of_zero_exports_no_unregistered_plate_text(plate_cap) -> None:  # type: ignore[no-untyped-def]
    plate_cap.configure(0)
    plate_cap.unregistered("NOPE1")
    assert "NOPE1" not in _series_plates("false")


def test_lowering_the_cap_trims_existing_series(plate_cap) -> None:  # type: ignore[no-untyped-def]
    for plate in ("P1", "P2", "P3", "P4"):
        plate_cap.unregistered(plate)
    plate_cap.configure(2)
    assert _series_plates("false") == {"P3", "P4"}


def test_a_plate_that_becomes_registered_retires_its_unregistered_series(plate_cap) -> None:  # type: ignore[no-untyped-def]
    plate_cap.unregistered("NEWCAR1")
    assert "NEWCAR1" in _series_plates("false")
    plate_cap.registered("NEWCAR1", "text")
    assert "NEWCAR1" not in _series_plates("false")
    assert "NEWCAR1" in _series_plates("true")


def test_overlong_or_empty_plate_values_cannot_make_huge_label_values(plate_cap) -> None:  # type: ignore[no-untyped-def]
    plate_cap.unregistered("X" * 500)
    plate_cap.unregistered("")
    assert "X" * 16 in _series_plates("false")
    assert "(empty)" in _series_plates("false")
    assert max(len(p) for p in _series_plates("false")) <= 16


# -- door command latency -----------------------------------------------------------------
class _AutoClock:
    def __init__(self) -> None:
        self._now = datetime(2026, 1, 1, tzinfo=UTC)

    def now(self) -> datetime:
        self._now += timedelta(seconds=0.3)
        return self._now


async def test_open_command_latency_is_recorded(
    tuning,
    monkeypatch: pytest.MonkeyPatch,  # type: ignore[no-untyped-def]
) -> None:
    monkeypatch.setattr(gc_module, "_POLL_INTERVAL_S", 0.0)
    controller = GarageController(
        cover=FakeCover([DoorSnapshot(DoorState.OPEN, 100, True)]),
        cooldown=FakeCooldown(),
        tuning=tuning,
        clock=_AutoClock(),
        outcome_sink=None,
    )
    before = _value("lpr_door_command_seconds_count", source="auto")
    await controller.open(source=OpenSource.AUTO, cooldown_key="k", recognition_id=1)
    if controller._monitor_task is not None:
        await controller._monitor_task
    assert _value("lpr_door_command_seconds_count", source="auto") - before == 1
    assert _value("lpr_door_command_seconds_sum", source="auto") >= 0.0

"""Unit tests for the pure domain policies (no I/O, no fakes needed)."""

from __future__ import annotations

import pytest

from app.domain.policies.door import is_fully_open
from app.domain.policies.event_filter import event_filter
from app.domain.policies.normalize import normalize_plate
from app.domain.policies.recovery import RecoveryAction, RecoveryContext, decide
from app.domain.values.door import DoorSnapshot
from app.domain.values.enums import DoorState
from app.domain.values.frigate import FrigateEvent
from app.domain.values.tuning import CameraFilter, EventFilterPolicy, GarageTuning


# --------------------------------------------------------------------------- #
# normalize_plate
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ab 12-cd!", "AB12CD"),
        ("  abc123  ", "ABC123"),
        ("a.b/c", "ABC"),
        ("", ""),
        ("!@#$", ""),
    ],
)
def test_normalize_plate_strips_and_uppercases(raw: str, expected: str) -> None:
    assert normalize_plate(raw) == expected


# --------------------------------------------------------------------------- #
# event_filter
# --------------------------------------------------------------------------- #
def _event(camera: str, score: float) -> FrigateEvent:
    return FrigateEvent(plate="ABC123", camera=camera, score=score, event_id="e1")


def test_event_filter_rejects_unmonitored_camera() -> None:
    policy = EventFilterPolicy(cameras=(CameraFilter("front", 0.5),), global_min_score=0.3)
    decision = event_filter(_event("back", 0.99), policy)
    assert not decision
    assert not decision.passed
    assert "not monitored" in decision.reason


def test_event_filter_rejects_below_camera_min_score() -> None:
    # max(global 0.3, camera 0.5) == 0.5; a 0.4 score must fail.
    policy = EventFilterPolicy(cameras=(CameraFilter("front", 0.5),), global_min_score=0.3)
    decision = event_filter(_event("front", 0.4), policy)
    assert not decision
    assert "< min" in decision.reason


def test_event_filter_rejects_below_global_min_score() -> None:
    # Camera min is lax (0.1) but the global floor (0.6) still gates.
    policy = EventFilterPolicy(cameras=(CameraFilter("front", 0.1),), global_min_score=0.6)
    decision = event_filter(_event("front", 0.5), policy)
    assert not decision


def test_event_filter_accepts_passing_event() -> None:
    policy = EventFilterPolicy(cameras=(CameraFilter("front", 0.5),), global_min_score=0.3)
    decision = event_filter(_event("front", 0.9), policy)
    assert decision
    assert decision.passed
    assert decision.reason == "accepted"


# --------------------------------------------------------------------------- #
# door.is_fully_open
# --------------------------------------------------------------------------- #
def test_is_fully_open_at_threshold() -> None:
    tuning = GarageTuning(open_position=90)
    assert is_fully_open(DoorSnapshot(DoorState.OPEN, 90, True), tuning)


def test_is_fully_open_above_threshold() -> None:
    tuning = GarageTuning(open_position=90)
    assert is_fully_open(DoorSnapshot(DoorState.OPEN, 100, True), tuning)


def test_is_fully_open_below_threshold() -> None:
    tuning = GarageTuning(open_position=90)
    assert not is_fully_open(DoorSnapshot(DoorState.OPEN, 89, True), tuning)


# --------------------------------------------------------------------------- #
# recovery.decide — every RecoveryAction outcome
# --------------------------------------------------------------------------- #
_TUNING = GarageTuning(
    open_position=90,
    max_recovery_attempts=2,
    monitor_timeout_s=35.0,
    reopen_on_idle_stall=False,
)


def _ctx(
    snapshot: DoorSnapshot,
    *,
    attempts: int = 0,
    position_frozen: bool = False,
    elapsed_s: float = 0.0,
) -> RecoveryContext:
    return RecoveryContext(
        snapshot=snapshot,
        attempts=attempts,
        position_frozen=position_frozen,
        elapsed_s=elapsed_s,
    )


def test_decide_done_when_fully_open() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.OPEN, 100, True))
    assert decide(ctx, _TUNING) is RecoveryAction.DONE


def test_decide_abort_when_disconnected_flag() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.OPENING, 50, False))
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_abort_when_disconnected_state() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.DISCONNECTED, None, True))
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_abort_when_closed() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.CLOSED, 0, True))
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_abort_when_closing() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.CLOSING, 40, True))
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_abort_on_timeout() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.OPENING, 50, True), elapsed_s=35.0)
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_abort_on_idle_partial_with_reopen_off() -> None:
    # OPEN but below threshold, no longer moving, reopen_on_idle_stall=False.
    ctx = _ctx(DoorSnapshot(DoorState.OPEN, 50, True))
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_reopen_when_opening_and_frozen_under_cap() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.OPENING, 50, True), attempts=0, position_frozen=True)
    assert decide(ctx, _TUNING) is RecoveryAction.REOPEN


def test_decide_abort_when_reopen_cap_reached() -> None:
    ctx = _ctx(
        DoorSnapshot(DoorState.OPENING, 50, True),
        attempts=2,
        position_frozen=True,
    )
    assert decide(ctx, _TUNING) is RecoveryAction.ABORT


def test_decide_wait_when_opening_not_frozen() -> None:
    ctx = _ctx(DoorSnapshot(DoorState.OPENING, 50, True), position_frozen=False)
    assert decide(ctx, _TUNING) is RecoveryAction.WAIT


def test_decide_reopen_on_idle_partial_when_enabled() -> None:
    tuning = GarageTuning(open_position=90, max_recovery_attempts=2, reopen_on_idle_stall=True)
    ctx = _ctx(DoorSnapshot(DoorState.OPEN, 50, True), attempts=0)
    assert decide(ctx, tuning) is RecoveryAction.REOPEN

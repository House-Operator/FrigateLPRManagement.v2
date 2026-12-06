"""Recognition event filter (pure). Camera + score gating, unit-testable with
no MQTT. A missing score already defaulted to 0.0 at validation, so it can
never pass a threshold (v1 bug fixed upstream in FrigateEvent)."""

from __future__ import annotations

from dataclasses import dataclass

from app.domain.values.frigate import FrigateEvent
from app.domain.values.tuning import EventFilterPolicy


@dataclass(frozen=True, slots=True)
class FilterDecision:
    passed: bool
    reason: str

    def __bool__(self) -> bool:
        return self.passed


def event_filter(event: FrigateEvent, policy: EventFilterPolicy) -> FilterDecision:
    """Decide whether a recognition event should enter the pipeline."""
    min_score = policy.global_min_score
    if policy.cameras:
        match = next((c for c in policy.cameras if c.name == event.camera), None)
        if match is None:
            return FilterDecision(False, f"camera {event.camera!r} not monitored")
        # Per-camera min_score overrides the global when stricter-or-equal set.
        min_score = max(policy.global_min_score, match.min_score)

    if event.score < min_score:
        return FilterDecision(False, f"score {event.score:.3f} < min {min_score:.3f}")
    return FilterDecision(True, "accepted")

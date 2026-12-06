"""Validated Frigate ingest event.

A missing ``score`` defaults to 0.0 so it can never pass a threshold (v1 bug:
score defaulted to 1.0 and passed everything). Parse/validation failures raise
``MalformedEvent`` at the adapter boundary and are metered, never silently dropped.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.domain.values.results import MalformedEvent


class FrigateEvent(BaseModel):
    """A typed, validated recognition event handed to the ingest use-case."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    plate: str = Field(min_length=1)
    camera: str = Field(min_length=1)
    score: float = Field(default=0.0, ge=0.0, le=1.0)
    vehicle_name: str | None = None
    event_id: str = Field(min_length=1)

    @field_validator("plate", "camera", mode="before")
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("vehicle_name", mode="before")
    @classmethod
    def _blank_to_none(cls, value: object) -> object:
        if isinstance(value, str):
            v = value.strip()
            return v or None
        return value

    @classmethod
    def from_frigate_payload(cls, payload: dict[str, Any]) -> FrigateEvent:
        """Build from a decoded Frigate ``tracked_object_update`` message.

        Frigate publishes LPR updates as ``{"type": "lpr", ...}`` with the plate
        text, camera, recognized name, score and the tracked-object id. We only
        accept ``type == 'lpr'``; anything else is malformed for our purposes.
        """
        if payload.get("type") != "lpr":
            raise MalformedEvent(f"unexpected message type: {payload.get('type')!r}")
        plate = payload.get("plate") or payload.get("sub_label") or ""
        camera = payload.get("camera") or ""
        event_id = payload.get("id") or payload.get("event_id") or ""
        if not event_id:
            # No stable id from Frigate — derive a deterministic one so outbox
            # idempotency still dedupes the same (camera, plate) burst.
            event_id = f"{camera}:{plate}"
        raw_score = payload.get("score", payload.get("plate_score"))
        try:
            return cls(
                plate=str(plate),
                camera=str(camera),
                score=float(raw_score) if raw_score is not None else 0.0,
                vehicle_name=payload.get("name") or payload.get("label"),
                event_id=str(event_id),
            )
        except (ValueError, TypeError) as exc:
            raise MalformedEvent(str(exc)) from exc

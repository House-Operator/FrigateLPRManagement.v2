"""Injected tuning objects — were scattered module constants in v1."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

FailMode = Literal["closed", "open"]


@dataclass(frozen=True, slots=True)
class GarageTuning:
    """All garage timing/policy knobs, sourced from Settings and injected."""

    open_position: int = 90
    stall_grace_s: float = 5.0
    max_recovery_attempts: int = 2
    monitor_timeout_s: float = 35.0
    open_confirm_timeout_s: float = 15.0
    cooldown_ttl_s: int = 30
    cooldown_fail_mode: FailMode = "closed"
    reopen_on_idle_stall: bool = False
    device_call_timeout_s: float = 10.0


@dataclass(frozen=True, slots=True)
class CameraFilter:
    """Per-camera recognition filter."""

    name: str
    min_score: float = 0.0


@dataclass(frozen=True, slots=True)
class EventFilterPolicy:
    """Camera + score filtering config for the ingest policy."""

    cameras: tuple[CameraFilter, ...]
    global_min_score: float = 0.0

"""Stall auto-recovery decision (PURE — no I/O, fully unit-testable).

Preserves v1's recovery semantics:
- Re-issue OPEN only while the opener still reports ``OPENING`` but the position
  is frozen (a comms stall), bounded to ``max_recovery_attempts``.
- Abort on CLOSING / returned-to-CLOSED, or once the monitor timeout elapses.
- Do NOT override an idle partial stop (travel-limit / obstruction / manual
  STOP) unless ``reopen_on_idle_stall`` is set.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum, auto

from app.domain.policies.door import is_fully_open
from app.domain.values.door import DoorSnapshot
from app.domain.values.enums import DoorState
from app.domain.values.tuning import GarageTuning


class RecoveryAction(StrEnum):
    WAIT = auto()  # still progressing; poll again
    DONE = auto()  # fully open; stop the monitor
    ABORT = auto()  # give up (closed/closing/timeout/disconnected/idle-stop)
    REOPEN = auto()  # comms stall while opening; re-issue OPEN


@dataclass(frozen=True, slots=True)
class RecoveryContext:
    """Everything ``decide`` needs — gathered by the monitor, passed in purely."""

    snapshot: DoorSnapshot
    attempts: int  # REOPENs issued so far
    position_frozen: bool  # position unchanged beyond the stall grace
    elapsed_s: float  # since the monitor started


def decide(ctx: RecoveryContext, tuning: GarageTuning) -> RecoveryAction:
    snap = ctx.snapshot

    if not snap.connected or snap.state is DoorState.DISCONNECTED:
        return RecoveryAction.ABORT

    if is_fully_open(snap, tuning):
        return RecoveryAction.DONE

    if ctx.elapsed_s >= tuning.monitor_timeout_s:
        return RecoveryAction.ABORT

    if snap.state in (DoorState.CLOSING, DoorState.CLOSED):
        # Someone/something is closing it or it returned to closed — stand down.
        return RecoveryAction.ABORT

    if snap.state is DoorState.OPENING:
        if ctx.position_frozen:
            # Comms stall: opener thinks it's moving but position isn't changing.
            if ctx.attempts < tuning.max_recovery_attempts:
                return RecoveryAction.REOPEN
            return RecoveryAction.ABORT
        return RecoveryAction.WAIT

    if snap.state is DoorState.OPEN:
        # Opened but below threshold and no longer moving: an idle partial stop.
        if tuning.reopen_on_idle_stall and ctx.attempts < tuning.max_recovery_attempts:
            return RecoveryAction.REOPEN
        return RecoveryAction.ABORT

    # UNKNOWN / RESTARTING: keep waiting until the timeout above trips.
    return RecoveryAction.WAIT

"""Passkey / WebAuthn credential domain entities."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True, slots=True)
class Passkey:
    id: int
    user_id: int
    credential_id: str
    public_key: str
    sign_count: int
    device_name: str
    created_at: datetime


@dataclass(frozen=True, slots=True)
class NewPasskey:
    user_id: int
    credential_id: str
    public_key: str
    sign_count: int
    device_name: str = ""

"""Password hashing (argon2) and optional machine-API JWT signing.

UI sessions are server-side (NiceGUI per-user storage keyed by a signed httpOnly
cookie) — no token is stored in the browser (v1 localStorage gap closed). JWT is
provided only for an optional machine API.
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher()

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
MAX_EMAIL_LENGTH = 254  # RFC 5321 path limit


def derive_key(secret: str, purpose: str) -> str:
    """Purpose-bound subkey of ``secret`` (HMAC-SHA256), so one master key never signs
    two different things (e.g. the API session cookie vs NiceGUI's storage)."""
    return hmac.new(secret.encode(), f"frigate-lpr:{purpose}".encode(), hashlib.sha256).hexdigest()


class WeakPasswordError(ValueError):
    """Raised when a password fails the strength policy."""


def validate_password_strength(password: str) -> None:
    """Enforce a minimum strength policy (v1 had none)."""
    if not (MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH):
        raise WeakPasswordError(
            f"password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters"
        )
    if password.lower() in {"password", "changeme", "change-me", "admin"}:
        raise WeakPasswordError("password is too common")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(hashed: str, password: str) -> bool:
    """Verify a password. Returns False on mismatch OR malformed hash (no 500)."""
    try:
        return _hasher.verify(hashed, password)
    except (VerificationError, InvalidHashError):
        return False


def needs_rehash(hashed: str) -> bool:
    try:
        return _hasher.check_needs_rehash(hashed)
    except (VerificationError, InvalidHashError):  # pragma: no cover
        return False


class JWTCodec:
    """Minimal HS256 codec for an optional machine API."""

    def __init__(self, secret: str, *, algorithm: str = "HS256") -> None:
        self._secret = secret
        self._alg = algorithm

    def encode(self, claims: dict[str, Any], *, ttl_s: int, now: float) -> str:
        payload = {**claims, "iat": int(now), "exp": int(now) + ttl_s}
        return jwt.encode(payload, self._secret, algorithm=self._alg)

    def decode(self, token: str) -> dict[str, Any]:
        return jwt.decode(token, self._secret, algorithms=[self._alg])


def monotonic_now() -> float:
    """Wall-clock seconds for token iat/exp (kept out of the pure domain)."""
    return time.time()

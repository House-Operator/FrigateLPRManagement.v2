"""At-rest secret encryption — a dedicated, versioned key (MultiFernet).

Separate from the session/JWT signing key (v1 used ``SHA-256(SECRET_KEY)`` for
both, so rotating one bricked the other). ``ENCRYPTION_KEY`` may be a
comma-separated list: the first key encrypts, all keys decrypt — rotate by
prepending a new key. Structurally satisfies ``app.domain.ports.security.SecretBoxPort``.
"""

from __future__ import annotations

from cryptography.fernet import Fernet, InvalidToken, MultiFernet


class FernetSecretBox:
    """Encrypt/decrypt strings with a versioned MultiFernet key set."""

    def __init__(self, keys: list[str]) -> None:
        if not keys:
            raise ValueError("at least one encryption key is required")
        self._fernet = MultiFernet([Fernet(k.encode()) for k in keys])

    def encrypt(self, plaintext: str) -> str:
        return self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, token: str) -> str:
        try:
            return self._fernet.decrypt(token.encode()).decode()
        except InvalidToken as exc:  # pragma: no cover - corrupt/rotated-out token
            raise ValueError("could not decrypt secret (bad key or corrupt token)") from exc

    def rotate(self, token: str) -> str:
        """Re-encrypt a token under the primary key (for key rotation)."""
        return self._fernet.rotate(token.encode()).decode()

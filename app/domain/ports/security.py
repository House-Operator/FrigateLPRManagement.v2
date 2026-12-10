"""Security port — at-rest secret encryption (MultiFernet in production)."""

from __future__ import annotations

from typing import Protocol


class SecretBoxPort(Protocol):
    """Encrypt/decrypt stored integration secrets with a dedicated, versioned key."""

    def encrypt(self, plaintext: str) -> str:
        raise NotImplementedError

    def decrypt(self, token: str) -> str:
        raise NotImplementedError

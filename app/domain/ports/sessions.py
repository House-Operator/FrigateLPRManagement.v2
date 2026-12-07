"""Server-side session store port (Redis in production).

The browser only ever holds an opaque random id. Revocation (logout, password
change) is therefore real: deleting the server-side record kills every copy of
the cookie.
"""

from __future__ import annotations

from typing import Protocol

from app.domain.values.session import AuthMethod, SessionData


class SessionStorePort(Protocol):
    async def create(self, user_id: int, method: AuthMethod, ttl_s: int) -> str:
        """Create a session and return its opaque id."""
        ...

    async def get(self, session_id: str) -> SessionData | None:
        """Return the session, or None if unknown/expired. Must fail CLOSED (None) on errors."""
        ...

    async def revoke(self, session_id: str) -> None: ...

    async def revoke_all_for_user(self, user_id: int) -> None: ...

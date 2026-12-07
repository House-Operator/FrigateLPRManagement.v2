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

    async def get(self, session_id: str) -> SessionData | None:
        """Return the session, or None if unknown/expired. Must fail CLOSED (None) on errors."""

    async def revoke(self, session_id: str) -> None:
        """Delete one session (idempotent)."""

    async def revoke_all_for_user(self, user_id: int) -> None:
        """Delete every session of a user."""

    async def issue_handoff(self, session_id: str, browser_id: str, ttl_s: int) -> str:
        """Mint a single-use, short-lived ticket that exchanges for ``session_id`` — but only
        from the browser identified by ``browser_id`` (binds it, defeating login CSRF)."""

    async def redeem_handoff(self, ticket: str) -> tuple[str, str] | None:
        """Atomically consume a ticket -> ``(session_id, browser_id)``; None if unknown,
        expired or already used. Must fail CLOSED (None) on errors."""

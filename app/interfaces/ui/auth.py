"""UI-side session helpers.

NiceGUI's per-user storage holds only an opaque server-side session id (``sid``);
the session itself lives in the same Redis store the API uses, so logout and
password changes revoke it for real and every login issues a fresh id.
"""

from __future__ import annotations

import contextlib

from nicegui import app, context

from app.container import Container
from app.domain.models.user import User
from app.domain.values.results import DomainError
from app.domain.values.session import AuthMethod, ResolvedSession

SID = "sid"


def get_container() -> Container:
    import app.main as _main  # noqa: PLC0415

    return _main.app.state.container  # type: ignore[no-any-return]


def client_ip() -> str:
    """Client address as resolved by uvicorn (honours FORWARDED_ALLOW_IPS)."""
    try:
        request = context.client.request
        return request.client.host if request and request.client else "unknown"
    except RuntimeError:  # no active client context
        return "unknown"


def _sid() -> str | None:
    sid = app.storage.user.get(SID)
    return sid if isinstance(sid, str) else None


async def current_session() -> ResolvedSession | None:
    resolved = await get_container().sessions.resolve(_sid())
    if resolved is None:
        app.storage.user.clear()
        return None
    app.storage.user["restricted"] = resolved.restricted  # drives the page banner
    return resolved


async def begin_session(user: User, method: AuthMethod) -> None:
    """Replace any existing session with a brand-new one (no fixation)."""
    sid = await get_container().sessions.start(user, method, replace_session_id=_sid())
    app.storage.user.clear()
    app.storage.user[SID] = sid


async def end_session() -> int | None:
    """Revoke this browser's session; returns the user id it belonged to (if any)."""
    sid = _sid()
    resolved = await get_container().sessions.resolve(sid)
    app.storage.user.clear()
    with contextlib.suppress(DomainError):
        await get_container().sessions.end(sid)
    return resolved.user.id if resolved else None

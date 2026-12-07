"""UI-side session helpers.

The server-side session id (``sid``) lives in the signed session cookie — the same one the
API uses — never in NiceGUI's per-user storage. Websocket handlers cannot set cookies, so a
login is finished by a plain HTTP hop: the handler authenticates, mints a single-use ticket
bound to this browser, and navigates to ``/auth/establish`` (see ``session_routes``), which
replaces the cookie wholesale. That rotates NiceGUI's browser id too, so nothing planted in
the browser before login survives it. Logout/password change revoke the session in Redis.
"""

from __future__ import annotations

import contextlib
from urllib.parse import urlencode

from nicegui import app, context

from app.container import Container
from app.domain.models.user import User
from app.domain.values.results import DomainError
from app.domain.values.session import AuthMethod, ResolvedSession

SID = "sid"
BROWSER_ID = "id"  # NiceGUI's per-browser id inside the session cookie
LOGOUT_URL = "/auth/clear?next=/login"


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


def _cookie_value(key: str) -> str | None:
    """Read from the cookie as of the page request (handlers cannot see later changes)."""
    value = context.client.request.session.get(key)
    return value if isinstance(value, str) else None


def _sid() -> str | None:
    return _cookie_value(SID)


async def current_session() -> ResolvedSession | None:
    resolved = await get_container().sessions.resolve(_sid())
    if resolved is None:
        return None
    app.storage.client["restricted"] = resolved.restricted  # drives the page banner
    return resolved


async def begin_session(user: User, method: AuthMethod, *, next_path: str = "/") -> str:
    """Create a brand-new session (revoking this browser's old one) and return the URL that
    installs it in the browser. The caller must navigate there."""
    sessions = get_container().sessions
    sid = await sessions.start(user, method, replace_session_id=_sid())
    ticket = await sessions.issue_handoff(sid, _cookie_value(BROWSER_ID) or "")
    return "/auth/establish?" + urlencode({"t": ticket, "next": next_path})


async def end_session() -> int | None:
    """Revoke this browser's session server-side; returns the user id it belonged to.
    The caller then navigates to ``LOGOUT_URL`` to drop the cookie."""
    sid = _sid()
    resolved = await get_container().sessions.resolve(sid)
    with contextlib.suppress(DomainError):
        await get_container().sessions.end(sid)
    return resolved.user.id if resolved else None

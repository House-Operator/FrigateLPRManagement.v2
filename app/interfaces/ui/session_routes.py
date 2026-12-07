"""Plain-HTTP endpoints that finish UI login/logout.

NiceGUI handlers run over a websocket and cannot set cookies. These two routes can, which is
what lets a login REPLACE the whole session cookie — including NiceGUI's browser id.
"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request
from fastapi.responses import RedirectResponse

from app.interfaces.api.deps import SESSION_ID

router = APIRouter(prefix="/auth", include_in_schema=False)


def _safe_target(requested: str) -> str:
    """Map the requested ``next`` onto a fixed set of local paths. Every branch returns a
    string literal, so no user-controlled text ever reaches the redirect (no open redirect)."""
    if requested == "/change-password":
        return "/change-password"
    if requested == "/login":
        return "/login"
    return "/"


def _redirect(path: str) -> RedirectResponse:
    response = RedirectResponse(_safe_target(path), status_code=303)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.get("/establish")
async def establish(
    request: Request,
    t: str = Query("", max_length=128),
    next: str = Query("/", max_length=64),
) -> RedirectResponse:
    """Exchange a one-time ticket for the session cookie. The ticket only works from the
    browser it was issued to, so a leaked/forwarded link cannot log anyone else in."""
    browser_id = request.session.get("id")
    sid = None
    if t:
        sid = await request.app.state.container.sessions.redeem_handoff(
            t, browser_id if isinstance(browser_id, str) else ""
        )
    if sid is None:
        return _redirect("/login")
    request.session.clear()  # drops the old browser id; NiceGUI mints a fresh one next request
    request.session[SESSION_ID] = sid
    return _redirect(next)


@router.get("/clear")
async def clear(request: Request, next: str = Query("/login", max_length=64)) -> RedirectResponse:
    """Drop the session cookie. Safe to hit from anywhere: the server-side session was
    already revoked by the logout handler, so this has no effect beyond tidying the cookie."""
    request.session.clear()
    return _redirect(next)

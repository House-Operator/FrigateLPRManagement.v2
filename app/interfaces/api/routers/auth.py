"""Auth router — session login/logout, me, change-password (throttled).

The session cookie carries only an opaque id; the session itself lives server-side
(Redis), so logout / password change genuinely revoke it, and every login issues a
fresh id (no fixation).
"""

from __future__ import annotations

import contextlib
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.container import Container
from app.domain.values.results import DomainError
from app.domain.values.session import AuthMethod
from app.interfaces.api.deps import (
    SESSION_ID,
    CurrentSession,
    client_ip,
    get_container,
)
from app.interfaces.api.schemas import ChangePasswordRequest, LoginRequest, SessionUserOut

router = APIRouter(prefix="/auth", tags=["auth"])


def _out(session: CurrentSession) -> SessionUserOut:
    out = SessionUserOut.model_validate(session.user)
    out.restricted = session.restricted
    out.auth_method = session.method.value
    return out


@router.post("/login", response_model=SessionUserOut)
async def login(
    request: Request,
    body: LoginRequest,
    container: Annotated[Container, Depends(get_container)],
) -> SessionUserOut:
    ip = client_ip(request)
    if not await container.login_throttle.allow_password_attempt(ip, body.email):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many login attempts")
    user = await container.auth.authenticate(body.email, body.password, client_ip=ip)
    old = request.session.get(SESSION_ID)
    sid = await container.sessions.start(
        user, AuthMethod.PASSWORD, replace_session_id=old if isinstance(old, str) else None
    )
    request.session.clear()  # drop anything pre-login, then bind the NEW id
    request.session[SESSION_ID] = sid
    resolved = await container.sessions.resolve(sid)
    assert resolved is not None
    return _out(resolved)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    container: Annotated[Container, Depends(get_container)],
) -> None:
    sid = request.session.get(SESSION_ID)
    resolved = await container.sessions.resolve(sid if isinstance(sid, str) else None)
    request.session.clear()
    # Redis blip: the cookie is already gone client-side and the record will expire.
    with contextlib.suppress(DomainError):
        await container.sessions.end(sid if isinstance(sid, str) else None)
    if resolved is not None:
        await container.auth.record_logout(resolved.user.id)


@router.get("/me", response_model=SessionUserOut)
async def me(session: CurrentSession) -> SessionUserOut:
    return _out(session)


@router.post("/change-password", response_model=SessionUserOut)
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    session: CurrentSession,
    container: Annotated[Container, Depends(get_container)],
) -> SessionUserOut:
    user = session.user
    await container.auth.change_password(user.id, body.new_password)
    # Kill every session of this user (a stolen one included), then re-issue this one.
    await container.sessions.end_all(user.id)
    sid = await container.sessions.start(user, session.method)
    request.session.clear()
    request.session[SESSION_ID] = sid
    resolved = await container.sessions.resolve(sid)
    assert resolved is not None
    return _out(resolved)

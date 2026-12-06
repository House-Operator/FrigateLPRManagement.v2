"""Auth router — session login/logout, me, change-password (rate-limited)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status

from app.container import Container
from app.interfaces.api.deps import (
    SESSION_MUST_CHANGE,
    SESSION_UID,
    CurrentUser,
    get_container,
)
from app.interfaces.api.schemas import ChangePasswordRequest, LoginRequest, UserOut

router = APIRouter(prefix="/auth", tags=["auth"])


@router.post("/login", response_model=UserOut)
async def login(
    request: Request,
    body: LoginRequest,
    container: Annotated[Container, Depends(get_container)],
) -> UserOut:
    client_ip = request.client.host if request.client else "unknown"
    s = container.settings
    allowed = await container.rate_limiter.allow(
        f"login:{client_ip}", s.rate_limit_login_per_minute, 60
    ) and await container.rate_limiter.allow(
        f"login:acct:{body.email.lower()}", s.rate_limit_login_per_minute, 60
    )
    if not allowed:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "too many login attempts")
    user = await container.auth.authenticate(body.email, body.password)
    request.session[SESSION_UID] = user.id
    request.session[SESSION_MUST_CHANGE] = user.must_change_password
    return UserOut.model_validate(user)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    request: Request,
    container: Annotated[Container, Depends(get_container)],
) -> None:
    uid = request.session.get(SESSION_UID)
    request.session.clear()
    if uid:
        await container.auth.record_logout(int(uid))


@router.get("/me", response_model=UserOut)
async def me(user: CurrentUser) -> UserOut:
    return UserOut.model_validate(user)


@router.post("/change-password", response_model=UserOut)
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    user: CurrentUser,
    container: Annotated[Container, Depends(get_container)],
) -> UserOut:
    await container.auth.change_password(user.id, body.new_password)
    request.session[SESSION_MUST_CHANGE] = False
    refreshed = await container.auth.load_user(user.id)
    assert refreshed is not None
    return UserOut.model_validate(refreshed)

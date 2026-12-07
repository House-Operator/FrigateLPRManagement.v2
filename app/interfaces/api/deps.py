"""API dependencies: container access, session auth, role gating, error mapping."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from app.container import Container
from app.domain.models.user import User
from app.domain.values.enums import Role
from app.domain.values.results import (
    AuthenticationError,
    DomainError,
    EntityNotFound,
    PermissionDenied,
    PlateAlreadyExists,
    ProtectedAdminError,
    RateLimited,
)
from app.domain.values.session import ResolvedSession

SESSION_ID = "sid"  # the ONLY thing the cookie carries: an opaque server-side session id

# Endpoints an authenticated user may still reach while a password change is
# pending — everything else is blocked until they rotate (v1-review C7).
_MUST_CHANGE_ALLOWED = frozenset(
    {
        "/api/v1/auth/change-password",
        "/api/v1/auth/logout",
        "/api/v1/auth/me",
    }
)


def get_container(request: Request) -> Container:
    return request.app.state.container  # type: ignore[no-any-return]


def client_ip(request: Request) -> str:
    """Client address as resolved by uvicorn (honours FORWARDED_ALLOW_IPS)."""
    return request.client.host if request.client else "unknown"


async def get_resolved_session(
    request: Request, container: Annotated[Container, Depends(get_container)]
) -> ResolvedSession:
    sid = request.session.get(SESSION_ID)
    resolved = await container.sessions.resolve(sid if isinstance(sid, str) else None)
    if resolved is None:
        request.session.clear()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not authenticated")
    if resolved.user.must_change_password and request.url.path not in _MUST_CHANGE_ALLOWED:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "password change required")
    return resolved


CurrentSession = Annotated[ResolvedSession, Depends(get_resolved_session)]


async def get_current_user(session: CurrentSession) -> User:
    """The *effective* user: privileged roles are capped on password-only sessions."""
    return session.user


CurrentUser = Annotated[User, Depends(get_current_user)]


def require_role(required: Role) -> Callable[[User], Awaitable[User]]:
    async def _dep(user: CurrentUser) -> User:
        if not user.role.satisfies(required):
            raise HTTPException(status.HTTP_403_FORBIDDEN, f"requires {required.value}")
        return user

    return _dep


RequireViewer = Annotated[User, Depends(require_role(Role.VIEWER))]
RequireOperator = Annotated[User, Depends(require_role(Role.OPERATOR))]
RequireAdmin = Annotated[User, Depends(require_role(Role.ADMIN))]


def domain_error_status(exc: DomainError) -> int:
    mapping: dict[type[DomainError], int] = {
        AuthenticationError: status.HTTP_401_UNAUTHORIZED,
        PermissionDenied: status.HTTP_403_FORBIDDEN,
        EntityNotFound: status.HTTP_404_NOT_FOUND,
        PlateAlreadyExists: status.HTTP_409_CONFLICT,
        ProtectedAdminError: status.HTTP_409_CONFLICT,
        RateLimited: status.HTTP_429_TOO_MANY_REQUESTS,
    }
    for exc_type, code in mapping.items():
        if isinstance(exc, exc_type):
            return code
    return status.HTTP_400_BAD_REQUEST

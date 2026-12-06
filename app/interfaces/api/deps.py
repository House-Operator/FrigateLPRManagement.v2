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

SESSION_UID = "uid"
SESSION_MUST_CHANGE = "must_change"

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


async def get_current_user(
    request: Request, container: Annotated[Container, Depends(get_container)]
) -> User:
    uid = request.session.get(SESSION_UID)
    if not uid:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "not authenticated")
    user = await container.auth.load_user(int(uid))
    if user is None or not user.is_active:
        request.session.clear()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "session invalid")
    if user.must_change_password and request.url.path not in _MUST_CHANGE_ALLOWED:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "password change required")
    return user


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

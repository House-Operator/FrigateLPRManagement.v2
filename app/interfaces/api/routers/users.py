"""Users router — admin only; protected-admin invariant enforced in the service."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.container import Container
from app.interfaces.api.deps import RequireAdmin, get_container
from app.interfaces.api.schemas import UserCreate, UserOut, UserUpdate

router = APIRouter(prefix="/users", tags=["users"])


@router.get("", response_model=list[UserOut])
async def list_users(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> list[UserOut]:
    users = await container.users.list(user)
    return [UserOut.model_validate(u) for u in users]


@router.post("", response_model=UserOut, status_code=201)
async def create_user(
    body: UserCreate,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> UserOut:
    created = await container.users.create(
        user, email=body.email, password=body.password, role=body.role
    )
    return UserOut.model_validate(created)


@router.put("/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    body: UserUpdate,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> UserOut:
    updated = await container.users.update(user, user_id, role=body.role, is_active=body.is_active)
    return UserOut.model_validate(updated)


@router.delete("/{user_id}", status_code=204)
async def delete_user(
    user_id: int,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> None:
    await container.users.delete(user, user_id)

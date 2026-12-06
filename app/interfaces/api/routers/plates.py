"""Plates router — viewer read / operator write; non-admins scoped to own plates."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query

from app.container import Container
from app.domain.models.plate import PlateUpdate
from app.interfaces.api.deps import RequireOperator, RequireViewer, get_container
from app.interfaces.api.schemas import Page, PlateCreate, PlateOut, PlatePatch

router = APIRouter(prefix="/plates", tags=["plates"])


@router.get("", response_model=Page[PlateOut])
async def list_plates(
    user: RequireViewer,
    container: Annotated[Container, Depends(get_container)],
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> Page[PlateOut]:
    items = await container.plates.list(user, limit=limit, offset=offset)
    total = await container.plates.count(user)
    return Page(
        items=[PlateOut.model_validate(p) for p in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post("", response_model=PlateOut, status_code=201)
async def create_plate(
    user: RequireOperator,
    body: PlateCreate,
    container: Annotated[Container, Depends(get_container)],
) -> PlateOut:
    plate = await container.plates.create(
        user,
        plate_number=body.plate_number,
        owner_name=body.owner_name,
        apartment=body.apartment,
        building=body.building,
        enabled=body.enabled,
        allowed_labels=tuple(body.allowed_labels),
        user_owner_id=body.user_owner_id,
    )
    return PlateOut.model_validate(plate)


@router.get("/{plate_id}", response_model=PlateOut)
async def get_plate(
    plate_id: int,
    user: RequireViewer,
    container: Annotated[Container, Depends(get_container)],
) -> PlateOut:
    return PlateOut.model_validate(await container.plates.get(user, plate_id))


@router.put("/{plate_id}", response_model=PlateOut)
async def update_plate(
    plate_id: int,
    body: PlatePatch,
    user: RequireOperator,
    container: Annotated[Container, Depends(get_container)],
) -> PlateOut:
    update = PlateUpdate(**body.model_dump(exclude_unset=True))
    plate = await container.plates.update(user, plate_id, update)
    return PlateOut.model_validate(plate)


@router.delete("/{plate_id}", status_code=204)
async def delete_plate(
    plate_id: int,
    user: RequireOperator,
    container: Annotated[Container, Depends(get_container)],
) -> None:
    await container.plates.delete(user, plate_id)

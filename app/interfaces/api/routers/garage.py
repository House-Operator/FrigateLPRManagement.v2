"""Garage router — open/close (operator, min-interval debounce), status, activity."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status

from app.container import Container
from app.domain.values.enums import AuditAction
from app.interfaces.api.deps import RequireOperator, RequireViewer, get_container
from app.interfaces.api.schemas import GarageActionOut, GarageStatusOut

router = APIRouter(prefix="/garage", tags=["garage"])


async def _debounce(container: Container, action: str) -> None:
    ok = await container.rate_limiter.min_interval(
        f"garage:{action}", container.settings.rate_limit_garage_min_interval_s
    )
    if not ok:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "garage command too frequent")


@router.post("/open", response_model=GarageActionOut)
async def open_garage(
    user: RequireOperator, container: Annotated[Container, Depends(get_container)]
) -> GarageActionOut:
    await _debounce(container, "open")
    assert container.garage is not None
    result = await container.garage.manual_open(cooldown_key="manual", actor_id=user.id)
    return GarageActionOut(status=result.status.value, detail=result.detail)


@router.post("/close", response_model=GarageActionOut)
async def close_garage(
    user: RequireOperator, container: Annotated[Container, Depends(get_container)]
) -> GarageActionOut:
    await _debounce(container, "close")
    assert container.garage is not None
    result = await container.garage.manual_close(actor_id=user.id)
    return GarageActionOut(status=result.status.value, detail=result.detail)


@router.get("/status", response_model=GarageStatusOut)
async def garage_status(
    user: RequireViewer, container: Annotated[Container, Depends(get_container)]
) -> GarageStatusOut:
    assert container.garage is not None
    s = await container.garage.get_status()
    return GarageStatusOut(
        configured=s.configured,
        connected=s.connected,
        state=s.state.value,
        position=s.position,
        device_name=s.device_name,
    )


@router.get("/activity")
async def garage_activity(
    user: RequireViewer, container: Annotated[Container, Depends(get_container)]
) -> list[dict[str, object]]:
    async with container.uow_factory() as uow:
        rows = await uow.audit.list_all(actions=AuditAction.garage_actions(), limit=50)
    return [
        {
            "id": r.id,
            "action": r.action.value,
            "plate_number": r.plate_number,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]

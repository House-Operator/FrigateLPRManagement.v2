"""Recognitions router — list/detail/snapshot (owner-scoped), delete (admin)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response

from app.container import Container
from app.interfaces.api.deps import RequireAdmin, RequireViewer, get_container
from app.interfaces.api.schemas import Page, RecognitionOut

router = APIRouter(prefix="/recognitions", tags=["recognitions"])


@router.get("", response_model=Page[RecognitionOut])
async def list_recognitions(
    user: RequireViewer,
    container: Annotated[Container, Depends(get_container)],
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> Page[RecognitionOut]:
    items = await container.recognitions.list(user, limit=limit, offset=offset)
    total = await container.recognitions.count(user)
    return Page(
        items=[RecognitionOut.model_validate(r) for r in items],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get("/{recognition_id}", response_model=RecognitionOut)
async def get_recognition(
    recognition_id: int,
    user: RequireViewer,
    container: Annotated[Container, Depends(get_container)],
) -> RecognitionOut:
    return RecognitionOut.model_validate(await container.recognitions.get(user, recognition_id))


@router.get("/{recognition_id}/snapshot")
async def get_snapshot(
    recognition_id: int,
    user: RequireViewer,
    container: Annotated[Container, Depends(get_container)],
) -> Response:
    data, mime = await container.recognitions.snapshot_bytes(user, recognition_id)
    return Response(content=data, media_type=mime)


@router.delete("")
async def clear_recognitions(
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> dict[str, int]:
    """Admin: delete the whole history (rows + snapshot files)."""
    return {"deleted": await container.recognitions.delete_all(user)}


@router.delete("/{recognition_id}", status_code=204)
async def delete_recognition(
    recognition_id: int,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> None:
    await container.recognitions.delete(user, recognition_id)

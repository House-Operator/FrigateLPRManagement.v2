"""Plates router — viewer read / operator write; non-admins scoped to own plates."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status

from app.container import Container
from app.domain.models.plate import PlateUpdate
from app.domain.values.plate_transfer import MAX_IMPORT_BYTES, FrigateSyncReport
from app.interfaces.api.deps import RequireAdmin, RequireOperator, RequireViewer, get_container
from app.interfaces.api.schemas import (
    FrigateSyncOut,
    ImportReportOut,
    Page,
    PlateCreate,
    PlateImportOut,
    PlateOut,
    PlatePatch,
)

router = APIRouter(prefix="/plates", tags=["plates"])


def _sync_out(report: FrigateSyncReport) -> FrigateSyncOut:
    imp = report.imported
    return FrigateSyncOut(
        status=report.status.value,
        detail=report.detail,
        summary=report.summary(),
        imported=(
            ImportReportOut(
                created=imp.created,
                updated=imp.updated,
                unchanged=imp.unchanged,
                duplicates_merged=imp.duplicates_merged,
            )
            if imp
            else None
        ),
        exported=report.exported,
        already_in_frigate=report.already_in_frigate,
        skipped_entries=list(report.skipped_entries),
        unlabeled=report.unlabeled,
        restarted=report.restarted,
    )


async def _read_capped_body(request: Request) -> bytes:
    """Read the request body, refusing anything over the import size cap."""
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_IMPORT_BYTES:
        raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "file too large")
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_IMPORT_BYTES:
            raise HTTPException(status.HTTP_413_REQUEST_ENTITY_TOO_LARGE, "file too large")
        chunks.append(chunk)
    return b"".join(chunks)


# NOTE: the fixed-path routes below must be declared before ``/{plate_id}``.
@router.get("/export")
async def export_plates(
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> Response:
    """Download every plate (with labels) as a JSON document."""
    document = await container.plate_transfer.export_document(user)
    return Response(
        content=document.model_dump_json(indent=2),
        media_type="application/json",
        headers={"Content-Disposition": 'attachment; filename="plates.json"'},
    )


@router.post("/import", response_model=PlateImportOut)
async def import_plates(
    request: Request,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
    overwrite: bool = Query(False, description="Replace fields of plates that already exist"),
    sync_frigate: bool = Query(
        True, description="Afterwards reconcile (deduplicate) with Frigate's known_plates"
    ),
) -> PlateImportOut:
    """Import a plates JSON document (request body). Validated; all-or-nothing."""
    raw = await _read_capped_body(request)
    result = await container.frigate_sync.import_json(
        user, raw, overwrite=overwrite, sync_frigate=sync_frigate
    )
    r = result.report
    return PlateImportOut(
        created=r.created,
        updated=r.updated,
        unchanged=r.unchanged,
        duplicates_merged=r.duplicates_merged,
        frigate=_sync_out(result.frigate) if result.frigate else None,
    )


@router.post("/frigate/sync", response_model=FrigateSyncOut)
async def sync_with_frigate(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> FrigateSyncOut:
    return _sync_out(await container.frigate_sync.sync(actor_id=user.id))


@router.post("/frigate/import", response_model=FrigateSyncOut)
async def import_from_frigate(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> FrigateSyncOut:
    return _sync_out(await container.frigate_sync.import_from_frigate(actor_id=user.id))


@router.post("/frigate/export", response_model=FrigateSyncOut)
async def export_to_frigate(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> FrigateSyncOut:
    return _sync_out(await container.frigate_sync.export_to_frigate(actor_id=user.id))


@router.post("/frigate/restart", response_model=FrigateSyncOut)
async def restart_frigate(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> FrigateSyncOut:
    """Restart Frigate now — e.g. after plates were saved with the restart option off."""
    return _sync_out(await container.frigate_sync.restart_frigate(actor_id=user.id))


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

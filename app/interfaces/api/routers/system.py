"""System router — liveness, readiness (checks deps), status, Prometheus metrics."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Annotated

from fastapi import APIRouter, Depends, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import text

from app.container import Container
from app.core.observability import REGISTRY
from app.interfaces.api.deps import get_container

router = APIRouter(tags=["system"])


def _app_version() -> str:
    try:
        return version("frigate-lpr-management")
    except PackageNotFoundError:  # pragma: no cover - installed in the image
        return "unknown"


@router.get("/health/live")
async def live() -> Response:
    return Response(status_code=200)


@router.get("/health/ready")
async def ready(container: Annotated[Container, Depends(get_container)]) -> Response:
    checks: dict[str, bool] = {}

    try:
        async with container.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        checks["db"] = True
    except Exception:
        checks["db"] = False

    try:
        await container.redis.ping()
        checks["redis"] = True
    except (RedisError, OSError):
        checks["redis"] = False

    # Web-only pods (enable_ingest=False, the k8s "split" web tier) never connect
    # the ESPHome cover or spawn the MQTT consumer, so those checks can never pass
    # there — gate them on enable_ingest or web pods would 503 forever once MQTT is
    # configured in the DB, emptying the Service's endpoints.
    if container.enable_ingest:
        if container.cover is not None and container.cover.is_configured:
            snap = await container.cover.get_snapshot()
            checks["esphome"] = snap.connected
        else:
            checks["esphome"] = True  # not configured yet => not a readiness failure

        checks["mqtt"] = not container.config.mqtt.enabled or (
            container.mqtt_ingest is not None and container.mqtt_ingest.is_connected()
        )

    healthy = all(checks.values())
    return Response(
        content=str(checks),
        status_code=200 if healthy else 503,
        media_type="text/plain",
    )


@router.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@router.get("/health/status")
async def status(container: Annotated[Container, Depends(get_container)]) -> JSONResponse:
    """Public operational status: overall + per-component.

    A component is 'ok', 'error', or 'disabled' (not configured / not managed by
    this workload). The app is operational when no component is in 'error'.
    Returns 200 when operational, 503 otherwise, with the JSON body either way
    so uptime monitors get both a status code and detail.
    """
    components = await container.health_status()
    operational = not any(v == "error" for v in components.values())
    return JSONResponse(
        status_code=200 if operational else 503,
        content={
            "operational": operational,
            "version": _app_version(),
            "components": components,
        },
    )

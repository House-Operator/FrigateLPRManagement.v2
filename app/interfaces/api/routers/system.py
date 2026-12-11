"""System router — liveness, readiness (checks deps), status, Prometheus metrics."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.exceptions import RedisError
from sqlalchemy import text

from app.container import Container
from app.core.observability import REGISTRY, get_logger
from app.interfaces.api.deps import get_container

_log = get_logger("system")
router = APIRouter(tags=["system"])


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

    # Bodyless: the detail (which dependency is down) is for operators via logs/metrics,
    # not for anonymous callers. Probes only need the status code.
    return Response(status_code=200 if all(checks.values()) else 503)


@router.get("/metrics")
async def metrics(
    request: Request, container: Annotated[Container, Depends(get_container)]
) -> Response:
    """Prometheus metrics. Requires ``Authorization: Bearer <METRICS_TOKEN>``; with no
    token configured the endpoint does not exist (404) outside dev."""
    settings = container.settings
    token = settings.metrics_token
    if token:
        supplied = request.headers.get("authorization", "")
        expected = f"Bearer {token}"
        if not hmac.compare_digest(supplied.encode(), expected.encode()):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "invalid metrics token")
    elif not settings.is_dev:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    try:  # datastore/dependency statistics; a failure here must never break the scrape
        await container.refresh_infra_metrics()
    except Exception as exc:
        _log.warning("infra_metrics_refresh_failed", error=str(exc))
    return Response(generate_latest(REGISTRY), media_type=CONTENT_TYPE_LATEST)


@router.get("/health/status")
async def health_status(container: Annotated[Container, Depends(get_container)]) -> JSONResponse:
    """Public up/down for uptime monitors: 200 when operational, 503 otherwise.

    Deliberately minimal — no version, no per-component detail (that would map the
    deployment for an anonymous caller). Signed-in admins see component status on the
    dashboard.
    """
    components = await container.health_status()
    operational = not any(v == "error" for v in components.values())
    return JSONResponse(
        status_code=200 if operational else 503, content={"operational": operational}
    )

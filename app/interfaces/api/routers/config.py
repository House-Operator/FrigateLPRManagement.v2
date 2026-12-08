"""Config router — admin; hot-reloads the live singletons. Secrets write-only."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends

from app.container import Container
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.values.tuning import CameraFilter
from app.interfaces.api.deps import RequireAdmin, get_container
from app.interfaces.api.schemas import (
    ConnectionTestOut,
    EsphomeConfigIn,
    EsphomeConfigOut,
    FrigateConfigIn,
    FrigateConfigOut,
    MqttConfigIn,
    MqttConfigOut,
)

router = APIRouter(prefix="/config", tags=["config"])


@router.get("/mqtt", response_model=MqttConfigOut)
async def get_mqtt(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> MqttConfigOut:
    async with container.uow_factory() as uow:
        c = await uow.config.get_mqtt()
    return MqttConfigOut(
        enabled=c.enabled,
        host=c.host,
        port=c.port,
        username=c.username,
        password_configured=c.password_configured,
        client_id=c.client_id,
        tls_enabled=c.tls_enabled,
    )


@router.put("/mqtt", response_model=MqttConfigOut)
async def put_mqtt(
    body: MqttConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> MqttConfigOut:
    new_config = MqttConfig(
        enabled=body.enabled,
        host=body.host,
        port=body.port,
        username=body.username,
        password=body.password,
        client_id=body.client_id,
        tls_enabled=body.tls_enabled,
        tls_ca_cert=body.tls_ca_cert,
        tls_insecure=body.tls_insecure,
    )
    await container.validate_mqtt_config(new_config)  # blocked target -> 400, not saved
    async with container.uow_factory() as uow:
        await uow.config.set_mqtt(new_config)
    await container.reload_mqtt()
    return await get_mqtt(user, container)


@router.post("/mqtt/test", response_model=ConnectionTestOut)
async def test_mqtt_connection(
    body: MqttConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> ConnectionTestOut:
    # Blank password => test with the stored one (write-only field).
    password = body.password
    if password is None:
        async with container.uow_factory() as uow:
            password = (await uow.config.get_mqtt()).password
    result = await container.test_mqtt_connection(
        MqttConfig(
            enabled=body.enabled,
            host=body.host,
            port=body.port,
            username=body.username,
            password=password,
            client_id=body.client_id,
            tls_enabled=body.tls_enabled,
            tls_ca_cert=body.tls_ca_cert,
            tls_insecure=body.tls_insecure,
        )
    )
    return ConnectionTestOut(ok=result.ok, detail=result.detail)


def _frigate_from(body: FrigateConfigIn) -> FrigateConfig:
    return FrigateConfig(
        recognition_topic=body.recognition_topic,
        frigate_base_url=body.frigate_base_url,
        cameras=tuple(CameraFilter(name=cam.name, min_score=cam.min_score) for cam in body.cameras),
        global_min_score=body.global_min_score,
        auto_sync_enabled=body.auto_sync_enabled,
        auto_sync_direction=body.auto_sync_direction,
        auto_sync_interval_minutes=body.auto_sync_interval_minutes,
        push_on_plate_change=body.push_on_plate_change,
        restart_after_change=body.restart_after_change,
    )


@router.get("/frigate", response_model=FrigateConfigOut)
async def get_frigate(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> FrigateConfigOut:
    async with container.uow_factory() as uow:
        c = await uow.config.get_frigate()
    return FrigateConfigOut(
        recognition_topic=c.recognition_topic,
        frigate_base_url=c.frigate_base_url,
        cameras=[{"name": cam.name, "min_score": cam.min_score} for cam in c.cameras],
        global_min_score=c.global_min_score,
        auto_sync_enabled=c.auto_sync_enabled,
        auto_sync_direction=c.auto_sync_direction,
        auto_sync_interval_minutes=c.auto_sync_interval_minutes,
        push_on_plate_change=c.push_on_plate_change,
        restart_after_change=c.restart_after_change,
    )


@router.put("/frigate", response_model=FrigateConfigOut)
async def put_frigate(
    body: FrigateConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> FrigateConfigOut:
    new_config = _frigate_from(body)
    await container.validate_frigate_config(new_config)  # raises ConfigError -> 400, not saved
    async with container.uow_factory() as uow:
        await uow.config.set_frigate(new_config)
    await container.reload_frigate()
    return await get_frigate(user, container)


@router.post("/frigate/test", response_model=ConnectionTestOut)
async def test_frigate_connection(
    body: FrigateConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> ConnectionTestOut:
    result = await container.test_frigate_connection(_frigate_from(body))
    return ConnectionTestOut(ok=result.ok, detail=result.detail)


@router.get("/esphome", response_model=EsphomeConfigOut)
async def get_esphome(
    user: RequireAdmin, container: Annotated[Container, Depends(get_container)]
) -> EsphomeConfigOut:
    async with container.uow_factory() as uow:
        c = await uow.config.get_esphome()
    return EsphomeConfigOut(
        host=c.host,
        port=c.port,
        api_key_configured=c.api_key_configured,
        device_name=c.device_name,
        cover_entity_key=c.cover_entity_key,
    )


@router.put("/esphome", response_model=EsphomeConfigOut)
async def put_esphome(
    body: EsphomeConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> EsphomeConfigOut:
    new_config = EsphomeConfig(
        host=body.host,
        port=body.port,
        api_key=body.api_key,
        device_name=body.device_name,
        cover_entity_key=body.cover_entity_key,
    )
    await container.validate_esphome_config(new_config)  # blocked target -> 400, not saved
    async with container.uow_factory() as uow:
        await uow.config.set_esphome(new_config)
    await container.reload_esphome()
    return await get_esphome(user, container)


@router.post("/esphome/test", response_model=ConnectionTestOut)
async def test_esphome_connection(
    body: EsphomeConfigIn,
    user: RequireAdmin,
    container: Annotated[Container, Depends(get_container)],
) -> ConnectionTestOut:
    # Blank api_key => test with the stored one (write-only field).
    api_key = body.api_key
    if api_key is None:
        async with container.uow_factory() as uow:
            api_key = (await uow.config.get_esphome()).api_key
    result = await container.test_esphome_connection(
        EsphomeConfig(
            host=body.host,
            port=body.port,
            api_key=api_key,
            device_name=body.device_name,
            cover_entity_key=body.cover_entity_key,
        )
    )
    return ConnectionTestOut(ok=result.ok, detail=result.detail)

"""Integration-config repository. (De)crypts secrets via the SecretBox; secrets
are preserved when an incoming config omits them (write-only semantics)."""

from __future__ import annotations

import json

from sqlalchemy.ext.asyncio import AsyncSession

from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.ports.security import SecretBoxPort
from app.domain.values.enums import SyncDirection
from app.domain.values.tuning import CameraFilter
from app.infrastructure.db.orm import EsphomeConfigORM, FrigateConfigORM, MqttConfigORM


class SqlAlchemyConfigRepo:
    def __init__(self, session: AsyncSession, secret_box: SecretBoxPort) -> None:
        self._s = session
        self._box = secret_box

    async def _mqtt_row(self) -> MqttConfigORM:
        row = await self._s.get(MqttConfigORM, 1)
        if row is None:
            row = MqttConfigORM(id=1)
            self._s.add(row)
            await self._s.flush()
        return row

    async def _frigate_row(self) -> FrigateConfigORM:
        row = await self._s.get(FrigateConfigORM, 1)
        if row is None:
            row = FrigateConfigORM(id=1)
            self._s.add(row)
            await self._s.flush()
        return row

    async def _esphome_row(self) -> EsphomeConfigORM:
        row = await self._s.get(EsphomeConfigORM, 1)
        if row is None:
            row = EsphomeConfigORM(id=1)
            self._s.add(row)
            await self._s.flush()
        return row

    # -- MQTT ---------------------------------------------------------------
    async def get_mqtt(self) -> MqttConfig:
        row = await self._mqtt_row()
        password = self._box.decrypt(row.password_encrypted) if row.password_encrypted else None
        return MqttConfig(
            enabled=row.enabled,
            host=row.host,
            port=row.port,
            username=row.username,
            password=password,
            client_id=row.client_id,
            tls_enabled=row.tls_enabled,
            tls_ca_cert=row.tls_ca_cert,
            tls_insecure=row.tls_insecure,
        )

    async def set_mqtt(self, config: MqttConfig) -> None:
        row = await self._mqtt_row()
        row.enabled = config.enabled
        row.host = config.host
        row.port = config.port
        row.username = config.username
        row.client_id = config.client_id
        row.tls_enabled = config.tls_enabled
        row.tls_ca_cert = config.tls_ca_cert
        row.tls_insecure = config.tls_insecure
        if config.password is not None:  # write-only: preserve when omitted
            row.password_encrypted = self._box.encrypt(config.password)
        await self._s.flush()

    # -- Frigate ------------------------------------------------------------
    async def get_frigate(self) -> FrigateConfig:
        row = await self._frigate_row()
        cameras = tuple(
            CameraFilter(name=c["name"], min_score=float(c.get("min_score", 0.0)))
            for c in json.loads(row.cameras or "[]")
        )
        return FrigateConfig(
            recognition_topic=row.recognition_topic,
            frigate_base_url=row.frigate_base_url,
            cameras=cameras,
            global_min_score=row.global_min_score,
            auto_sync_enabled=row.auto_sync_enabled,
            auto_sync_direction=SyncDirection(row.auto_sync_direction),
            auto_sync_interval_minutes=row.auto_sync_interval_minutes,
            push_on_plate_change=row.push_on_plate_change,
            restart_after_change=row.restart_after_change,
        )

    async def set_frigate(self, config: FrigateConfig) -> None:
        row = await self._frigate_row()
        row.recognition_topic = config.recognition_topic
        row.frigate_base_url = config.frigate_base_url
        row.cameras = json.dumps(
            [{"name": c.name, "min_score": c.min_score} for c in config.cameras]
        )
        row.global_min_score = config.global_min_score
        row.auto_sync_enabled = config.auto_sync_enabled
        row.auto_sync_direction = config.auto_sync_direction.value
        row.auto_sync_interval_minutes = config.auto_sync_interval_minutes
        row.push_on_plate_change = config.push_on_plate_change
        row.restart_after_change = config.restart_after_change
        await self._s.flush()

    # -- ESPHome ------------------------------------------------------------
    async def get_esphome(self) -> EsphomeConfig:
        row = await self._esphome_row()
        api_key = self._box.decrypt(row.api_key_encrypted) if row.api_key_encrypted else None
        return EsphomeConfig(
            host=row.host,
            port=row.port,
            api_key=api_key,
            device_name=row.device_name,
            cover_entity_key=row.cover_entity_key,
        )

    async def set_esphome(self, config: EsphomeConfig) -> None:
        row = await self._esphome_row()
        row.host = config.host
        row.port = config.port
        row.device_name = config.device_name
        row.cover_entity_key = config.cover_entity_key
        if config.api_key is None:
            pass  # None = preserve existing value (field not touched)
        elif config.api_key == "":
            row.api_key_encrypted = None  # empty string = explicit clear
        else:
            row.api_key_encrypted = self._box.encrypt(config.api_key)
        await self._s.flush()

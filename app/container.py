"""Composition root — builds the object graph ONCE with explicit lifetimes.

Singletons (the one GarageController owning the door, caches, MQTT, supervisor,
Redis pool, scheduler) live here; request/event-scoped work goes through the
UoW factory. No module-global mutable state (v1 C7). UI/API handlers receive
collaborators from ``app.state.container``, never by importing infrastructure.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Coroutine
from dataclasses import dataclass
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.core import infra_metrics
from app.core.encryption import FernetSecretBox
from app.core.observability import get_logger, plate_metrics
from app.core.settings import Settings
from app.domain.models.config import EsphomeConfig, FrigateConfig, MqttConfig
from app.domain.services.auth import AuthService
from app.domain.services.frigate_auto_sync import FrigateAutoSync
from app.domain.services.frigate_sync_service import FrigateSyncService
from app.domain.services.garage_controller import GarageController
from app.domain.services.ingest import IngestRecognition
from app.domain.services.login_throttle import LoginThrottle
from app.domain.services.outbox_processor import OutboxProcessor
from app.domain.services.outcome import RecognitionOutcomeSink
from app.domain.services.passkey_service import PasskeyService
from app.domain.services.plate_resolver import PlateResolver
from app.domain.services.plate_service import PlateService
from app.domain.services.plate_transfer_service import PlateTransferService
from app.domain.services.recognition_recorder import RecognitionRecorder
from app.domain.services.recognition_service import RecognitionService
from app.domain.services.retention import RetentionService
from app.domain.services.session_service import SessionService
from app.domain.services.snapshot_maintenance import SnapshotMaintenanceService
from app.domain.services.user_service import UserService
from app.domain.values.plate_transfer import SyncStatus
from app.domain.values.results import ConfigError
from app.domain.values.tuning import EventFilterPolicy, GarageTuning
from app.infrastructure.clock import SystemClock
from app.infrastructure.connectivity import (
    ConnectionTestResult,
    test_esphome,
    test_frigate,
    test_mqtt,
)
from app.infrastructure.db.engine import build_engine, build_session_factory
from app.infrastructure.db.uow import SqlAlchemyUnitOfWorkFactory
from app.infrastructure.esphome.cover import EsphomeCover
from app.infrastructure.frigate.known_plates import FrigateKnownPlatesClient
from app.infrastructure.frigate.snapshot import FrigateSnapshotProvider, MqttSnapshotCache
from app.infrastructure.mqtt.ingest import MqttIngest
from app.infrastructure.netguard import ensure_outbound_allowed
from app.infrastructure.redis.cache import RedisPlateCache
from app.infrastructure.redis.client import build_redis
from app.infrastructure.redis.cooldown import RedisCooldown
from app.infrastructure.redis.ratelimit import RedisRateLimiter
from app.infrastructure.redis.sessions import RedisSessionStore
from app.infrastructure.storage.filesystem import FilesystemSnapshotStorage
from app.infrastructure.tasks.supervisor import TaskSupervisor

_log = get_logger("container")


@dataclass
class _ConfigState:
    """Live, in-memory view of the DB-stored integration config (refreshed on reload)."""

    mqtt: MqttConfig
    frigate: FrigateConfig
    esphome: EsphomeConfig


class Container:
    def __init__(self, settings: Settings, *, enable_ingest: bool = True) -> None:
        self.settings = settings
        self._enable_ingest = enable_ingest
        self._stop = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

        # --- primitives / singletons --------------------------------------
        self.clock = SystemClock()
        self.secret_box = FernetSecretBox(settings.encryption_key_list())
        self.engine = build_engine(settings)
        self.session_factory = build_session_factory(self.engine)
        self.uow_factory = SqlAlchemyUnitOfWorkFactory(self.session_factory, self.secret_box)
        self.redis = build_redis(settings)

        self.cache = RedisPlateCache(self.redis)
        self.cooldown = RedisCooldown(self.redis, fail_mode=settings.cooldown_fail_mode)
        self.rate_limiter = RedisRateLimiter(self.redis)
        self.storage = FilesystemSnapshotStorage(settings.snapshot_dir)
        self.snapshot_cache = MqttSnapshotCache(self.clock)

        plate_metrics.configure(settings.metrics_unregistered_plates_max)

        self.tuning = GarageTuning(
            open_position=settings.garage_open_position,
            stall_grace_s=settings.stall_grace_s,
            max_recovery_attempts=settings.max_recovery_attempts,
            monitor_timeout_s=settings.monitor_timeout_s,
            open_confirm_timeout_s=settings.open_confirm_timeout_s,
            cooldown_ttl_s=settings.cooldown_ttl_s,
            cooldown_fail_mode=settings.cooldown_fail_mode,
            reopen_on_idle_stall=settings.reopen_on_idle_stall,
            device_call_timeout_s=settings.device_call_timeout_s,
        )

        # Config state is populated in start() once the DB is reachable.
        self._config = _ConfigState(MqttConfig(), FrigateConfig(), EsphomeConfig())
        # Cache the Frigate HTTP health probe so the public /health/status endpoint
        # (unauthenticated) can't amplify traffic onto Frigate under load.
        self._frigate_health_cache: tuple[float, bool] | None = None
        self._infra_lock = asyncio.Lock()
        self._infra_refreshed_at = float("-inf")
        self._esphome_health_cache: tuple[float, bool] | None = None

        # --- device + services (built in start() after config load) -------
        self.cover: EsphomeCover | None = None
        self.garage: GarageController | None = None
        self.outbox_processor: OutboxProcessor | None = None
        self.mqtt_ingest: MqttIngest | None = None
        self.supervisor = TaskSupervisor(workers=4)
        self.scheduler = AsyncIOScheduler()

        self.snapshot_provider = FrigateSnapshotProvider(
            cache=self.snapshot_cache,
            base_url_source=lambda: self._config.frigate.frigate_base_url,
        )
        self.resolver = PlateResolver(cache=self.cache, uow_factory=self.uow_factory)
        self.recorder = RecognitionRecorder(
            uow_factory=self.uow_factory,
            snapshot_provider=self.snapshot_provider,
            storage=self.storage,
        )
        self.ingest = IngestRecognition(
            resolver=self.resolver,
            recorder=self.recorder,
            policy_source=self._event_filter_policy,
        )
        self.auth = AuthService(uow_factory=self.uow_factory)
        self.sessions = SessionService(
            store=RedisSessionStore(self.redis),
            uow_factory=self.uow_factory,
            ttl_s=settings.session_max_age_seconds,
            require_passkey_for_privileged=settings.require_passkey_for_privileged,
        )
        self.login_throttle = LoginThrottle(
            self.rate_limiter,
            per_account_ip_per_minute=settings.rate_limit_login_per_minute,
            per_ip_per_minute=settings.rate_limit_login_per_ip_per_minute,
            per_account_per_hour=settings.rate_limit_login_per_account_per_hour,
        )
        self.plates = PlateService(
            uow_factory=self.uow_factory,
            cache=self.cache,
            # late-bound: auto-sync is built after (it depends on plates transitively)
            on_change=lambda: self.frigate_auto_sync.notify_plate_changed(),  # noqa: PLW0108
        )
        self.plate_transfer = PlateTransferService(
            uow_factory=self.uow_factory, plates=self.plates, clock=self.clock
        )
        self.frigate_known_plates = FrigateKnownPlatesClient(
            base_url_source=lambda: self._config.frigate.frigate_base_url,
        )
        self.frigate_sync = FrigateSyncService(
            uow_factory=self.uow_factory,
            transfer=self.plate_transfer,
            frigate=self.frigate_known_plates,
        )
        self.frigate_auto_sync = FrigateAutoSync(
            uow_factory=self.uow_factory,
            sync=self.frigate_sync,
            clock=self.clock,
            debounce_s=settings.frigate_push_debounce_s,
        )
        self.users = UserService(uow_factory=self.uow_factory)
        self.recognitions = RecognitionService(uow_factory=self.uow_factory, storage=self.storage)
        self.retention = RetentionService(
            uow_factory=self.uow_factory,
            storage=self.storage,
            clock=self.clock,
            retention_days=settings.retention_days,
        )
        self.snapshot_maintenance = SnapshotMaintenanceService(
            uow_factory=self.uow_factory,
            storage=self.storage,
            clock=self.clock,
            max_usage_percent=settings.snapshot_max_usage_percent,
            target_usage_percent=settings.snapshot_target_usage_percent,
        )
        self.passkeys = PasskeyService(
            uow_factory=self.uow_factory,
            redis=self.redis,
            rp_id=settings.webauthn_rp_id,
            rp_name=settings.webauthn_rp_name,
            origin=settings.webauthn_origin,
        )

    # -- config accessors ---------------------------------------------------
    def _event_filter_policy(self) -> EventFilterPolicy:
        return EventFilterPolicy(
            cameras=self._config.frigate.cameras,
            global_min_score=self._config.frigate.global_min_score,
        )

    @property
    def config(self) -> _ConfigState:
        return self._config

    @property
    def enable_ingest(self) -> bool:
        """Whether this process runs the background workers (ingest/door/outbox/scheduler)."""
        return self._enable_ingest

    async def _load_config(self) -> None:
        async with self.uow_factory() as uow:
            self._config = _ConfigState(
                mqtt=await uow.config.get_mqtt(),
                frigate=await uow.config.get_frigate(),
                esphome=await uow.config.get_esphome(),
            )

    # -- lifecycle ----------------------------------------------------------
    async def start(self) -> None:
        await self._load_config()

        self.cover = EsphomeCover(
            self._config.esphome, call_timeout_s=self.settings.device_call_timeout_s
        )
        self.garage = GarageController(
            cover=self.cover,
            cooldown=self.cooldown,
            tuning=self.tuning,
            clock=self.clock,
            outcome_sink=RecognitionOutcomeSink(uow_factory=self.uow_factory),
            logger=_log,
        )
        self.outbox_processor = OutboxProcessor(uow_factory=self.uow_factory, garage=self.garage)
        self.mqtt_ingest = MqttIngest(
            mqtt_source=lambda: self._config.mqtt,
            frigate_source=lambda: self._config.frigate,
            ingest=self.ingest,
            supervisor=self.supervisor,
            snapshot_cache=self.snapshot_cache,
        )

        await self._bootstrap_admin()
        await self.plates.warm_cache()

        if self._enable_ingest:
            self.supervisor.start()
            await self.cover.connect()
            self._spawn(self.mqtt_ingest.run(self._stop), "mqtt-ingest")
            self._spawn(self.outbox_processor.run(self._stop), "outbox-processor")
            if self.settings.frigate_sync_on_startup:
                self._spawn(self._startup_frigate_sync(), "frigate-plate-sync")
            self._spawn(self._startup_snapshot_maintenance(), "snapshot-maintenance-startup")
            self._start_scheduler()
        _log.info("container_started", enable_ingest=self._enable_ingest)

    async def stop(self) -> None:
        self._stop.set()
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)
        for task in self._tasks:
            async with _Suppress():
                await asyncio.wait_for(task, timeout=15)
        await self.supervisor.drain()
        if self.garage is not None:
            await self.garage.aclose()
        await self.redis.aclose()
        await self.engine.dispose()
        _log.info("container_stopped")

    def _spawn(self, coro: Coroutine[Any, Any, None], name: str) -> None:
        task: asyncio.Task[None] = asyncio.create_task(coro, name=name)
        self._tasks.append(task)

    def _start_scheduler(self) -> None:
        self.scheduler.add_job(
            self._run_retention,
            CronTrigger.from_crontab(self.settings.retention_purge_cron),
            id="retention-purge",
            replace_existing=True,
        )
        self.scheduler.add_job(
            self._run_snapshot_capacity,
            IntervalTrigger(minutes=self.settings.snapshot_capacity_check_minutes),
            id="snapshot-capacity",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        # Checked every minute; the configured interval/direction is read from the DB each
        # time, so editing it in the UI needs no reschedule (and works in split topology).
        self.scheduler.add_job(
            self.frigate_auto_sync.tick,
            IntervalTrigger(minutes=1),
            id="frigate-auto-sync",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self.scheduler.start()

    async def _run_retention(self) -> None:
        try:
            await self.retention.purge()
        except Exception as exc:
            _log.error("retention_job_failed", exc_info=exc)
        await self._run_snapshot_reconcile()  # daily, right after the purge

    async def _run_snapshot_reconcile(self) -> None:
        """Heal DB <-> filesystem drift (rows without a file, files without a row)."""
        try:
            await self.snapshot_maintenance.reconcile()
        except Exception as exc:
            _log.error("snapshot_reconcile_failed", exc_info=exc)

    async def _run_snapshot_capacity(self) -> None:
        try:
            await self.snapshot_maintenance.enforce_capacity()
        except Exception as exc:
            _log.error("snapshot_capacity_job_failed", exc_info=exc)

    async def _startup_snapshot_maintenance(self) -> None:
        """Once shortly after boot: heal drift left by a replaced/wiped volume and enforce the
        limit right away instead of waiting for the first scheduled run."""
        with contextlib.suppress(TimeoutError):  # no stop signal within 30 s: go ahead
            await asyncio.wait_for(self._stop.wait(), timeout=30)
            return  # shutting down
        await self._run_snapshot_reconcile()
        await self._run_snapshot_capacity()

    async def _startup_frigate_sync(self) -> None:
        """Two-way plate sync at boot. Best-effort: Frigate may still be starting, so
        retry with backoff — but never block or fail the app if it stays unreachable."""
        for delay in (0, 5, 15, 45, 120):
            with contextlib.suppress(TimeoutError):  # no stop signal within `delay`: carry on
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
                return  # shutting down
            try:
                report = await self.frigate_sync.sync()
            except Exception as exc:  # never let sync take the app down
                _log.error("frigate_startup_sync_crashed", exc_info=exc)
                return
            if report.status is not SyncStatus.FAILED:
                _log.info("frigate_startup_sync", status=report.status, summary=report.summary())
                return
            _log.warning("frigate_startup_sync_retry", detail=report.detail)
        _log.error("frigate_startup_sync_gave_up")

    async def _bootstrap_admin(self) -> None:
        result = await self.auth.bootstrap_admin(
            self.settings.admin_email, self.settings.admin_password
        )
        if result and result.generated_password:
            _log.warning(
                "admin_bootstrap_password_generated",
                email=result.user.email,
                password=result.generated_password,
                note="Change this on first login. Shown once.",
            )

    # -- health checks (called by UI dashboard) ----------------------------
    async def health_status(self) -> dict[str, str]:
        """Return per-service status: 'ok' | 'error' | 'disabled'.

        esphome/mqtt/frigate are only managed by a workload that runs the
        ingest side (enable_ingest); on a web-only pod they report 'disabled'
        rather than a misleading 'error'.
        """
        from redis.exceptions import RedisError  # noqa: PLC0415
        from sqlalchemy import text  # noqa: PLC0415

        status: dict[str, str] = {}

        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
            status["db"] = "ok"
        except Exception:
            status["db"] = "error"

        try:
            await self.redis.ping()
            status["redis"] = "ok"
        except (RedisError, OSError):
            status["redis"] = "error"

        if not self._enable_ingest:
            status["esphome"] = status["mqtt"] = status["frigate"] = "disabled"
            return status

        status["esphome"] = await self._esphome_health()
        status["mqtt"] = self._mqtt_health()
        status["frigate"] = await self._frigate_health()
        return status

    async def _esphome_health(self) -> str:
        if self.cover is None or not self.cover.is_configured:
            return "disabled"
        # Cache like the Frigate probe: get_snapshot() may attempt a (slow,
        # outbound) reconnect when the device is down, and /health/status is
        # unauthenticated — so bound it to one probe per 15s under load.
        now = self.clock.now().timestamp()
        cache = self._esphome_health_cache
        if cache is not None and now - cache[0] < 15.0:
            ok = cache[1]
        else:
            ok = (await self.cover.get_snapshot()).connected
            self._esphome_health_cache = (now, ok)
        return "ok" if ok else "error"

    def _mqtt_health(self) -> str:
        if not self._config.mqtt.enabled:
            return "disabled"
        if self.mqtt_ingest is not None and self.mqtt_ingest.is_connected():
            return "ok"
        return "error"

    async def _frigate_health(self) -> str:
        if not self._config.frigate.frigate_base_url:
            return "disabled"
        now = self.clock.now().timestamp()
        cache = self._frigate_health_cache
        if cache is not None and now - cache[0] < 15.0:
            ok = cache[1]
        else:
            ok = (await test_frigate(self._config.frigate)).ok
            self._frigate_health_cache = (now, ok)
        return "ok" if ok else "error"

    # -- datastore statistics for /metrics ----------------------------------
    async def refresh_infra_metrics(self) -> None:
        """Refresh the cached PostgreSQL / Redis / dependency statistics (at most every
        ``infra_metrics.TTL_S``; concurrent scrapes share one refresh)."""
        async with self._infra_lock:
            now = time.monotonic()
            if now - self._infra_refreshed_at < infra_metrics.TTL_S:
                return
            snap = infra_metrics.InfraSnapshot()
            health = await self.health_status()
            snap.service_up = {k: int(v == "ok") for k, v in health.items() if v != "disabled"}
            snap.db = await self._collect_db_stats()
            snap.redis = await self._collect_redis_stats()
            infra_metrics.infra_collector.update(snap)
            self._infra_refreshed_at = time.monotonic()

    async def _collect_db_stats(self) -> infra_metrics.DbStats:
        from sqlalchemy import func, select, table, text  # noqa: PLC0415
        from sqlalchemy.pool import QueuePool  # noqa: PLC0415

        stats = infra_metrics.DbStats()
        try:
            async with self.engine.connect() as conn:
                t0 = time.perf_counter()
                await conn.execute(text("SELECT 1"))
                stats.ping_seconds = time.perf_counter() - t0
                stats.size_bytes = int(
                    (
                        await conn.execute(text("SELECT pg_database_size(current_database())"))
                    ).scalar_one()
                )
                stats.max_connections = int(
                    (await conn.execute(text("SHOW max_connections"))).scalar_one()
                )
                states = await conn.execute(
                    text(
                        "SELECT coalesce(state, 'other'), count(*) FROM pg_stat_activity "
                        "WHERE datname = current_database() GROUP BY 1"
                    )
                )
                stats.connections = {str(s): int(n) for s, n in states.all()}
                xact = (
                    await conn.execute(
                        text(
                            "SELECT xact_commit, xact_rollback, blks_hit, blks_read, deadlocks "
                            "FROM pg_stat_database WHERE datname = current_database()"
                        )
                    )
                ).one()
                stats.commits, stats.rollbacks, stats.blocks_hit, stats.blocks_read = (
                    int(xact[0]),
                    int(xact[1]),
                    int(xact[2]),
                    int(xact[3]),
                )
                stats.deadlocks = int(xact[4])
                for name in infra_metrics.DB_TABLES:
                    count = await conn.execute(select(func.count()).select_from(table(name)))
                    stats.rows[name] = int(count.scalar_one())
            stats.up = True
        except Exception as exc:
            _log.warning("infra_metrics_db_failed", error=str(exc))
            stats.up = False
        pool = self.engine.pool
        if isinstance(pool, QueuePool):
            stats.pool = {
                "size": pool.size(),
                "checked_out": pool.checkedout(),
                "overflow": max(pool.overflow(), 0),
            }
        return stats

    async def _collect_redis_stats(self) -> infra_metrics.RedisStats:
        stats = infra_metrics.RedisStats()
        try:
            t0 = time.perf_counter()
            await self.redis.ping()
            stats.ping_seconds = time.perf_counter() - t0
            info = await self.redis.info()
            stats.memory_used_bytes = int(info.get("used_memory", 0))
            stats.memory_max_bytes = int(info.get("maxmemory", 0))
            stats.connected_clients = int(info.get("connected_clients", 0))
            stats.uptime_seconds = int(info.get("uptime_in_seconds", 0))
            stats.commands_processed = int(info.get("total_commands_processed", 0))
            stats.keyspace_hits = int(info.get("keyspace_hits", 0))
            stats.keyspace_misses = int(info.get("keyspace_misses", 0))
            stats.evicted_keys = int(info.get("evicted_keys", 0))
            stats.expired_keys = int(info.get("expired_keys", 0))
            stats.keys = int(await self.redis.dbsize())
            stats.up = True
        except Exception as exc:
            _log.warning("infra_metrics_redis_failed", error=str(exc))
            stats.up = False
        return stats

    # -- integration connection tests (admin "Test connection") -------------
    async def _outbound_ok(self, target: str) -> None:
        await ensure_outbound_allowed(target, allow_loopback=self.settings.is_dev)

    async def validate_mqtt_config(self, config: MqttConfig) -> None:
        if config.host:
            await self._outbound_ok(config.host)

    async def validate_esphome_config(self, config: EsphomeConfig) -> None:
        if config.host:
            await self._outbound_ok(config.host)

    async def test_mqtt_connection(self, config: MqttConfig) -> ConnectionTestResult:
        try:
            await self.validate_mqtt_config(config)
        except ConfigError as exc:
            return ConnectionTestResult(False, str(exc))
        return await test_mqtt(config)

    async def test_esphome_connection(self, config: EsphomeConfig) -> ConnectionTestResult:
        try:
            await self.validate_esphome_config(config)
        except ConfigError as exc:
            return ConnectionTestResult(False, str(exc))
        return await test_esphome(config)

    async def test_frigate_connection(self, config: FrigateConfig) -> ConnectionTestResult:
        if config.frigate_base_url:
            try:
                await self._outbound_ok(config.frigate_base_url)
            except ConfigError as exc:
                return ConnectionTestResult(False, str(exc))
        return await test_frigate(config, check_config_access=True)

    async def validate_frigate_config(self, config: FrigateConfig) -> None:
        """Gate for saving Frigate settings: a configured URL must really work.

        An empty URL is allowed (Frigate integration/sync simply stays off); a
        non-empty one must be http(s) and pass the live connection + config-API
        check, otherwise the save is rejected with ``ConfigError``.
        """
        url = config.frigate_base_url
        if not url:
            return
        if not url.lower().startswith(("http://", "https://")):
            raise ConfigError("Frigate base URL must start with http:// or https://")
        result = await self.test_frigate_connection(config)
        if not result.ok:
            raise ConfigError(f"Frigate connection failed, settings not saved: {result.detail}")

    # -- reload hooks (called by admin config endpoints) --------------------
    async def reload_mqtt(self) -> None:
        await self._load_config()
        if self.mqtt_ingest is not None:
            self.mqtt_ingest.request_reload()

    async def reload_frigate(self) -> None:
        await self._load_config()
        self._frigate_health_cache = None  # re-probe the new URL, don't serve stale
        if self.mqtt_ingest is not None:
            self.mqtt_ingest.request_reload()

    async def reload_esphome(self) -> None:
        await self._load_config()
        self._esphome_health_cache = None
        if self.garage is not None:
            await self.garage.reload(self._config.esphome)


class _Suppress:
    """Async context manager that swallows task-wait errors during shutdown."""

    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return True

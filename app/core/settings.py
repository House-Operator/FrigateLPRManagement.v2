"""Application settings — secure by default, fail-fast validation.

Closes v1 findings C1 (forged-admin / default ``SECRET_KEY``) and C2 (default
admin password) structurally: no secret has a usable default, and a
``model_validator`` refuses to boot (crash-loop) when any secret is missing,
too weak, or equals a shipped placeholder — unless ``APP_ENV == "dev"``.
"""

from __future__ import annotations

import os
import re
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Substrings that mark a value as a shipped placeholder — never acceptable in prod.
_PLACEHOLDER_MARKERS = (
    "change_me",
    "change-me",
    "changeme",
    "dev-secret",
    "please",
    "example",
    "ozhe",
)
_MIN_SECRET_BYTES = 32
# Passwords that shipped in examples/defaults — never acceptable outside dev.
_WEAK_PASSWORDS = frozenset(
    {"lpr", "password", "postgres", "redis", "lpr-db-password", "lpr-redis-password"}
)


class Settings(BaseSettings):
    """Typed, validated application configuration (see ``.env.example``)."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        env_ignore_empty=True,
    )

    app_env: Literal["dev", "prod"] = "prod"

    # --- Secrets -----------------------------------------------------------
    secret_key: str = ""
    encryption_key: str = ""

    # --- Bootstrap admin ---------------------------------------------------
    admin_email: str = "admin@example.com"
    admin_password: str | None = None

    # --- Datastores --------------------------------------------------------
    database_url: str = "postgresql+asyncpg://lpr:lpr@localhost:5432/frigate_lpr"
    redis_url: str = "redis://localhost:6379/0"
    snapshot_dir: Path = Path("/data/snapshots")

    db_pool_size: int = 10
    db_max_overflow: int = 5
    redis_max_connections: int = 20
    redis_socket_timeout_s: float = 5.0

    # --- Sessions ----------------------------------------------------------
    session_max_age_seconds: int = 86_400
    cookie_secure: bool = True
    # Operator/admin actions (door control, settings, user mgmt) need a session that was
    # established with a passkey; password-only sessions are downgraded to viewer
    # (they can still reach the account page to enrol a passkey). Set false to disable.
    require_passkey_for_privileged: bool = True

    # --- Garage tuning (v1 module constants are now settings) --------------
    garage_open_position: int = 90
    stall_grace_s: float = 5.0
    max_recovery_attempts: int = 2
    monitor_timeout_s: float = 35.0
    open_confirm_timeout_s: float = 15.0
    cooldown_ttl_s: int = 30
    cooldown_fail_mode: Literal["closed", "open"] = "closed"
    reopen_on_idle_stall: bool = False
    device_call_timeout_s: float = 10.0

    # --- Rate limiting -----------------------------------------------------
    rate_limit_login_per_minute: int = 5  # per (account, client IP); hourly cap below
    rate_limit_login_per_ip_per_minute: int = 20  # per client IP, any account
    rate_limit_login_per_account_per_hour: int = 20  # per account, any IP (distributed guessing)
    rate_limit_passkey_begin_per_minute: int = 30  # per client IP
    rate_limit_garage_min_interval_s: float = 3.0

    # --- Retention ---------------------------------------------------------
    retention_days: int = 30
    retention_purge_cron: str = "15 3 * * *"
    # Disk-pressure cleanup of the snapshot volume: at >= MAX usage the OLDEST snapshots (file and
    # database row) are removed until usage is <= TARGET. The recognitions themselves are kept.
    snapshot_max_usage_percent: int = Field(default=80, ge=1, le=100)
    snapshot_target_usage_percent: int = Field(default=70, ge=1, le=99)
    snapshot_capacity_check_minutes: int = Field(default=5, ge=1, le=1440)

    # --- Web ---------------------------------------------------------------
    cors_origins: list[str] = Field(default_factory=list)
    host: str = "0.0.0.0"  # noqa: S104 - bound inside container network only
    port: int = 8000
    # Comma-separated IPs/CIDRs of the reverse proxy / gateway whose X-Forwarded-For is
    # trusted. Without it the rate limiter sees the proxy's address, not the client's.
    forwarded_allow_ips: str = "127.0.0.1"
    # Interactive API docs: default on in dev only.
    docs_enabled: bool | None = None
    # Prometheus /metrics requires this bearer token; unset => /metrics is 404 outside dev.
    metrics_token: str | None = None
    # How many distinct UNREGISTERED plates are kept as metric series (least-recently-seen are
    # evicted). 0 = do not export unregistered plate text at all.
    metrics_unregistered_plates_max: int = Field(default=500, ge=0, le=10_000)

    # When False, the web process serves UI/API only and spawns no background
    # workers (MQTT ingest, GarageController, outbox, retention scheduler). Used
    # by the Kubernetes "split" topology to run a scalable, stateless web tier
    # alongside a single-replica ingest workload. Default True = compose monolith.
    enable_ingest: bool = True

    # --- Frigate known_plates sync ------------------------------------------
    # On start-up (ingest workload only): import Frigate's lpr.known_plates into the
    # DB, then export DB plates missing from Frigate. Additive; never removes anything.
    frigate_sync_on_startup: bool = False  # opt-in
    # Seconds to wait after a plate is added/edited before pushing to Frigate, so a batch of
    # edits causes one export (and at most one Frigate restart). Whether to push at all, the
    # periodic sync and "restart Frigate" are runtime settings in the UI (Settings > Frigate).
    frigate_push_debounce_s: float = Field(20.0, ge=0.0, le=600.0)

    # --- WebAuthn (passkeys) ----------------------------------------------
    # rp_id must equal the hostname the app is served from (no port, no scheme).
    # Set to "localhost" for local dev; your domain for production.
    webauthn_rp_id: str = "localhost"
    webauthn_rp_name: str = "LPR Manager"
    # Full origin including scheme and port if non-standard.
    webauthn_origin: str = "http://localhost:8000"

    # ----------------------------------------------------------------------
    @field_validator("cors_origins", mode="before")
    @classmethod
    def _split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return [item.strip() for item in value.split(",") if item.strip()]
        return value

    @property
    def is_dev(self) -> bool:
        return self.app_env == "dev"

    @property
    def docs_are_enabled(self) -> bool:
        return self.is_dev if self.docs_enabled is None else self.docs_enabled

    def security_warnings(self) -> list[str]:
        """Non-fatal posture issues, logged once at start-up."""
        warnings: list[str] = []
        if not self.webauthn_origin.lower().startswith("https://") and not self.is_dev:
            warnings.append(
                "WEBAUTHN_ORIGIN is not https — passkeys (and so privileged access, when "
                "REQUIRE_PASSKEY_FOR_PRIVILEGED is on) will not work"
            )
        if self.webauthn_rp_id == "localhost" and not self.is_dev:
            warnings.append("WEBAUTHN_RP_ID is 'localhost' — set it to the served hostname")
        if urlsplit(self.redis_url).password in (None, ""):
            warnings.append("REDIS_URL has no password")
        if self.forwarded_allow_ips.strip() in ("", "127.0.0.1") and not self.is_dev:
            warnings.append(
                "FORWARDED_ALLOW_IPS is the default — behind a proxy/gateway, login rate "
                "limits will see the proxy's address instead of the client's"
            )
        return warnings

    @model_validator(mode="after")
    def _enforce_secure_defaults(self) -> Settings:
        problems: list[str] = []

        if not self._secret_strong(self.secret_key):
            problems.append(
                "SECRET_KEY must be set to a strong, non-placeholder value "
                f"(>= {_MIN_SECRET_BYTES} bytes of entropy)."
            )

        if not self._encryption_keys_valid(self.encryption_key):
            problems.append(
                "ENCRYPTION_KEY must be one or more comma-separated Fernet keys "
                "(generate with cryptography.fernet.Fernet.generate_key())."
            )

        if self.admin_password is not None and self._is_placeholder(self.admin_password):
            problems.append("ADMIN_PASSWORD must not be a shipped placeholder value.")

        problems.extend(self._datastore_credential_problems())

        if self.cookie_secure is False and not self.is_dev:
            problems.append("COOKIE_SECURE must be true outside dev (cookies over TLS only).")

        if problems and not self.is_dev:
            raise ValueError(
                "Refusing to start with insecure configuration:\n  - "
                + "\n  - ".join(problems)
                + "\nSet APP_ENV=dev only for local development."
            )
        return self

    @model_validator(mode="after")
    def _check_snapshot_thresholds(self) -> Settings:
        if self.snapshot_target_usage_percent >= self.snapshot_max_usage_percent:
            raise ValueError(
                "SNAPSHOT_TARGET_USAGE_PERCENT must be lower than SNAPSHOT_MAX_USAGE_PERCENT "
                "(the gap is the hysteresis that stops the cleanup running on every check)."
            )
        return self

    # --- validation helpers -----------------------------------------------
    def _datastore_credential_problems(self) -> list[str]:
        """Prod must not boot against a passwordless / placeholder / shipped-default DB."""
        problems: list[str] = []
        db_password = urlsplit(self.database_url).password or ""
        if not db_password or self._is_placeholder(db_password) or db_password in _WEAK_PASSWORDS:
            problems.append("DATABASE_URL must carry a strong, non-placeholder database password.")
        redis_password = urlsplit(self.redis_url).password
        if redis_password and (
            self._is_placeholder(redis_password) or redis_password in _WEAK_PASSWORDS
        ):
            problems.append("REDIS_URL carries a placeholder/shipped-default password.")
        return problems

    @staticmethod
    def _is_placeholder(value: str) -> bool:
        low = value.lower()
        return any(marker in low for marker in _PLACEHOLDER_MARKERS)

    @classmethod
    def _secret_strong(cls, value: str) -> bool:
        if not value or len(value.encode()) < _MIN_SECRET_BYTES:
            return False
        return not cls._is_placeholder(value)

    def encryption_key_list(self) -> list[str]:
        return [k.strip() for k in self.encryption_key.split(",") if k.strip()]

    def _encryption_keys_valid(self, raw: str) -> bool:
        keys = [k.strip() for k in raw.split(",") if k.strip()]
        if not keys:
            return False
        for key in keys:
            if self._is_placeholder(key):
                return False
            try:
                Fernet(key.encode())
            except (ValueError, TypeError):
                return False
        return True

    @staticmethod
    def _valid_fernet(key: str) -> bool:
        return bool(re.fullmatch(r"[A-Za-z0-9_\-]{43}=", key))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return the process-wide settings singleton (cached).

    If ``SECRETS_DIR`` is set (e.g. a Kubernetes Secret mounted read-only), secret values are
    read from files in it, named after the setting (``SECRET_KEY``, ``DATABASE_URL`` …), so they
    never have to be injected as environment variables. Real env vars still take precedence.
    """
    secrets_dir = os.environ.get("SECRETS_DIR")
    return Settings(_secrets_dir=secrets_dir) if secrets_dir else Settings()

"""Unit tests for app.core.settings.Settings secure-by-default validation."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.settings import Settings

# A strong, non-placeholder secret (>= 32 bytes of entropy).
STRONG_SECRET = "x7Qw9_strongSecretValueWithPlentyOfEntropy_42"


def _fernet_key() -> str:
    return Fernet.generate_key().decode()


def _prod(**overrides: object) -> Settings:
    base: dict[str, object] = {
        "_env_file": None,
        "app_env": "prod",
        "secret_key": STRONG_SECRET,
        "encryption_key": _fernet_key(),
        "cookie_secure": True,
        "database_url": "postgresql+asyncpg://lpr:Zk3-unit-test-db-secret@db:5432/lpr",
        "redis_url": "redis://:Zk3-unit-test-redis-secret@redis:6379/0",
    }
    base.update(overrides)
    return Settings(**base)  # type: ignore[arg-type]


def test_valid_prod_config_ok() -> None:
    settings = _prod()
    assert settings.app_env == "prod"
    assert settings.cookie_secure is True
    assert len(settings.secret_key.encode()) >= 32


def test_prod_missing_secret_key_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(secret_key="")


def test_prod_short_secret_key_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(secret_key="short")


def test_prod_placeholder_secret_key_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(secret_key="change_me_change_me_change_me_change_me")


def test_prod_invalid_encryption_key_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(encryption_key="not-a-fernet-key")


def test_prod_cookie_insecure_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(cookie_secure=False)


def test_dev_relaxes_all_checks() -> None:
    settings = Settings(
        _env_file=None,
        app_env="dev",
        secret_key="weak",
        encryption_key="not-a-fernet-key",
        cookie_secure=False,
    )
    assert settings.app_env == "dev"
    assert settings.is_dev is True


def test_encryption_key_list_splits_csv() -> None:
    k1 = _fernet_key()
    k2 = _fernet_key()
    settings = _prod(encryption_key=f"{k1}, {k2}")
    assert settings.encryption_key_list() == [k1, k2]


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://lpr@db:5432/lpr",  # no password
        "postgresql+asyncpg://lpr:lpr@localhost:5432/frigate_lpr",  # shipped default
        "postgresql+asyncpg://lpr:lpr-db-password@db:5432/lpr",  # .env.example value
        "postgresql+asyncpg://lpr:CHANGE_ME_db@db:5432/lpr",  # placeholder
    ],
)
def test_prod_weak_database_credentials_raise(url: str) -> None:
    with pytest.raises(ValidationError):
        _prod(database_url=url)


def test_prod_placeholder_redis_password_raises() -> None:
    with pytest.raises(ValidationError):
        _prod(redis_url="redis://:lpr-redis-password@redis:6379/0")


def test_dev_skips_credential_checks() -> None:
    Settings(_env_file=None, app_env="dev")  # type: ignore[call-arg]


def test_security_warnings_flag_risky_posture() -> None:
    warned = " ".join(_prod(redis_url="redis://redis:6379/0").security_warnings())
    assert "REDIS_URL has no password" in warned
    assert "WEBAUTHN_ORIGIN is not https" in warned
    assert "FORWARDED_ALLOW_IPS" in warned
    clean = _prod(
        webauthn_origin="https://lpr.example.org",
        webauthn_rp_id="lpr.example.org",
        forwarded_allow_ips="10.0.0.0/8",
    )
    assert clean.security_warnings() == []


def test_docs_and_metrics_are_off_by_default_in_prod() -> None:
    s = _prod()
    assert s.docs_are_enabled is False and s.metrics_token is None
    assert _prod(docs_enabled=True).docs_are_enabled is True
    assert Settings(_env_file=None, app_env="dev").docs_are_enabled is True  # type: ignore[call-arg]

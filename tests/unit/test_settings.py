"""Unit tests for app.core.settings.Settings secure-by-default validation."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pydantic import ValidationError

from app.core.settings import Settings, get_settings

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


# -- secrets from a mounted directory (Kubernetes Secret / Docker secrets) ----
def _k8s_secret_dir(tmp_path: Path, files: dict[str, str]) -> Path:
    """Mimic a Kubernetes Secret volume: key -> ..data/key, ..data -> ..<timestamp>/."""
    mount = tmp_path / "secrets"
    real = mount / "..2026_12_08"
    real.mkdir(parents=True)
    for name, value in files.items():
        (real / name).write_text(value)
    (mount / "..data").symlink_to(real.name)
    for name in files:
        (mount / name).symlink_to(f"..data/{name}")
    return mount


def test_secrets_are_read_from_a_mounted_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = _k8s_secret_dir(
        tmp_path,
        {
            "SECRET_KEY": "k" * 48 + "\n",  # editors / kubeseal --raw leave a trailing newline
            "ENCRYPTION_KEY": "enc-key-value\n",
            "DATABASE_URL": "postgresql+asyncpg://lpr:s3cret-db-pw@db:5432/x\n",
            "REDIS_URL": "redis://:s3cret-redis-pw@redis:6379/0\n",
            "POSTGRES_PASSWORD": "ignored-extra-key\n",  # keys the app does not model are ignored
        },
    )
    monkeypatch.chdir(tmp_path)  # no stray .env
    for var in ("SECRET_KEY", "ENCRYPTION_KEY", "DATABASE_URL", "REDIS_URL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("SECRETS_DIR", str(mount))
    get_settings.cache_clear()
    try:
        s = get_settings()
    finally:
        get_settings.cache_clear()
    assert s.secret_key == "k" * 48
    assert s.encryption_key == "enc-key-value"
    assert s.database_url == "postgresql+asyncpg://lpr:s3cret-db-pw@db:5432/x"
    assert s.redis_url == "redis://:s3cret-redis-pw@redis:6379/0"


def test_environment_variables_override_mounted_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mount = _k8s_secret_dir(tmp_path, {"SECRET_KEY": "from-file"})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.setenv("SECRET_KEY", "from-env")
    monkeypatch.setenv("SECRETS_DIR", str(mount))
    get_settings.cache_clear()
    try:
        assert get_settings().secret_key == "from-env"
    finally:
        get_settings.cache_clear()


def test_without_secrets_dir_nothing_is_read_from_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("APP_ENV", "dev")
    monkeypatch.delenv("SECRETS_DIR", raising=False)
    monkeypatch.delenv("SECRET_KEY", raising=False)
    get_settings.cache_clear()
    try:
        assert get_settings().secret_key == ""
    finally:
        get_settings.cache_clear()

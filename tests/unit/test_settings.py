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

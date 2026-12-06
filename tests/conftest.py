"""Shared pytest fixtures. Unit tests use in-memory fakes (no I/O)."""

from __future__ import annotations

import os

import pytest
from tests.fakes import (
    FakeClock,
    FakeCooldown,
    FakeUnitOfWorkFactory,
)

from app.domain.values.tuning import GarageTuning


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def uow_factory() -> FakeUnitOfWorkFactory:
    return FakeUnitOfWorkFactory()


@pytest.fixture
def cooldown() -> FakeCooldown:
    return FakeCooldown()


@pytest.fixture
def tuning() -> GarageTuning:
    # Fast timings so controller tests don't sleep for real seconds.
    return GarageTuning(
        open_position=90,
        stall_grace_s=0.0,
        max_recovery_attempts=2,
        monitor_timeout_s=2.0,
        open_confirm_timeout_s=1.0,
        cooldown_ttl_s=30,
        cooldown_fail_mode="closed",
    )


def require_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if not url:
        pytest.skip("DATABASE_URL not set — integration/e2e test skipped")
    return url

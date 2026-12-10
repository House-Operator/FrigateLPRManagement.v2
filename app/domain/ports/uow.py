"""Unit-of-Work port: one transaction owning all repositories.

Route and ingest handlers never call commit/rollback themselves — they use the
UoW as an async context manager; it commits on clean exit, rolls back on error.
"""

from __future__ import annotations

from types import TracebackType
from typing import Protocol

from app.domain.ports.repositories import (
    AuditPort,
    ConfigRepoPort,
    OutboxPort,
    PasskeyRepoPort,
    PlateRepoPort,
    RecognitionRepoPort,
    UserRepoPort,
)


class UnitOfWork(Protocol):
    plates: PlateRepoPort
    recognitions: RecognitionRepoPort
    audit: AuditPort
    users: UserRepoPort
    config: ConfigRepoPort
    outbox: OutboxPort
    passkeys: PasskeyRepoPort

    async def __aenter__(self) -> UnitOfWork:
        raise NotImplementedError

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        raise NotImplementedError

    async def commit(self) -> None:
        raise NotImplementedError

    async def rollback(self) -> None:
        raise NotImplementedError


class UnitOfWorkFactory(Protocol):
    """Creates a fresh request/event-scoped Unit-of-Work."""

    def __call__(self) -> UnitOfWork:
        raise NotImplementedError

"""SQLAlchemy Unit-of-Work: one session owning all repositories.

Commits on clean exit, rolls back on error. Callers use it as an async context
manager and never touch commit/rollback directly.
"""

from __future__ import annotations

from types import TracebackType

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.ports.repositories import (
    AuditPort,
    ConfigRepoPort,
    OutboxPort,
    PasskeyRepoPort,
    PlateRepoPort,
    RecognitionRepoPort,
    UserRepoPort,
)
from app.domain.ports.security import SecretBoxPort
from app.infrastructure.db.repositories.audit import SqlAlchemyAuditRepo
from app.infrastructure.db.repositories.config import SqlAlchemyConfigRepo
from app.infrastructure.db.repositories.outbox import SqlAlchemyOutboxRepo
from app.infrastructure.db.repositories.passkey import SqlAlchemyPasskeyRepo
from app.infrastructure.db.repositories.plate import SqlAlchemyPlateRepo
from app.infrastructure.db.repositories.recognition import SqlAlchemyRecognitionRepo
from app.infrastructure.db.repositories.user import SqlAlchemyUserRepo


class SqlAlchemyUnitOfWork:
    plates: PlateRepoPort
    recognitions: RecognitionRepoPort
    audit: AuditPort
    users: UserRepoPort
    config: ConfigRepoPort
    outbox: OutboxPort
    passkeys: PasskeyRepoPort

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        secret_box: SecretBoxPort,
    ) -> None:
        self._session_factory = session_factory
        self._box = secret_box
        self._session: AsyncSession | None = None

    async def __aenter__(self) -> SqlAlchemyUnitOfWork:
        session = self._session_factory()
        self._session = session
        self.plates = SqlAlchemyPlateRepo(session)
        self.recognitions = SqlAlchemyRecognitionRepo(session)
        self.audit = SqlAlchemyAuditRepo(session)
        self.users = SqlAlchemyUserRepo(session)
        self.config = SqlAlchemyConfigRepo(session, self._box)
        self.outbox = SqlAlchemyOutboxRepo(session)
        self.passkeys = SqlAlchemyPasskeyRepo(session)
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        assert self._session is not None
        try:
            if exc is not None:
                await self._session.rollback()
            else:
                await self._session.commit()
        finally:
            await self._session.close()
            self._session = None

    async def commit(self) -> None:
        assert self._session is not None
        await self._session.commit()

    async def rollback(self) -> None:
        assert self._session is not None
        await self._session.rollback()


class SqlAlchemyUnitOfWorkFactory:
    """Callable that yields a fresh request/event-scoped Unit-of-Work."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        secret_box: SecretBoxPort,
    ) -> None:
        self._session_factory = session_factory
        self._box = secret_box

    def __call__(self) -> SqlAlchemyUnitOfWork:
        return SqlAlchemyUnitOfWork(self._session_factory, self._box)

"""SessionService — server-side sessions for both the API and the NiceGUI UI."""

from __future__ import annotations

from app.domain.models.user import User
from app.domain.policies.session import effective_user
from app.domain.ports.sessions import SessionStorePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.session import AuthMethod, ResolvedSession


class SessionService:
    def __init__(
        self,
        *,
        store: SessionStorePort,
        uow_factory: UnitOfWorkFactory,
        ttl_s: int,
        require_passkey_for_privileged: bool,
    ) -> None:
        self._store = store
        self._uow_factory = uow_factory
        self._ttl = ttl_s
        self._require_passkey = require_passkey_for_privileged

    async def start(
        self, user: User, method: AuthMethod, *, replace_session_id: str | None = None
    ) -> str:
        """Issue a NEW session id (never reuse one — prevents fixation); revoke the old one."""
        if replace_session_id:
            await self._store.revoke(replace_session_id)
        return await self._store.create(user.id, method, self._ttl)

    async def resolve(self, session_id: str | None) -> ResolvedSession | None:
        """Live session -> effective user, or None (unknown/expired/revoked/deactivated)."""
        if not session_id:
            return None
        data = await self._store.get(session_id)
        if data is None:
            return None
        async with self._uow_factory() as uow:
            user = await uow.users.get(data.user_id)  # live role/active state every request
        if user is None or not user.is_active:
            await self._store.revoke(session_id)
            return None
        effective, restricted = effective_user(
            user, data.method, require_passkey_for_privileged=self._require_passkey
        )
        return ResolvedSession(user=effective, method=data.method, restricted=restricted)

    async def end(self, session_id: str | None) -> None:
        if session_id:
            await self._store.revoke(session_id)

    async def end_all(self, user_id: int) -> None:
        """Revoke every session of a user (password change, deactivation, …)."""
        await self._store.revoke_all_for_user(user_id)

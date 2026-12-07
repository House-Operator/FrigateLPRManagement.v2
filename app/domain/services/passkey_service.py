"""PasskeyService — WebAuthn registration and authentication.

Challenges are stored in Redis with a 5-minute TTL.
Credentials are persisted in the DB via the UoW.

Registration flow:
  1. begin_registration(user_id) → options JSON (send to browser)
  2. complete_registration(user_id, response_json, device_name) → Passkey

Authentication flow:
  1. begin_authentication() → options JSON + session_key (send to browser)
  2. complete_authentication(session_key, response_json) → User
"""

from __future__ import annotations

import base64
import json
import secrets

from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.domain.models.audit import NewAuditLog
from app.domain.models.passkey import NewPasskey, Passkey
from app.domain.models.user import User
from app.domain.ports.cache import ChallengeStorePort
from app.domain.ports.uow import UnitOfWorkFactory
from app.domain.values.enums import AuditAction
from app.domain.values.results import AuthenticationError

_REG_TTL = 300  # 5 minutes
_AUTH_TTL = 300


def _reg_key(user_id: int) -> str:
    return f"passkey:reg:{user_id}"


def _auth_key(session_key: str) -> str:
    return f"passkey:auth:{session_key}"


class PasskeyService:
    def __init__(
        self,
        *,
        uow_factory: UnitOfWorkFactory,
        redis: ChallengeStorePort,
        rp_id: str,
        rp_name: str,
        origin: str,
    ) -> None:
        self._uow_factory = uow_factory
        self._redis = redis
        self._rp_id = rp_id
        self._rp_name = rp_name
        self._origin = origin

    # -- registration -------------------------------------------------------

    async def begin_registration(self, user: User) -> str:
        """Return JSON options to pass to navigator.credentials.create()."""
        async with self._uow_factory() as uow:
            existing = await uow.passkeys.list_for_user(user.id)

        exclude = [
            PublicKeyCredentialDescriptor(id=base64.urlsafe_b64decode(p.credential_id + "=="))
            for p in existing
        ]

        opts = generate_registration_options(
            rp_id=self._rp_id,
            rp_name=self._rp_name,
            user_id=str(user.id).encode(),
            user_name=user.email,
            user_display_name=user.email,
            exclude_credentials=exclude,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED,
                # REQUIRED: a passkey that skips PIN/biometric is possession-only; this one
                # unlocks a physical door, so insist on user verification.
                user_verification=UserVerificationRequirement.REQUIRED,
            ),
        )

        challenge = base64.urlsafe_b64encode(opts.challenge).decode().rstrip("=")
        await self._redis.setex(_reg_key(user.id), _REG_TTL, challenge)
        return options_to_json(opts)

    async def complete_registration(
        self, user: User, response_json: str, device_name: str = ""
    ) -> Passkey:
        raw = await self._redis.get(_reg_key(user.id))
        if raw is None:
            raise AuthenticationError("registration challenge expired or not started")
        await self._redis.delete(_reg_key(user.id))

        challenge_b64 = raw if isinstance(raw, str) else raw.decode()
        # Pad back to proper base64
        padding = (4 - len(challenge_b64) % 4) % 4
        challenge_bytes = base64.urlsafe_b64decode(challenge_b64 + "=" * padding)

        try:
            verification = verify_registration_response(
                credential=json.loads(response_json),
                expected_challenge=challenge_bytes,
                expected_rp_id=self._rp_id,
                expected_origin=self._origin,
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
            raise AuthenticationError("passkey registration could not be verified") from exc

        credential_id = base64.urlsafe_b64encode(verification.credential_id).decode().rstrip("=")
        public_key = (
            base64.urlsafe_b64encode(verification.credential_public_key).decode().rstrip("=")
        )

        new_key = NewPasskey(
            user_id=user.id,
            credential_id=credential_id,
            public_key=public_key,
            sign_count=verification.sign_count,
            device_name=device_name or "",
        )
        async with self._uow_factory() as uow:
            passkey = await uow.passkeys.create(new_key)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PASSKEY_REGISTERED,
                    actor_id=user.id,
                    notes=device_name or "",
                )
            )
        return passkey

    # -- authentication -----------------------------------------------------

    async def begin_authentication(self) -> tuple[str, str]:
        """Return (options_json, session_key). session_key must be echoed back in complete."""
        opts = generate_authentication_options(
            rp_id=self._rp_id,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        session_key = secrets.token_urlsafe(32)
        challenge = base64.urlsafe_b64encode(opts.challenge).decode().rstrip("=")
        await self._redis.setex(_auth_key(session_key), _AUTH_TTL, challenge)
        return options_to_json(opts), session_key

    async def complete_authentication(self, session_key: str, response_json: str) -> User:
        raw = await self._redis.get(_auth_key(session_key))
        if raw is None:
            raise AuthenticationError("authentication challenge expired or not started")
        await self._redis.delete(_auth_key(session_key))

        challenge_b64 = raw if isinstance(raw, str) else raw.decode()
        padding = (4 - len(challenge_b64) % 4) % 4
        challenge_bytes = base64.urlsafe_b64decode(challenge_b64 + "=" * padding)

        try:
            resp = json.loads(response_json)
        except ValueError as exc:
            raise AuthenticationError("malformed passkey response") from exc
        if not isinstance(resp, dict):
            raise AuthenticationError("malformed passkey response")
        # credential_id is base64url in the response
        raw_credential_id = resp.get("rawId") or resp.get("id", "")
        if not isinstance(raw_credential_id, str):
            raise AuthenticationError("malformed passkey response")
        # Normalise — strip padding
        credential_id_key = raw_credential_id.rstrip("=")

        async with self._uow_factory() as uow:
            passkey = await uow.passkeys.get_by_credential_id(credential_id_key)
            if passkey is None:
                raise AuthenticationError("passkey not found")

            user = await uow.users.get(passkey.user_id)
            if user is None or not user.is_active:
                raise AuthenticationError("user not found or inactive")

            padding = (4 - len(passkey.public_key) % 4) % 4
            public_key_bytes = base64.urlsafe_b64decode(passkey.public_key + "=" * padding)

            try:
                verification = verify_authentication_response(
                    credential=resp,
                    expected_challenge=challenge_bytes,
                    expected_rp_id=self._rp_id,
                    expected_origin=self._origin,
                    credential_public_key=public_key_bytes,
                    credential_current_sign_count=passkey.sign_count,
                    require_user_verification=True,
                )
            except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
                raise AuthenticationError("passkey authentication failed") from exc

            await uow.passkeys.update_sign_count(passkey.credential_id, verification.new_sign_count)
            await uow.audit.record(
                NewAuditLog(action=AuditAction.PASSKEY_LOGIN, actor_id=user.id, notes=user.email)
            )

        return user

    # -- management ---------------------------------------------------------

    async def list_passkeys(self, user: User) -> list[Passkey]:
        async with self._uow_factory() as uow:
            return await uow.passkeys.list_for_user(user.id)

    async def delete_passkey(self, user: User, passkey_id: int) -> None:
        async with self._uow_factory() as uow:
            keys = await uow.passkeys.list_for_user(user.id)
            target = next((k for k in keys if k.id == passkey_id), None)
            if target is None:
                raise AuthenticationError("passkey not found")
            await uow.passkeys.delete(passkey_id)
            await uow.audit.record(
                NewAuditLog(
                    action=AuditAction.PASSKEY_DELETED,
                    actor_id=user.id,
                    notes=target.device_name or target.credential_id[:16],
                )
            )

    async def has_passkey(self, user: User) -> bool:
        async with self._uow_factory() as uow:
            keys = await uow.passkeys.list_for_user(user.id)
        return len(keys) > 0

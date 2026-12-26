"""WebAuthn registration + login against a real DB, with a software authenticator.

The authenticator below builds genuine ``none``-attestation and assertion payloads (P-256 key,
COSE public key, signed authenticator data), so the real ``webauthn`` verification code runs —
nothing in the service is mocked.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import struct
from typing import Any

import cbor2
import fakeredis
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from tests.conftest import require_database_url
from tests.integration.test_repositories import real_stack

from app.domain.models.user import NewUser
from app.domain.services.passkey_service import PasskeyService
from app.domain.values.enums import Role
from app.domain.values.results import AuthenticationError

pytestmark = pytest.mark.integration

RP_ID = "localhost"
ORIGIN = "http://localhost:8000"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class SoftwareAuthenticator:
    """A minimal platform authenticator: P-256 key, user-verified, counts signatures."""

    def __init__(self) -> None:
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.credential_id = os.urandom(16)
        self.sign_count = 0

    def _client_data(self, kind: str, challenge: str, origin: str = ORIGIN) -> bytes:
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin}).encode()

    def register(self, options_json: str, origin: str = ORIGIN) -> str:
        options = json.loads(options_json)
        numbers = self.key.public_key().public_numbers()
        cose_key = cbor2.dumps(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )
        auth_data = (
            hashlib.sha256(RP_ID.encode()).digest()
            + bytes([0x45])  # UP | UV | AT
            + struct.pack(">I", self.sign_count)
            + bytes(16)  # AAGUID
            + struct.pack(">H", len(self.credential_id))
            + self.credential_id
            + cose_key
        )
        attestation = cbor2.dumps({"fmt": "none", "attStmt": {}, "authData": auth_data})
        client_data = self._client_data("webauthn.create", options["challenge"], origin)
        return json.dumps(
            {
                "id": _b64(self.credential_id),
                "rawId": _b64(self.credential_id),
                "type": "public-key",
                "response": {
                    "clientDataJSON": _b64(client_data),
                    "attestationObject": _b64(attestation),
                },
                "clientExtensionResults": {},
            }
        )

    def login(
        self, options_json: str, *, user_handle: bytes = b"1", bad_signature: bool = False
    ) -> str:
        options = json.loads(options_json)
        self.sign_count += 1
        auth_data = (
            hashlib.sha256(RP_ID.encode()).digest()
            + bytes([0x05])  # UP | UV
            + struct.pack(">I", self.sign_count)
        )
        client_data = self._client_data("webauthn.get", options["challenge"])
        signed = auth_data + hashlib.sha256(client_data).digest()
        signature = self.key.sign(signed, ec.ECDSA(hashes.SHA256()))
        if bad_signature:
            signature = signature[:-1] + bytes([signature[-1] ^ 0xFF])
        return json.dumps(
            {
                "id": _b64(self.credential_id),
                "rawId": _b64(self.credential_id),
                "type": "public-key",
                "response": {
                    "clientDataJSON": _b64(client_data),
                    "authenticatorData": _b64(auth_data),
                    "signature": _b64(signature),
                    "userHandle": _b64(user_handle),
                },
                "clientExtensionResults": {},
            }
        )


@pytest.fixture
async def challenges() -> Any:
    client = fakeredis.FakeAsyncRedis(decode_responses=True)
    yield client
    await client.aclose()


def _service(uow_factory: Any, challenges: Any) -> PasskeyService:
    return PasskeyService(
        uow_factory=uow_factory, redis=challenges, rp_id=RP_ID, rp_name="LPR", origin=ORIGIN
    )


async def _make_user(
    uow_factory: Any, email: str = "pk@example.com", *, active: bool = True
) -> Any:
    async with uow_factory() as uow:
        return await uow.users.create(
            NewUser(email=email, role=Role.ADMIN, hashed_password="x", is_active=active)
        )


async def test_register_login_and_manage_a_passkey(challenges: Any) -> None:
    async with real_stack(require_database_url()) as uow_factory:
        service = _service(uow_factory, challenges)
        user = await _make_user(uow_factory)
        device = SoftwareAuthenticator()

        result = await service.has_passkey(user)
        assert result is False
        options = await service.begin_registration(user)
        passkey = await service.complete_registration(user, device.register(options), "laptop")
        assert (passkey.device_name, passkey.user_id) == ("laptop", user.id)
        result = await service.has_passkey(user)
        assert result is True
        assert [p.id for p in await service.list_passkeys(user)] == [passkey.id]

        # The registration challenge is single-use.
        with pytest.raises(AuthenticationError, match="expired or not started"):
            await service.complete_registration(user, device.register(options))

        # A second registration excludes the already-enrolled credential.
        again = json.loads(await service.begin_registration(user))
        assert [c["id"] for c in again["excludeCredentials"]] == [_b64(device.credential_id)]

        login_options, session_key = await service.begin_authentication()
        logged_in = await service.complete_authentication(session_key, device.login(login_options))
        assert logged_in.id == user.id
        stored = (await service.list_passkeys(user))[0]
        assert stored.sign_count == device.sign_count  # counter advanced (clone detection)

        # Replaying the same challenge fails: it was consumed.
        with pytest.raises(AuthenticationError, match="expired or not started"):
            await service.complete_authentication(session_key, device.login(login_options))

        await service.delete_passkey(user, passkey.id)
        result = await service.has_passkey(user)
        assert result is False
        with pytest.raises(AuthenticationError, match="not found"):
            await service.delete_passkey(user, passkey.id)


async def test_registration_is_rejected_for_wrong_origin_or_garbage(challenges: Any) -> None:
    async with real_stack(require_database_url()) as uow_factory:
        service = _service(uow_factory, challenges)
        user = await _make_user(uow_factory)
        device = SoftwareAuthenticator()

        options = await service.begin_registration(user)
        with pytest.raises(AuthenticationError, match="could not be verified"):
            await service.complete_registration(user, device.register(options, "http://evil.test"))

        await service.begin_registration(user)  # arm a fresh challenge
        with pytest.raises(AuthenticationError, match="could not be verified"):
            await service.complete_registration(user, "not json")

        with pytest.raises(AuthenticationError, match="expired or not started"):
            await service.complete_registration(user, "{}")  # nothing begun


async def test_authentication_failures(challenges: Any) -> None:
    async with real_stack(require_database_url()) as uow_factory:
        service = _service(uow_factory, challenges)
        user = await _make_user(uow_factory)
        device = SoftwareAuthenticator()
        await service.complete_registration(
            user, device.register(await service.begin_registration(user))
        )

        with pytest.raises(AuthenticationError, match="expired or not started"):
            await service.complete_authentication("never-issued", "{}")

        _, key = await service.begin_authentication()
        with pytest.raises(AuthenticationError, match="malformed"):
            await service.complete_authentication(key, "not json")
        _, key = await service.begin_authentication()
        with pytest.raises(AuthenticationError, match="malformed"):
            await service.complete_authentication(key, "[1, 2]")
        _, key = await service.begin_authentication()
        with pytest.raises(AuthenticationError, match="malformed"):
            await service.complete_authentication(key, json.dumps({"rawId": 5}))

        options, key = await service.begin_authentication()
        stranger = SoftwareAuthenticator()
        with pytest.raises(AuthenticationError, match="passkey not found"):
            await service.complete_authentication(key, stranger.login(options))

        options, key = await service.begin_authentication()
        with pytest.raises(AuthenticationError, match="authentication failed"):
            await service.complete_authentication(key, device.login(options, bad_signature=True))

        # Deactivated accounts cannot sign in with an existing passkey.
        async with uow_factory() as uow:
            await uow.users.update(user.id, {"is_active": False})
        options, key = await service.begin_authentication()
        with pytest.raises(AuthenticationError, match="inactive"):
            await service.complete_authentication(key, device.login(options))

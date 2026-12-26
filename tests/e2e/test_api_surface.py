"""End-to-end coverage of the HTTP API surface against real Postgres + Redis.

Each test drives the real ASGI app (lifespan, container, DB, Redis) through its public
HTTP interface; only outbound network targets (Frigate/MQTT/ESPHome) are stubbed.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from httpx import AsyncClient, MockTransport, Request, Response
from tests.e2e.helpers import ADMIN_EMAIL, NEW_ADMIN_PASSWORD, client_for, login_and_rotate

from app.domain.values.frigate import FrigateEvent
from app.domain.values.plate_transfer import MAX_IMPORT_BYTES

pytestmark = pytest.mark.e2e

API = "/api/v1"


@asynccontextmanager
async def _admin(app: object) -> AsyncIterator[AsyncClient]:
    async with client_for(app) as client:
        await login_and_rotate(client)
        yield client


async def _create_user(admin: AsyncClient, email: str, role: str) -> dict[str, Any]:
    resp = await admin.post(
        f"{API}/users", json={"email": email, "password": "a-long-password-123", "role": role}
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


@asynccontextmanager
async def _login_as(app: object, email: str) -> AsyncIterator[AsyncClient]:
    async with client_for(app) as client:
        resp = await client.post(
            f"{API}/auth/login", json={"email": email, "password": "a-long-password-123"}
        )
        assert resp.status_code == 200, resp.text
        # A freshly created user must rotate the initial password before anything else.
        if resp.json()["must_change_password"]:
            done = await client.post(
                f"{API}/auth/change-password", json={"new_password": "a-long-password-124"}
            )
            assert done.status_code == 200, done.text
        yield client


# ----------------------------------------------------------------------------- users
async def test_user_management_lifecycle_and_role_gating(running_app: object) -> None:
    async with _admin(running_app) as admin:
        viewer = await _create_user(admin, "viewer@example.com", "viewer")
        operator = await _create_user(admin, "operator@example.com", "operator")
        assert viewer["role"] == "viewer"

        listing = (await admin.get(f"{API}/users")).json()
        assert {u["email"] for u in listing} >= {"viewer@example.com", "operator@example.com"}

        updated = await admin.put(f"{API}/users/{viewer['id']}", json={"role": "operator"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["role"] == "operator"

        deactivated = await admin.put(f"{API}/users/{viewer['id']}", json={"is_active": False})
        assert deactivated.json()["is_active"] is False
        denied = await client_for(running_app).post(
            f"{API}/auth/login",
            json={"email": "viewer@example.com", "password": "a-long-password-123"},
        )
        assert denied.status_code == 401  # inactive accounts cannot sign in

        resp = await admin.delete(f"{API}/users/{operator['id']}")
        assert resp.status_code == 204
        resp = await admin.put(f"{API}/users/999999", json={"role": "viewer"})
        assert resp.status_code == 404

        weak = await admin.post(
            f"{API}/users",
            json={"email": "weak@example.com", "password": "short", "role": "viewer"},
        )
        assert weak.status_code == 422


async def test_non_admin_roles_are_rejected_on_admin_endpoints(running_app: object) -> None:
    async with _admin(running_app) as admin:
        await _create_user(admin, "op@example.com", "operator")
    async with _login_as(running_app, "op@example.com") as op:
        resp = await op.get(f"{API}/users")
        assert resp.status_code == 403
        resp = await op.get(f"{API}/config/mqtt")
        assert resp.status_code == 403
        resp = await op.get(f"{API}/plates/export")
        assert resp.status_code == 403
        resp = await op.delete(f"{API}/recognitions")
        assert resp.status_code == 403
        assert (await op.get(f"{API}/plates")).status_code == 200  # operators can read


async def test_last_admin_cannot_be_demoted_or_deleted(running_app: object) -> None:
    async with _admin(running_app) as admin:
        me = (await admin.get(f"{API}/auth/me")).json()
        assert (
            await admin.put(f"{API}/users/{me['id']}", json={"role": "viewer"})
        ).status_code in (
            400,
            403,
            409,
        )
        resp = await admin.delete(f"{API}/users/{me['id']}")
        assert resp.status_code in (400, 403, 409)
        resp = await admin.get(f"{API}/auth/me")
        assert resp.json()["role"] == "admin"


# ---------------------------------------------------------------------------- plates
async def test_plate_update_delete_and_ownership_scoping(running_app: object) -> None:
    async with _admin(running_app) as admin:
        owner = await _create_user(admin, "owner@example.com", "operator")
        mine = (
            await admin.post(
                f"{API}/plates",
                json={
                    "plate_number": "CA 1111 AA",
                    "owner_name": "Owner",
                    "user_owner_id": owner["id"],
                },
            )
        ).json()
        theirs = (
            await admin.post(
                f"{API}/plates", json={"plate_number": "CA 2222 BB", "owner_name": "X"}
            )
        ).json()

        dup = await admin.post(f"{API}/plates", json={"plate_number": "ca1111aa"})
        assert dup.status_code == 409  # normalized duplicates are refused

        got = await admin.get(f"{API}/plates/{mine['id']}")
        assert got.json()["normalized_plate_number"] == "CA1111AA"
        resp = await admin.get(f"{API}/plates/424242")
        assert resp.status_code == 404

        patched = await admin.put(
            f"{API}/plates/{theirs['id']}",
            json={"owner_name": "Renamed", "apartment": "12", "allowed_labels": ["audi"]},
        )
        assert patched.status_code == 200, patched.text
        assert patched.json()["owner_name"] == "Renamed"
        assert patched.json()["allowed_labels"] == ["audi"]

    async with _login_as(running_app, "owner@example.com") as owner_client:
        page = (await owner_client.get(f"{API}/plates")).json()
        assert [p["id"] for p in page["items"]] == [mine["id"]]  # scoped to own plates
        resp = await owner_client.get(f"{API}/plates/{theirs['id']}")
        assert resp.status_code in (403, 404)
        assert (
            await owner_client.put(f"{API}/plates/{theirs['id']}", json={"owner_name": "hax"})
        ).status_code in (403, 404)
        resp = await owner_client.delete(f"{API}/plates/{theirs['id']}")
        assert resp.status_code in (403, 404)

    async with _admin_again(running_app) as admin:
        resp = await admin.delete(f"{API}/plates/{theirs['id']}")
        assert resp.status_code == 204
        resp = await admin.get(f"{API}/plates/{theirs['id']}")
        assert resp.status_code == 404


@asynccontextmanager
async def _admin_again(app: object) -> AsyncIterator[AsyncClient]:
    async with client_for(app) as client:
        resp = await client.post(
            f"{API}/auth/login",
            json={"email": ADMIN_EMAIL, "password": NEW_ADMIN_PASSWORD},
        )
        assert resp.status_code == 200, resp.text
        yield client


async def test_plate_export_and_import_roundtrip(running_app: object) -> None:
    async with _admin(running_app) as admin:
        await admin.post(
            f"{API}/plates",
            json={"plate_number": "B 1234 CD", "owner_name": "Ann", "allowed_labels": ["bmw"]},
        )
        exported = await admin.get(f"{API}/plates/export")
        assert exported.status_code == 200
        assert "attachment" in exported.headers["content-disposition"]
        document = exported.json()
        assert [p["plate_number"] for p in document["plates"]] == ["B 1234 CD"]

        document["plates"].append({"plate_number": "E 5555 FF", "owner_name": "New"})
        document["plates"][0]["owner_name"] = "Ann Updated"
        raw = json.dumps(document)
        keep = await admin.post(
            f"{API}/plates/import", content=raw, params={"sync_frigate": "false"}
        )
        assert keep.status_code == 200, keep.text
        assert (keep.json()["created"], keep.json()["unchanged"]) == (1, 1)

        overwrite = await admin.post(
            f"{API}/plates/import",
            content=raw,
            params={"overwrite": "true", "sync_frigate": "false"},
        )
        assert overwrite.json()["updated"] == 1

        bad = await admin.post(f"{API}/plates/import", content=b"{not json")
        assert bad.status_code in (400, 422)
        huge = await admin.post(f"{API}/plates/import", content=b" " * (MAX_IMPORT_BYTES + 1))
        assert huge.status_code == 413


async def test_frigate_sync_endpoints_without_frigate_are_skipped(running_app: object) -> None:
    async with _admin(running_app) as admin:
        for path in ("sync", "import", "export", "restart"):
            resp = await admin.post(f"{API}/plates/frigate/{path}")
            assert resp.status_code == 200, (path, resp.text)
            assert resp.json()["status"] == "skipped"


async def test_frigate_sync_endpoints_against_a_stub_frigate(running_app: object) -> None:
    frigate_yaml = "lpr:\n  known_plates:\n    Ann:\n      - CA1234AB\n"

    def fake(request: Request) -> Response:
        if request.url.path == "/api/config/raw":
            return Response(200, text=frigate_yaml)
        if request.url.path == "/api/config/save":
            return Response(200, json={"success": True})
        if request.url.path in ("/api/version", "/api/restart"):
            return Response(200, text="0.16.0")
        return Response(404)

    container = running_app.state.container  # type: ignore[attr-defined]
    container.frigate_known_plates._transport = MockTransport(fake)
    async with container.uow_factory() as uow:
        from app.domain.models.config import FrigateConfig  # noqa: PLC0415

        await uow.config.set_frigate(FrigateConfig(frigate_base_url="http://frigate.test:5000"))
    await container.reload_frigate()

    async with _admin(running_app) as admin:
        imported = await admin.post(f"{API}/plates/frigate/import")
        assert imported.status_code == 200, imported.text
        assert imported.json()["status"] == "ok"
        listing = (await admin.get(f"{API}/plates")).json()
        assert [p["plate_number"] for p in listing["items"]] == ["CA1234AB"]

        exported = await admin.post(f"{API}/plates/frigate/export")
        assert exported.json()["status"] == "ok"
        synced = await admin.post(f"{API}/plates/frigate/sync")
        assert synced.json()["status"] == "ok"
        resp = await admin.post(f"{API}/plates/frigate/restart")
        assert resp.json()["status"] == "ok"


# ---------------------------------------------------------------------------- config
async def test_mqtt_config_roundtrip_hides_secret_and_tests_connection(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _admin(running_app) as admin:
        initial = (await admin.get(f"{API}/config/mqtt")).json()
        assert initial["password_configured"] is False
        body = {
            "enabled": False,
            "host": "broker.example.com",
            "port": 8883,
            "username": "lpr",
            "password": "s3cret-pass",
            "client_id": "lpr-e2e",
            "tls_enabled": True,
            "tls_ca_cert": None,
            "tls_insecure": False,
        }
        saved = await admin.put(f"{API}/config/mqtt", json=body)
        assert saved.status_code == 200, saved.text
        out = saved.json()
        assert (out["host"], out["port"], out["password_configured"]) == (
            "broker.example.com",
            8883,
            True,
        )
        assert "s3cret-pass" not in saved.text  # secrets are write-only

        seen: dict[str, Any] = {}
        container = running_app.state.container  # type: ignore[attr-defined]

        async def fake_test(config: Any) -> Any:
            from app.infrastructure.connectivity import ConnectionTestResult  # noqa: PLC0415

            seen["password"] = config.password
            return ConnectionTestResult(True, "stub ok")

        monkeypatch.setattr(container, "test_mqtt_connection", fake_test)
        blank = {**body, "password": None}
        tested = await admin.post(f"{API}/config/mqtt/test", json=blank)
        assert tested.json() == {"ok": True, "detail": "stub ok"}
        assert seen["password"] == "s3cret-pass"  # a blank password falls back to the stored one

        blocked = await admin.put(f"{API}/config/mqtt", json={**body, "host": "169.254.169.254"})
        assert blocked.status_code == 400  # cloud-metadata address is never allowed


async def test_esphome_config_roundtrip_and_blocked_host(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with _admin(running_app) as admin:
        body = {
            "host": "garage.example.com",
            "port": 6053,
            "api_key": None,
            "device_name": "garage",
            "cover_entity_key": None,
        }
        saved = await admin.put(f"{API}/config/esphome", json=body)
        assert saved.status_code == 200, saved.text
        assert saved.json()["host"] == "garage.example.com"
        resp = await admin.get(f"{API}/config/esphome")
        assert resp.json()["api_key_configured"] is False

        container = running_app.state.container  # type: ignore[attr-defined]

        async def fake_test(config: Any) -> Any:
            from app.infrastructure.connectivity import ConnectionTestResult  # noqa: PLC0415

            return ConnectionTestResult(False, f"stub {config.host}")

        monkeypatch.setattr(container, "test_esphome_connection", fake_test)
        tested = await admin.post(f"{API}/config/esphome/test", json=body)
        assert tested.json() == {"ok": False, "detail": "stub garage.example.com"}

        assert (
            await admin.put(f"{API}/config/esphome", json={**body, "host": "169.254.169.254"})
        ).status_code == 400


async def test_frigate_config_requires_a_working_url_and_tests_connection(
    running_app: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fake(request: Request) -> Response:
        return Response(200, text="0.16.0")

    def stub_client(*args: Any, **kwargs: Any) -> AsyncClient:
        return AsyncClient(*args, transport=MockTransport(fake), **kwargs)

    async with _admin(running_app) as admin:
        bad_scheme = await admin.put(
            f"{API}/config/frigate", json={"frigate_base_url": "ftp://frigate"}
        )
        assert bad_scheme.status_code == 400

        # Only the connectivity probe talks to "Frigate"; the test's own client is untouched.
        monkeypatch.setattr("app.infrastructure.connectivity.httpx.AsyncClient", stub_client)
        ok = await admin.post(
            f"{API}/config/frigate/test", json={"frigate_base_url": "http://frigate.test:5000"}
        )
        assert ok.status_code == 200
        assert ok.json()["ok"] is True
        saved = await admin.put(
            f"{API}/config/frigate",
            json={
                "frigate_base_url": "http://frigate.test:5000",
                "cameras": [{"name": "gate", "min_score": 0.7}],
                "global_min_score": 0.5,
            },
        )
        assert saved.status_code == 200, saved.text
        assert saved.json()["cameras"] == [{"name": "gate", "min_score": 0.7}]


# ---------------------------------------------------------------- garage + recognitions
async def _ingest_recognition(app: object, plate: str, camera: str = "gate") -> None:
    container = app.state.container  # type: ignore[attr-defined]
    container.snapshot_cache.put(camera, b"\xff\xd8\xffjpeg-bytes")
    event = FrigateEvent.from_frigate_payload(
        {"type": "lpr", "plate": plate, "camera": camera, "id": f"ev-{plate}", "score": 0.95}
    )
    await container.ingest.handle(event)


async def test_garage_status_commands_and_activity(running_app: object) -> None:
    async with _admin(running_app) as admin:
        status = await admin.get(f"{API}/garage/status")
        assert status.status_code == 200, status.text
        assert status.json()["configured"] is False  # no ESPHome device in e2e

        opened = await admin.post(f"{API}/garage/open")
        assert opened.status_code == 200, opened.text
        assert opened.json()["status"] != "success"  # nothing to actuate
        again = await admin.post(f"{API}/garage/open")
        assert again.status_code == 429  # server-side debounce

        closed = await admin.post(f"{API}/garage/close")
        assert closed.status_code == 200, closed.text
        resp = await admin.post(f"{API}/garage/close")
        assert resp.status_code == 429

        activity = await admin.get(f"{API}/garage/activity")
        assert activity.status_code == 200
        assert isinstance(activity.json(), list)


async def test_recognition_history_snapshot_and_deletion(running_app: object) -> None:
    async with _admin(running_app) as admin:
        created = (
            await admin.post(
                f"{API}/plates", json={"plate_number": "CA 7777 XX", "owner_name": "R"}
            )
        ).json()
        assert created["enabled"] is True
        await _ingest_recognition(running_app, "CA7777XX")
        await _ingest_recognition(running_app, "ZZ9999ZZ")

        page = (await admin.get(f"{API}/recognitions", params={"limit": 10})).json()
        assert page["total"] == 2
        rec = next(r for r in page["items"] if r["plate_number"] == "CA7777XX")

        detail = await admin.get(f"{API}/recognitions/{rec['id']}")
        assert detail.status_code == 200
        snapshot = await admin.get(f"{API}/recognitions/{rec['id']}/snapshot")
        assert snapshot.status_code == 200
        assert snapshot.content.startswith(b"\xff\xd8\xff")
        resp = await admin.get(f"{API}/recognitions/999999")
        assert resp.status_code == 404

        resp = await admin.delete(f"{API}/recognitions/{rec['id']}")
        assert resp.status_code == 204
        resp = await admin.get(f"{API}/recognitions/{rec['id']}")
        assert resp.status_code == 404
        cleared = await admin.delete(f"{API}/recognitions")
        assert cleared.json() == {"deleted": 1}
        resp = await admin.get(f"{API}/recognitions")
        assert resp.json()["total"] == 0


async def test_recognitions_are_scoped_to_the_plate_owner(running_app: object) -> None:
    async with _admin(running_app) as admin:
        owner = await _create_user(admin, "scoped@example.com", "viewer")
        await admin.post(
            f"{API}/plates",
            json={"plate_number": "CA 3333 OO", "user_owner_id": owner["id"]},
        )
        await admin.post(f"{API}/plates", json={"plate_number": "CA 4444 PP"})
        await _ingest_recognition(running_app, "CA3333OO")
        await _ingest_recognition(running_app, "CA4444PP")
        all_ids = {r["id"]: r for r in (await admin.get(f"{API}/recognitions")).json()["items"]}
        foreign = next(i for i, r in all_ids.items() if r["plate_number"] == "CA4444PP")

    async with _login_as(running_app, "scoped@example.com") as viewer:
        mine = (await viewer.get(f"{API}/recognitions")).json()
        assert [r["plate_number"] for r in mine["items"]] == ["CA3333OO"]
        resp = await viewer.get(f"{API}/recognitions/{foreign}")
        assert resp.status_code in (403, 404)
        resp = await viewer.get(f"{API}/recognitions/{foreign}/snapshot")
        assert resp.status_code in (
            403,
            404,
        )

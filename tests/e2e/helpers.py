"""Shared constants and HTTP helpers for the e2e suite."""

from __future__ import annotations

from httpx import ASGITransport, AsyncClient

ADMIN_EMAIL = "e2e-admin@example.com"
ADMIN_PASSWORD = "e2e-smoke-pass-123"
NEW_ADMIN_PASSWORD = "e2e-rotated-pass-456"
BASE_URL = "http://testserver"


def client_for(app: object) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url=BASE_URL)


async def login(client: AsyncClient, password: str = ADMIN_PASSWORD) -> object:
    return await client.post(
        "/api/v1/auth/login", json={"email": ADMIN_EMAIL, "password": password}
    )


async def login_and_rotate(client: AsyncClient) -> None:
    """Login and clear the bootstrap must-change flag (so other endpoints open up)."""
    assert (await login(client)).status_code == 200  # type: ignore[attr-defined]
    done = await client.post(
        "/api/v1/auth/change-password", json={"new_password": NEW_ADMIN_PASSWORD}
    )
    assert done.status_code == 200, done.text

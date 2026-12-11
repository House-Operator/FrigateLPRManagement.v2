"""FastAPI application: lifespan builds the Container once, mounts the API and
the NiceGUI UI, and runs ingest + scheduler in-process (single-writer)."""

from __future__ import annotations

import contextlib
import mimetypes
from collections.abc import AsyncIterator
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from nicegui import app as nicegui_app, ui
from starlette.middleware.sessions import SessionMiddleware

from app.container import Container
from app.core.observability import configure_logging, get_logger
from app.core.security import derive_key
from app.core.settings import Settings, get_settings
from app.interfaces.api.metrics_middleware import HttpMetricsMiddleware
from app.interfaces.api.middleware import SecurityHeadersMiddleware, install_exception_handlers
from app.interfaces.api.router import api_router
from app.interfaces.ui.pages import register_pages
from app.interfaces.ui.session_routes import router as ui_session_router

_log = get_logger("main")

# python:*-slim images ship without /etc/mime.types; register font types so
# Starlette's FileResponse doesn't fall back to application/octet-stream, which
# browsers reject as a font when X-Content-Type-Options: nosniff is set.
mimetypes.add_type("font/woff2", ".woff2")
mimetypes.add_type("font/woff", ".woff")
mimetypes.add_type("font/ttf", ".ttf")
mimetypes.add_type("font/otf", ".otf")


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings: Settings = app.state.settings
    container = Container(settings, enable_ingest=settings.enable_ingest)
    await container.start()
    app.state.container = container
    try:
        yield
    finally:
        await container.stop()


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(debug=settings.is_dev)
    for warning in settings.security_warnings():
        _log.warning("insecure_configuration", detail=warning)

    docs_on = settings.docs_are_enabled
    app = FastAPI(
        title="FrigateLPRManagement v2",
        lifespan=lifespan,
        docs_url="/api/docs" if docs_on else None,
        redoc_url=None,
        openapi_url="/api/openapi.json" if docs_on else None,
    )
    app.state.settings = settings

    app.add_middleware(SecurityHeadersMiddleware)
    # Server-side session cookie — installed explicitly so it wraps BOTH the API
    # (request.session) and the NiceGUI UI. NiceGUI detects this and reuses it
    # rather than adding its own: one cookie for API and UI (UI login rotates it through
    # /auth/establish).
    app.add_middleware(
        SessionMiddleware,
        secret_key=derive_key(settings.secret_key, "api-session-cookie"),
        https_only=settings.cookie_secure,
        same_site="lax",
        max_age=settings.session_max_age_seconds,
    )
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "DELETE"],
            allow_headers=["*"],
        )

    install_exception_handlers(app)
    app.add_middleware(HttpMetricsMiddleware)  # outermost: sees every response, incl. errors
    app.include_router(api_router)
    app.include_router(ui_session_router)

    _static = Path(__file__).parent / "interfaces" / "ui" / "static"
    # Register icons with NiceGUI's own router so they're served at the right level.
    # /favicon.ico must be registered before ui.run_with so it beats NiceGUI's default.
    nicegui_app.add_static_file(
        local_file=_static / "favicon.ico",
        url_path="/favicon.ico",
        strict=False,
    )
    nicegui_app.add_static_files("/static", str(_static))

    register_pages()
    ui.run_with(
        app,
        storage_secret=derive_key(settings.secret_key, "nicegui-storage"),
        title="LPR Manager",
        dark=None,  # follow the visitor's OS/browser light/dark setting (prefers-color-scheme)
    )
    return app


app = create_app()


def run() -> None:
    settings = get_settings()
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.port,
        workers=1,  # single-writer: ingest + GarageController own the one door
        log_config=None,
        proxy_headers=True,
        forwarded_allow_ips=settings.forwarded_allow_ips,
    )


if __name__ == "__main__":
    run()

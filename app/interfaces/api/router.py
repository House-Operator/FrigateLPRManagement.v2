"""Aggregate API router mounted at /api/v1."""

from __future__ import annotations

from fastapi import APIRouter

from app.interfaces.api.routers import (
    auth,
    config,
    garage,
    plates,
    recognitions,
    system,
    users,
)

api_router = APIRouter()
api_router.include_router(system.router)

v1 = APIRouter(prefix="/api/v1")
v1.include_router(auth.router)
v1.include_router(plates.router)
v1.include_router(recognitions.router)
v1.include_router(garage.router)
v1.include_router(users.router)
v1.include_router(config.router)
api_router.include_router(v1)

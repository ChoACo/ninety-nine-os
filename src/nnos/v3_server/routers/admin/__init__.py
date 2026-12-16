"""Modular admin-hub router package."""

from __future__ import annotations

from fastapi import APIRouter

from nnos.v3_server.routers.admin import (
    apk_qr,
    diagnostics,
    notifications,
    system_ctrl,
    tokens,
)

router = APIRouter(tags=["admin-hub"])
router.include_router(diagnostics.router)
router.include_router(tokens.router)
router.include_router(system_ctrl.router)
router.include_router(notifications.router)
router.include_router(apk_qr.router)

__all__ = ["router"]

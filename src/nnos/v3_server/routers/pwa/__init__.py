"""Modular PWA v4 bridge router package."""

from __future__ import annotations

from fastapi import APIRouter

from nnos.v3_server.routers.pwa import (
    ai_learning,
    band,
    bunjang,
    consolidated,
    events,
    hub_ops,
    inventory,
    media,
    mission_control,
    pickup,
    rotation,
)

router = APIRouter(tags=["pwa-bridge"])
router.include_router(events.router)
router.include_router(mission_control.router)
router.include_router(inventory.router)
router.include_router(pickup.router)
router.include_router(consolidated.router)
router.include_router(band.router)
router.include_router(rotation.router)
router.include_router(bunjang.router)
router.include_router(media.router)
router.include_router(hub_ops.router)
router.include_router(ai_learning.router)

__all__ = ["router"]

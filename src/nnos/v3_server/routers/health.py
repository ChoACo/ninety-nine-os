"""Health, diagnostics, and store summary endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Request

from nnos.v3_server import __version__
from nnos.v3_server.job_queue import is_damine_lockout_window

KST = timezone(timedelta(hours=9))
router = APIRouter(tags=["health"])


@router.get("/api/health")
@router.get("/api/v3/health")
def get_health(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    bus = request.app.state.event_bus
    return {
        "ok": True,
        "version": __version__,
        "env": settings.env,
        "dry_run": settings.dry_run,
        "damine_lockout_active": is_damine_lockout_window(),
        "sse_subscribers": bus.subscriber_count,
        "server_time_kst": datetime.now(KST).isoformat(timespec="seconds"),
    }


@router.get("/api/v3/stores")
def get_stores(request: Request) -> dict[str, Any]:
    db_registry = request.app.state.db_registry
    return {
        "ok": True,
        "stores": db_registry.all_health(),
    }

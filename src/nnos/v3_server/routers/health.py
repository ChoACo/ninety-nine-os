"""Health, diagnostics, and store summary endpoints."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, Request

from nnos.v3_server import __version__
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.job_queue import is_damine_lockout_window
from nnos.v3_server.security import verify_any_token

KST = timezone(timedelta(hours=9))
router = APIRouter(tags=["health"])


@router.get("/health")
@router.get("/api/health")
@router.get("/api/v3/health")
async def get_health(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    bus = request.app.state.event_bus
    bridge = getattr(request.app.state, "daemon_bridge", None)
    daemon_attached = bool(bridge.is_attached) if bridge is not None else False
    daemon = getattr(bridge, "daemon", None) if bridge is not None else None
    runtimes = getattr(daemon, "_runtimes", None) if daemon is not None else None
    configured_stores = list(getattr(settings, "stores", {}).keys())
    if daemon_attached and isinstance(runtimes, dict):
        stores_ready = all(sid in runtimes for sid in configured_stores) and bool(configured_stores)
        damine_2100_ready = "damine" in runtimes
    else:
        stores_ready = bool(settings.dry_run and configured_stores)
        damine_2100_ready = bool(settings.dry_run and "damine" in configured_stores)
    cache_entries = get_hub_cache().warm_entry_count()
    return {
        "ok": True,
        "version": __version__,
        "env": settings.env,
        "dry_run": settings.dry_run,
        "daemon_attached": daemon_attached,
        "stores_ready": stores_ready,
        "cache_warmed": cache_entries > 0,
        "cache_entries": cache_entries,
        "damine_2100_ready": damine_2100_ready,
        "damine_lockout_active": is_damine_lockout_window(),
        "sse_subscribers": bus.subscriber_count,
        "server_time_kst": datetime.now(KST).isoformat(timespec="seconds"),
    }


@router.get("/api/v3/stores", dependencies=[Depends(verify_any_token)])
def get_stores(request: Request) -> dict[str, Any]:
    db_registry = request.app.state.db_registry
    return {
        "ok": True,
        "stores": db_registry.all_health(),
    }

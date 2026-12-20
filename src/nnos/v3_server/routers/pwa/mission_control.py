"""Store summary, mission-control, live-ops, clockwork & exceptions routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import (
    call_daemon,
    enrich_v3_live_ops,
    publish_cache_refresh,
    require_daemon,
)
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


@router.get("/api/stores/{store_id}/summary", dependencies=[Depends(verify_admin_token)])
def pwa_store_summary(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_store_summary, store_id))


@router.get(
    "/api/stores/{store_id}/mission-control",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_mission_control(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    if request.app.state.settings.env == "test":
        return dict(call_daemon(d.get_mission_control, store_id))
    return get_hub_cache().get_or_set_swr(
        "mc:" + store_id, 5.0, 300.0, lambda: dict(call_daemon(d.get_mission_control, store_id))
    )


@router.get("/api/stores/{store_id}/live-ops", dependencies=[Depends(verify_admin_token)])
def pwa_live_ops(
    store_id: str,
    request: Request,
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    d = require_daemon(request)
    if request.app.state.settings.env == "test":
        return enrich_v3_live_ops(
            request, store_id, dict(call_daemon(d.get_live_ops_status, store_id))
        )
    return get_hub_cache().get_or_set_swr_async(
        "live:" + store_id,
        5.0,
        300.0,
        lambda: enrich_v3_live_ops(
            request, store_id, dict(call_daemon(d.get_live_ops_status, store_id))
        ),
        fallback={
            "store_id": store_id,
            "status": "warming",
            "channels": {},
            "media_pipeline": {},
            "active_jobs": {},
            "live_feed": [],
        },
        force_refresh=refresh,
        on_refresh=lambda _value: publish_cache_refresh(
            request, store_id, "live_ops_refreshed"
        ),
    )


@router.get("/api/stores/{store_id}/clockwork", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork(
    store_id: str,
    request: Request,
    activity_limit: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_clockwork_status, store_id, activity_limit=activity_limit))


@router.post("/api/stores/{store_id}/clockwork/run", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_run(
    store_id: str,
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    gear_id = (body or {}).get("gear_id")
    fn = getattr(d, "trigger_gear_async", None) or d.trigger_gear
    res = dict(call_daemon(fn, store_id, gear_id=gear_id))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post("/api/stores/{store_id}/clockwork/pause", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_pause(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(call_daemon(d.set_clockwork_paused, store_id, paused=True))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post("/api/stores/{store_id}/clockwork/resume", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_resume(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(call_daemon(d.set_clockwork_paused, store_id, paused=False))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.get("/api/stores/{store_id}/exceptions", dependencies=[Depends(verify_admin_token)])
def pwa_exceptions(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_exceptions, store_id))


@router.post("/api/stores/{store_id}/exceptions/action", dependencies=[Depends(verify_admin_token)])
def pwa_exceptions_action(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.handle_exception_action,
            store_id,
            item_id=str(body.get("item_id") or ""),
            action=str(body.get("action") or ""),
            price_krw=body.get("price_krw"),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res

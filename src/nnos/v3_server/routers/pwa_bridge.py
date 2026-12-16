"""Full PWA v4 compatibility bridge (/api/stores/*, /api/consolidated/*, /api/events, media)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from nnos.v3_server.maintenance import cleanup_stale_chrome_processes
from nnos.v3_server.routers.events import sse_events
from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter(tags=["pwa-bridge"])


class PickupToggleRequest(BaseModel):
    channel_code: str = Field(default="band")
    item_key: str = Field(..., min_length=1)


class ConsolidatedToggleRequest(BaseModel):
    source_store: str = Field(..., pattern="^(ninety_nine|damine)$")
    item_key: str = Field(..., min_length=1)


class RotationPublishRequest(BaseModel):
    sku_ids: list[str] = Field(default_factory=list)


def _require_daemon(request: Request) -> Any:
    bridge = request.app.state.daemon_bridge
    if not bridge.is_attached:
        raise HTTPException(
            status_code=503,
            detail="Live daemon is detached (set NNOS_ATTACH_DAEMON=true on Server PC).",
        )
    return bridge.daemon


@router.get("/api/events", dependencies=[Depends(verify_any_token)])
async def compat_sse_events(request: Request):
    return await sse_events(request)


@router.get("/api/stores/{store_id}/mission-control", dependencies=[Depends(verify_admin_token)])
def pwa_mission_control(store_id: str, request: Request) -> dict[str, Any]:
    return dict(_require_daemon(request).get_mission_control(store_id))


@router.get("/api/stores/{store_id}/live-ops", dependencies=[Depends(verify_admin_token)])
def pwa_live_ops(store_id: str, request: Request) -> dict[str, Any]:
    return dict(_require_daemon(request).get_live_ops_status(store_id))


@router.get("/api/stores/{store_id}/inventory", dependencies=[Depends(verify_admin_token)])
def pwa_inventory(
    store_id: str,
    request: Request,
    q: str = Query(default=""),
) -> dict[str, Any]:
    return dict(_require_daemon(request).get_inventory_catalog(store_id, query=q))


@router.get("/api/stores/{store_id}/pickup/sold", dependencies=[Depends(verify_any_token)])
def pwa_pickup_sold(
    store_id: str,
    request: Request,
    channel: str = Query(default="band"),
) -> dict[str, Any]:
    return dict(_require_daemon(request).get_pickup_sold(store_id, channel=channel))


@router.post("/api/stores/{store_id}/pickup/toggle", dependencies=[Depends(verify_any_token)])
def pwa_pickup_toggle(
    store_id: str,
    body: PickupToggleRequest,
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        d.toggle_pickup_mark(
            store_id, channel_code=body.channel_code, item_key=body.item_key
        )
    )


@router.get("/api/consolidated/buyer-view", dependencies=[Depends(verify_any_token)])
def pwa_consolidated_buyer_view(
    request: Request,
    period: str = Query(default="7d"),
    target_date: str = Query(default=""),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(d.get_consolidated_buyer_view(period=period, target_date=target_date))


@router.post("/api/consolidated/toggle", dependencies=[Depends(verify_any_token)])
def pwa_consolidated_toggle(
    body: ConsolidatedToggleRequest,
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        d.toggle_consolidated_pickup(
            source_store=body.source_store, item_key=body.item_key
        )
    )


@router.get("/api/stores/{store_id}/band/overview", dependencies=[Depends(verify_admin_token)])
def pwa_band_overview(
    store_id: str,
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
) -> dict[str, Any]:
    return dict(_require_daemon(request).get_band_overview(store_id, limit=limit))


@router.post("/api/stores/{store_id}/band/scan/start", dependencies=[Depends(verify_admin_token)])
def pwa_band_scan_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="incremental"),
) -> dict[str, Any]:
    rec = request.app.state.job_queue.enqueue(
        store_id=store_id, job_type="band_scan", payload={"mode": mode}
    )
    return {"ok": True, "job": rec.to_dict()}


@router.get(
    "/api/stores/{store_id}/rotation/candidates",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_candidates(
    store_id: str,
    request: Request,
    sort_by: str = Query(default="ai"),
) -> dict[str, Any]:
    return dict(_require_daemon(request).get_rotation_candidates(store_id, sort_by=sort_by))


@router.post(
    "/api/stores/{store_id}/rotation/publish/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_publish_start(
    store_id: str,
    body: RotationPublishRequest,
    request: Request,
) -> dict[str, Any]:
    rec = request.app.state.job_queue.enqueue(
        store_id=store_id,
        job_type="band_rotation_publish",
        payload={"sku_ids": body.sku_ids},
    )
    return {"ok": True, "job": rec.to_dict()}


@router.post(
    "/api/stores/{store_id}/bunjang/sync/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_sync_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="full"),
) -> dict[str, Any]:
    rec = request.app.state.job_queue.enqueue(
        store_id=store_id, job_type="bunjang_sync", payload={"mode": mode}
    )
    return {"ok": True, "job": rec.to_dict()}


@router.get(
    "/api/stores/{store_id}/media/{kind}/{entity_id}",
    dependencies=[Depends(verify_any_token)],
)
def pwa_media_proxy(
    store_id: str,
    kind: str,
    entity_id: str,
    request: Request,
    size: str = Query(default="thumb"),
) -> Response:
    d = _require_daemon(request)
    res = d.get_media_image(store_id, kind=kind, entity_id=entity_id, size=size)
    if not res:
        raise HTTPException(status_code=404, detail="Media not found")
    data, content_type = res
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "private, max-age=86400"},
    )


@router.post("/api/hub/chrome/cleanup", dependencies=[Depends(verify_admin_token)])
def pwa_chrome_cleanup(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    roots = [cfg.data_dir for cfg in settings.stores.values()]
    return cleanup_stale_chrome_processes(roots, dry_run=settings.dry_run)


@router.get("/api/hub/storage/status", dependencies=[Depends(verify_admin_token)])
def pwa_storage_status(request: Request) -> dict[str, Any]:
    return dict(_require_daemon(request).get_storage_status())
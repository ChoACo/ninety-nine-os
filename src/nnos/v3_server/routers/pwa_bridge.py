"""Full PWA v4 compatibility bridge (/api/stores/*, /api/consolidated/*, /api/hub/*)."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.maintenance import cleanup_stale_chrome_processes
from nnos.v3_server.routers.events import sse_events
from nnos.v3_server.security import verify_admin_token, verify_any_token
from nnos.v3_server.self_update import run_v3_self_update

router = APIRouter(tags=["pwa-bridge"])


class PickupToggleRequest(BaseModel):
    channel_code: str = Field(default="band")
    item_key: str = Field(..., min_length=1)
    picked_up: bool = Field(default=True)


class ConsolidatedToggleRequest(BaseModel):
    source_store: str = Field(..., pattern="^(ninety_nine|damine)$")
    item_key: str = Field(..., min_length=1)
    picked_up: bool = Field(default=True)


class RotationPublishRequest(BaseModel):
    sku_ids: list[str] = Field(default_factory=list)
    schedule_date: str = ""
    start_time: str = "10:00"
    interval_minutes: int = 10
    start_price_krw: int | None = None
    account_mode: str = "both"


def _require_daemon(request: Request) -> Any:
    bridge = request.app.state.daemon_bridge
    if not bridge.is_attached:
        raise HTTPException(
            status_code=503,
            detail="Live daemon is detached (set NNOS_ATTACH_DAEMON=true on Server PC).",
        )
    return bridge.daemon


def _call_daemon(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _serve_media(
    d: Any,
    *,
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    size: str,
) -> Response:
    try:
        res = d.get_media_image(store_id, kind=kind, entity_id=entity_id, index=idx, size=size)
        if res:
            data, content_type = res
            return Response(
                content=data,
                media_type=content_type,
                headers={"Cache-Control": "private, max-age=86400"},
            )
    except (FileNotFoundError, KeyError, ValueError):
        pass

    if kind.strip().lower() == "band" and hasattr(d, "get_band_media_remote_fallback"):
        remote_url = d.get_band_media_remote_fallback(store_id, band_pid=entity_id, index=idx)
        if remote_url:
            return RedirectResponse(url=str(remote_url), status_code=302)
    raise HTTPException(status_code=404, detail="Media not found")


# --- SSE ---


@router.get("/api/events", dependencies=[Depends(verify_any_token)])
async def compat_sse_events(request: Request):
    return await sse_events(request)


# --- Store Dashboard / Operations ---


@router.get("/api/stores/{store_id}/summary", dependencies=[Depends(verify_admin_token)])
def pwa_store_summary(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_store_summary, store_id))


@router.get("/api/stores/{store_id}/mission-control", dependencies=[Depends(verify_admin_token)])
def pwa_mission_control(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    if request.app.state.settings.env == "test":
        return dict(_call_daemon(d.get_mission_control, store_id))
    return get_hub_cache().get_or_set(
        "mc:" + store_id, 5.0, lambda: dict(_call_daemon(d.get_mission_control, store_id))
    )


def _enrich_v3_live_ops(request: Request, store_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Enrich live-ops payload with v3 Server-First runtime & job queue feed."""
    out = dict(payload)
    started_at = getattr(request.app.state, "started_at", None)
    uptime_sec = round(max(0.0, time.monotonic() - float(started_at)), 1) if started_at else 0.0
    job_queue = getattr(request.app.state, "job_queue", None)
    recent_jobs: list[dict[str, Any]] = []
    running_jobs = 0
    if job_queue is not None and hasattr(job_queue, "list_jobs"):
        try:
            recent_jobs = list(job_queue.list_jobs(limit=10))
        except Exception:
            recent_jobs = []
    feed = list(out.get("live_feed") or [])
    for job in recent_jobs:
        st = str(job.get("status") or "").upper()
        if st in {"RUNNING", "PENDING", "QUEUED"}:
            running_jobs += 1
        kind = str(job.get("kind") or job.get("job_type") or "job")
        j_store = str(job.get("store_id") or "")
        if j_store and j_store != store_id:
            continue
        ts_raw = str(job.get("finished_at") or job.get("started_at") or job.get("created_at") or "")
        ts_short = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
        msg = str(job.get("summary") or job.get("message") or f"{kind} ({st})")
        feed.append({"source": "job", "message": msg, "ts": ts_short})
    out["live_feed"] = feed[:12]
    out["v3_server"] = {
        "version": "3.0",
        "mode": "server_first",
        "uptime_sec": uptime_sec,
        "running_jobs": running_jobs,
    }
    mp = dict(out.get("media_pipeline") or {})
    if "메인 PC" in str(mp.get("source_label") or ""):
        mp["source_label"] = "서버 직접 서빙 (로컬 미디어 → 밴드 원격 폴백)"
        out["media_pipeline"] = mp
    return out


@router.get("/api/stores/{store_id}/live-ops", dependencies=[Depends(verify_admin_token)])
def pwa_live_ops(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    if request.app.state.settings.env == "test":
        return _enrich_v3_live_ops(
            request, store_id, dict(_call_daemon(d.get_live_ops_status, store_id))
        )
    return get_hub_cache().get_or_set(
        "live:" + store_id,
        5.0,
        lambda: _enrich_v3_live_ops(
            request, store_id, dict(_call_daemon(d.get_live_ops_status, store_id))
        ),
    )


@router.get("/api/stores/{store_id}/clockwork", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork(
    store_id: str,
    request: Request,
    activity_limit: int = Query(default=20, ge=1, le=200),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_clockwork_status, store_id, activity_limit=activity_limit))


@router.post("/api/stores/{store_id}/clockwork/run", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_run(
    store_id: str,
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = _require_daemon(request)
    gear_id = (body or {}).get("gear_id")
    return dict(_call_daemon(d.trigger_gear, store_id, gear_id=gear_id))


@router.post("/api/stores/{store_id}/clockwork/pause", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_pause(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.set_clockwork_paused, store_id, paused=True))


@router.post("/api/stores/{store_id}/clockwork/resume", dependencies=[Depends(verify_admin_token)])
def pwa_clockwork_resume(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.set_clockwork_paused, store_id, paused=False))


@router.get("/api/stores/{store_id}/exceptions", dependencies=[Depends(verify_admin_token)])
def pwa_exceptions(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_exceptions, store_id))


@router.post("/api/stores/{store_id}/exceptions/action", dependencies=[Depends(verify_admin_token)])
def pwa_exceptions_action(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.handle_exception_action,
            store_id,
            item_id=str(body.get("item_id") or ""),
            action=str(body.get("action") or ""),
            price_krw=body.get("price_krw"),
        )
    )


@router.post("/api/stores/{store_id}/sales/confirm", dependencies=[Depends(verify_admin_token)])
def pwa_sales_confirm(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.confirm_remote_sale,
            store_id,
            sku_id=str(body.get("sku_id") or ""),
            sold_price_krw=int(body.get("sold_price_krw") or 0),
            channel_code=str(body.get("channel_code") or "karrot"),
            hide_bunjang=bool(body.get("hide_bunjang", True)),
        )
    )


@router.get("/api/stores/{store_id}/inventory", dependencies=[Depends(verify_admin_token)])
def pwa_inventory(
    store_id: str,
    request: Request,
    q: str = Query(default=""),
    state: str = Query(default="ALL"),
    limit: int = Query(default=120, ge=1, le=500),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_inventory_catalog, store_id, query=q, state=state, limit=limit))


# --- Pickup & Consolidated Buyer View ---


@router.get("/api/stores/{store_id}/pickup/sold", dependencies=[Depends(verify_any_token)])
def pwa_pickup_sold(
    store_id: str,
    request: Request,
    channel: str = Query(default="band"),
    period: str = Query(default="7d"),
    date: str = Query(default=""),
    target_date: str = Query(default=""),
) -> dict[str, Any]:
    d = _require_daemon(request)
    eff_date = date or target_date
    return dict(
        _call_daemon(
            d.get_pickup_sold,
            store_id,
            channel=channel,
            period=period,
            target_date=eff_date,
        )
    )


@router.post("/api/stores/{store_id}/pickup/toggle", dependencies=[Depends(verify_any_token)])
def pwa_pickup_toggle(
    store_id: str,
    body: PickupToggleRequest,
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.toggle_pickup_mark,
            store_id,
            channel_code=body.channel_code,
            item_key=body.item_key,
            picked_up=body.picked_up,
        )
    )


@router.get("/api/consolidated/buyer-view", dependencies=[Depends(verify_any_token)])
def pwa_consolidated_buyer_view(
    request: Request,
    period: str = Query(default="7d"),
    target_date: str = Query(default=""),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_consolidated_buyer_view, period=period, target_date=target_date))


@router.post("/api/consolidated/toggle", dependencies=[Depends(verify_any_token)])
def pwa_consolidated_toggle(
    body: ConsolidatedToggleRequest,
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.toggle_consolidated_pickup,
            source_store=body.source_store,
            item_key=body.item_key,
            picked_up=body.picked_up,
        )
    )


@router.get(
    "/api/consolidated/media/{store_id}/{kind}/{entity_id}/{idx}",
    dependencies=[Depends(verify_any_token)],
)
def pwa_consolidated_media(
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    request: Request,
    size: str = Query(default="thumb"),
) -> Response:
    return _serve_media(
        _require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=idx,
        size=size,
    )


# --- Band & Damine Winner Mention ---


@router.get("/api/stores/{store_id}/band/overview", dependencies=[Depends(verify_admin_token)])
def pwa_band_overview(
    store_id: str,
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_band_overview, store_id, limit=limit))


@router.get("/api/stores/{store_id}/band/scan/status", dependencies=[Depends(verify_admin_token)])
def pwa_band_scan_status(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_band_scan_status, store_id))


@router.post("/api/stores/{store_id}/band/scan/start", dependencies=[Depends(verify_admin_token)])
def pwa_band_scan_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="incremental"),
    days: int = Query(default=3, ge=1, le=30),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.start_band_scan, store_id, mode=mode, days=days))


@router.post("/api/stores/{store_id}/band/permission", dependencies=[Depends(verify_admin_token)])
def pwa_band_permission(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.set_damine_band_comment_permission,
            store_id,
            target_label=str(body.get("target_label") or ""),
        )
    )


@router.get(
    "/api/stores/{store_id}/band/winner-mention/review-queue",
    dependencies=[Depends(verify_any_token)],
)
def pwa_winner_review_queue(
    store_id: str,
    request: Request,
    include_resolved: bool = Query(default=False),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.list_damine_winner_review_queue,
            store_id,
            include_resolved=include_resolved,
        )
    )


@router.post(
    "/api/stores/{store_id}/band/winner-mention/review-queue/{review_id}/resolve",
    dependencies=[Depends(verify_any_token)],
)
def pwa_winner_review_resolve(
    store_id: str,
    review_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.resolve_damine_winner_review_item,
            store_id,
            review_id,
            action=str(body.get("action") or "post"),
            buyer_nickname=str(body.get("buyer_nickname") or ""),
            winning_price_krw=body.get("winning_price_krw"),
            dry_run=bool(body.get("dry_run", False)),
        )
    )


@router.post(
    "/api/stores/{store_id}/band/winner-mention/auto-close",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_winner_auto_close(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.run_damine_auto_close_winner_mentions,
            store_id,
            dry_run=bool(body.get("dry_run", False)),
            target_date=str(body.get("target_date") or ""),
        )
    )


@router.post(
    "/api/stores/{store_id}/band/winner-mention/batch",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_winner_batch(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    rows = list(body.get("rows") or [])
    return dict(_call_daemon(d.post_damine_winner_mentions_batch, store_id, rows=rows))


# --- Rotation & Bunjang ---


@router.get(
    "/api/stores/{store_id}/rotation/candidates",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_candidates(
    store_id: str,
    request: Request,
    sort_by: str = Query(default="ai"),
    limit: int = Query(default=80, ge=1, le=300),
    search: str = Query(default=""),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.get_rotation_candidates, store_id, sort_by=sort_by, limit=limit, search=search
        )
    )


@router.get(
    "/api/stores/{store_id}/rotation/publish/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_publish_status(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_rotation_publish_status, store_id))


@router.post(
    "/api/stores/{store_id}/rotation/publish/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_publish_start(
    store_id: str,
    body: RotationPublishRequest,
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.start_rotation_publish,
            store_id,
            sku_ids=body.sku_ids,
            schedule_date=body.schedule_date,
            start_time=body.start_time,
            interval_minutes=body.interval_minutes,
            start_price_krw=body.start_price_krw,
            account_mode=body.account_mode,
        )
    )


@router.get(
    "/api/stores/{store_id}/bunjang/sync/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_sync_status(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_bunjang_sync_status, store_id))


@router.post(
    "/api/stores/{store_id}/bunjang/sync/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_sync_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="full"),
    days: int = Query(default=30, ge=1, le=365),
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.start_bunjang_full_sync, store_id, mode=mode, days=days))


@router.get(
    "/api/stores/{store_id}/bunjang/publish/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_publish_status(store_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_bunjang_publish_status, store_id))


@router.post(
    "/api/stores/{store_id}/bunjang/publish",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_publish(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.start_bunjang_publish,
            store_id,
            sku_ids=list(body.get("sku_ids") or []),
            mode=str(body.get("mode") or "instant"),
            batch_size=int(body.get("batch_size") or 50),
            submit=bool(body.get("submit", True)),
        )
    )


@router.post(
    "/api/stores/{store_id}/bunjang/action",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_action(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.run_bunjang_remote_action,
            store_id,
            str(body.get("action") or ""),
            body.get("payload"),
        )
    )


# --- Store Media Proxy ---


@router.get(
    "/api/stores/{store_id}/media/{kind}/{entity_id}/{idx}",
    dependencies=[Depends(verify_any_token)],
)
def pwa_media_proxy_indexed(
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    request: Request,
    size: str = Query(default="thumb"),
) -> Response:
    return _serve_media(
        _require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=idx,
        size=size,
    )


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
    return _serve_media(
        _require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=0,
        size=size,
    )


# --- Hub Ops / Maintenance / Remote Login ---


@router.post("/api/hub/chrome/cleanup", dependencies=[Depends(verify_admin_token)])
def pwa_chrome_cleanup(request: Request) -> dict[str, Any]:
    res = cleanup_stale_chrome_processes(dry_run=request.app.state.settings.dry_run)
    return {"ok": True, **res}


@router.get("/api/hub/storage/status", dependencies=[Depends(verify_admin_token)])
def pwa_storage_status(request: Request) -> dict[str, Any]:
    bridge = request.app.state.daemon_bridge
    if bridge.is_attached and hasattr(bridge.daemon, "get_storage_status"):
        return get_hub_cache().get_or_set(
            "hub:storage", 300.0, lambda: dict(bridge.daemon.get_storage_status())
        )
    return {"ok": True, "stores": request.app.state.db_registry.all_health()}


@router.post("/api/hub/storage/cleanup", dependencies=[Depends(verify_admin_token)])
def pwa_storage_cleanup(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = _require_daemon(request)
    dry_run = bool((body or {}).get("dry_run", False))
    get_hub_cache().invalidate("hub:storage")
    return dict(_call_daemon(d.run_storage_cleanup, dry_run=dry_run))


@router.get("/api/hub/ai-usage/summary", dependencies=[Depends(verify_admin_token)])
def pwa_ai_usage_summary(
    request: Request,
    store_id: str | None = Query(default=None),
) -> dict[str, Any]:
    d = _require_daemon(request)
    key = f"hub:ai:{store_id or 'all'}"
    return get_hub_cache().get_or_set(
        key, 30.0, lambda: dict(_call_daemon(d.get_ai_usage_summary, store_id=store_id))
    )


@router.get("/api/hub/sessions/health", dependencies=[Depends(verify_admin_token)])
def pwa_sessions_health(request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.check_all_channel_sessions,
            ensure_damine_permission_tab=False,
            notify_on_logout=False,
        )
    )


@router.get("/api/hub/remote-login/status", dependencies=[Depends(verify_admin_token)])
def pwa_remote_login_status(request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.get_remote_login_status))


@router.post("/api/hub/remote-login/start", dependencies=[Depends(verify_admin_token)])
def pwa_remote_login_start(body: dict[str, Any], request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.start_remote_login,
            str(body.get("store_id") or "ninety_nine"),
            str(body.get("channel") or "band"),
            str(body.get("account_id") or "default"),
        )
    )


@router.get(
    "/api/hub/remote-login/{session_id}/frame",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_remote_login_frame(session_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.capture_remote_login_frame, session_id))


@router.post(
    "/api/hub/remote-login/{session_id}/input",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_remote_login_input(
    session_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(
        _call_daemon(
            d.dispatch_remote_login_input,
            session_id,
            str(body.get("action") or ""),
            body.get("payload"),
        )
    )


@router.post(
    "/api/hub/remote-login/{session_id}/stop",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_remote_login_stop(session_id: str, request: Request) -> dict[str, Any]:
    d = _require_daemon(request)
    return dict(_call_daemon(d.stop_remote_login, session_id))


@router.post("/api/hub/self-update", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/self-update", dependencies=[Depends(verify_admin_token)])
def pwa_self_update(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = body or {}
    settings = request.app.state.settings
    return run_v3_self_update(
        branch=str(payload.get("branch") or "v3"),
        port=int(settings.port),
        force_restart=bool(payload.get("force_restart", False)),
        dry_run=bool(settings.dry_run),
    )

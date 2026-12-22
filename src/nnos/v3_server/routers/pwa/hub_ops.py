"""Hub chrome cleanup, storage (300s TTL), AI usage (30s TTL) & remote login."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.job_queue import is_damine_lockout_window
from nnos.v3_server.maintenance import cleanup_stale_chrome_processes
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token
from nnos.v3_server.self_update import run_v3_self_update

router = APIRouter()


@router.post("/api/hub/chrome/cleanup", dependencies=[Depends(verify_admin_token)])
def pwa_chrome_cleanup(request: Request) -> dict[str, Any]:
    if is_damine_lockout_window():
        raise HTTPException(
            status_code=423,
            detail="다미네 9시/22시 마감 보호 구간에는 Chrome 정리를 차단합니다.",
        )
    settings = request.app.state.settings
    roots = [cfg.data_dir for cfg in settings.stores.values()]
    res = cleanup_stale_chrome_processes(roots, dry_run=settings.dry_run)
    return {"ok": True, **res}


def _fetch_storage_status(request: Request) -> dict[str, Any]:
    bridge = request.app.state.daemon_bridge
    if bridge.is_attached and hasattr(bridge.daemon, "get_storage_status"):
        return dict(bridge.daemon.get_storage_status())
    import shutil

    settings = request.app.state.settings
    first_dir = next(iter(settings.stores.values())).data_dir if settings.stores else None
    disk_free_gb = 0.0
    disk_used_pct = 0.0
    if first_dir is not None and first_dir.exists():
        usage = shutil.disk_usage(first_dir)
        disk_free_gb = round(usage.free / (1024**3), 1)
        disk_used_pct = round((usage.used / max(1, usage.total)) * 100.0, 1)
    return {
        "ok": True,
        "disk_free_gb": disk_free_gb,
        "disk_used_pct": disk_used_pct,
        "managed_total_mb": 0.0,
        "stores": request.app.state.db_registry.all_health(),
    }


@router.get("/api/hub/storage/status", dependencies=[Depends(verify_admin_token)])
def pwa_storage_status(request: Request) -> dict[str, Any]:
    if request.app.state.settings.env == "test":
        return _fetch_storage_status(request)
    return get_hub_cache().get_or_set_swr(
        "hub:storage", 60.0, 600.0, lambda: _fetch_storage_status(request)
    )


@router.post("/api/hub/storage/cleanup", dependencies=[Depends(verify_admin_token)])
def pwa_storage_cleanup(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    dry_run = bool((body or {}).get("dry_run", False))
    res = dict(call_daemon(d.run_storage_cleanup, dry_run=dry_run))
    get_hub_cache().invalidate("hub:storage", hard=True)
    get_hub_cache().invalidate("diag:", hard=True)
    return res


@router.get("/api/hub/ai-usage/summary", dependencies=[Depends(verify_admin_token)])
def pwa_ai_usage_summary(
    request: Request,
    store_id: str | None = Query(default=None),
) -> dict[str, Any]:
    d = require_daemon(request)
    if request.app.state.settings.env == "test":
        return dict(call_daemon(d.get_ai_usage_summary, store_id=store_id))
    return get_hub_cache().get_or_set_swr(
        f"hub:ai:{store_id or 'all'}",
        30.0,
        300.0,
        lambda: dict(call_daemon(d.get_ai_usage_summary, store_id=store_id)),
    )


@router.get("/api/hub/sessions/health", dependencies=[Depends(verify_admin_token)])
def pwa_sessions_health(request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(
        call_daemon(
            d.check_all_channel_sessions,
            ensure_damine_permission_tab=False,
            notify_on_logout=False,
        )
    )


@router.post("/api/hub/sessions/watchdog", dependencies=[Depends(verify_admin_token)])
def pwa_sessions_watchdog(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if is_damine_lockout_window():
        raise HTTPException(
            status_code=423,
            detail="다미네 9시/22시 마감 보호 구간에는 세션 워치독을 차단합니다.",
        )
    d = require_daemon(request)
    payload = body or {}
    fn = getattr(d, "run_channel_session_watchdog", None) or getattr(
        d, "check_all_channel_sessions", None
    )
    if not callable(fn):
        raise HTTPException(status_code=501, detail="Session watchdog unavailable")
    try:
        res = dict(call_daemon(fn, notify_on_logout=bool(payload.get("notify_on_logout", True))))
    except TypeError:
        res = dict(call_daemon(fn))
    get_hub_cache().invalidate("diag:", hard=True)
    return {"ok": True, **res}


@router.get("/api/hub/remote-login/status", dependencies=[Depends(verify_admin_token)])
def pwa_remote_login_status(request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_remote_login_status))


@router.post("/api/hub/remote-login/start", dependencies=[Depends(verify_admin_token)])
def pwa_remote_login_start(body: dict[str, Any], request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(
        call_daemon(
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
def pwa_remote_login_frame(session_id: str, request: Request) -> Response:
    d = require_daemon(request)
    res = dict(call_daemon(d.capture_remote_login_frame, session_id))
    jpeg_bytes = res.get("jpeg")
    if not isinstance(jpeg_bytes, (bytes, bytearray)) or not jpeg_bytes:
        raise HTTPException(status_code=502, detail="원격 로그인 프레임 캡처 실패")
    return Response(
        content=bytes(jpeg_bytes),
        media_type="image/jpeg",
        headers={
            "X-Page-Url": str(res.get("url") or ""),
            "Cache-Control": "no-store",
        },
    )


@router.post(
    "/api/hub/remote-login/{session_id}/input",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_remote_login_input(
    session_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    raw_payload = body.get("payload")
    payload = (
        dict(raw_payload)
        if isinstance(raw_payload, dict)
        else {k: v for k, v in body.items() if k != "action"}
    )
    return dict(
        call_daemon(
            d.dispatch_remote_login_input,
            session_id,
            str(body.get("action") or ""),
            payload,
        )
    )


@router.post(
    "/api/hub/remote-login/{session_id}/stop",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_remote_login_stop(session_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.stop_remote_login, session_id))


@router.post("/api/hub/self-update", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/self-update", dependencies=[Depends(verify_admin_token)])
def pwa_self_update(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = body or {}
    settings = request.app.state.settings
    raw_branch = payload.get("branch")
    return run_v3_self_update(
        branch=str(raw_branch) if raw_branch else None,
        port=int(settings.port),
        force_restart=bool(payload.get("force_restart", False)),
        dry_run=bool(settings.dry_run),
    )

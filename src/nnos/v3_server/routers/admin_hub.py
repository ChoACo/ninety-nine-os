"""Admin hub endpoints: diagnostics, logs tail, notifications, backups, tokens, and APK QR."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import AuthPrincipal, render_qr_svg
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.logging_setup import read_log_tail
from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter(tags=["admin-hub"])


class CreateTokenRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=80)
    role: str = Field(default="pickup")
    store_scope: str = Field(default="all")


class MarkReadRequest(BaseModel):
    notification_ids: list[str] | None = None


def _detect_mirror_dir(settings: Any) -> tuple[str, bool]:
    candidates = [
        str(getattr(settings, "gdrive_mirror_dir", "") or "").strip(),
        os.getenv("NNOS_GDRIVE_MIRROR_DIR", "").strip(),
        os.getenv("NNOS_GDRIVE_BACKUP_DIR", "").strip(),
        r"G:\내 드라이브\NinetyNineOS_Backups",
    ]
    for raw in candidates:
        if not raw:
            continue
        p = Path(raw)
        if p.exists():
            return str(p), True
    for raw in candidates[:3]:
        if raw:
            return raw, False
    return "", False


def _build_fallback_store_health(request: Request) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for s in request.app.state.db_registry.all_health():
        sid = str(s["store_id"])
        db_p = Path(str(s["db_path"]))
        wal_p = Path(str(db_p) + "-wal")
        wal_mb = round(wal_p.stat().st_size / (1024 * 1024), 2) if wal_p.is_file() else 0.0
        out[sid] = {
            "db_size_mb": s.get("size_mb", 0.0),
            "wal_size_mb": wal_mb,
            "backup_ok": None,
            "backup_fk_ok": False,
            "band_connected": 0,
            "band_total": 0,
        }
    return out


@router.get("/api/hub/logs/tail", dependencies=[Depends(verify_admin_token)])
@router.get("/api/v3/ops/logs/tail", dependencies=[Depends(verify_admin_token)])
def get_logs_tail(
    request: Request,
    lines: int = Query(default=120, ge=1, le=500),
) -> dict[str, Any]:
    log_file = request.app.state.log_file
    rows = read_log_tail(log_file, lines=lines)
    return {"ok": True, "log_file": str(log_file), "lines": rows, "count": len(rows)}


@router.get("/api/push/history")
def get_push_history(
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    push_mgr = getattr(request.app.state, "push_manager", None)
    if push_mgr is not None and hasattr(push_mgr, "list_history") and principal is not None:
        return dict(push_mgr.list_history(principal, limit=limit))
    store = request.app.state.notifications
    return {
        "ok": True,
        "items": store.list_items(limit=limit),
        "unread_count": store.unread_count(),
    }


@router.post("/api/push/history/read")
def mark_push_history_read(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    push_mgr = getattr(request.app.state, "push_manager", None)
    if push_mgr is not None and hasattr(push_mgr, "mark_history_read") and principal is not None:
        return dict(push_mgr.mark_history_read(principal))
    return {"ok": True, "unread_count": 0}


@router.get("/api/v3/notifications")
def get_notification_history(
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
) -> dict[str, Any]:
    store = request.app.state.notifications
    return {
        "ok": True,
        "items": store.list_items(limit=limit),
        "unread_count": store.unread_count(),
    }


@router.post("/api/v3/notifications/read", dependencies=[Depends(verify_admin_token)])
def mark_notifications_read(
    request: Request,
    body: MarkReadRequest | None = None,
) -> dict[str, Any]:
    store = request.app.state.notifications
    ids = body.notification_ids if body is not None else None
    changed = store.mark_read(ids)
    return {"ok": True, "marked_read": changed, "unread_count": store.unread_count()}


@router.post("/api/hub/backup/run", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/backup-all", dependencies=[Depends(verify_admin_token)])
def run_all_backups(request: Request) -> dict[str, Any]:
    get_hub_cache().invalidate("diag:")
    return request.app.state.scheduler.run_all_backups_now()


@router.get("/api/hub/diagnostics")
@router.get("/api/v3/diagnostics")
def get_diagnostics(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    if settings.env == "test":
        return _compute_diagnostics(request)
    return get_hub_cache().get_or_set(
        "diag:hub", 15.0, lambda: _compute_diagnostics(request)
    )


def _compute_diagnostics(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    bridge = request.app.state.daemon_bridge
    push_mgr = getattr(request.app.state, "push_manager", None)
    event_bus = request.app.state.event_bus
    sse_clients = int(getattr(event_bus, "subscriber_count", 0))
    push_total = int(getattr(push_mgr, "total_subscription_count", 0)) if push_mgr else 0

    diag: dict[str, Any] = {}
    if bridge.is_attached and hasattr(bridge.daemon, "get_hub_diagnostics"):
        try:
            diag = dict(bridge.daemon.get_hub_diagnostics())
        except Exception:
            diag = {}

    started_at = float(getattr(request.app.state, "started_at", time.monotonic()))
    uptime_fallback = round(max(0.0, time.monotonic() - started_at), 1)
    if not diag.get("uptime_sec"):
        diag["uptime_sec"] = uptime_fallback

    if diag.get("disk_free_gb") is None or diag.get("disk_total_gb") is None:
        try:
            usage = shutil.disk_usage(settings.state_dir)
            diag["disk_free_gb"] = round(usage.free / (1024**3), 1)
            diag["disk_total_gb"] = round(usage.total / (1024**3), 1)
        except Exception:
            pass

    if not diag.get("backup_mirror_exists"):
        m_dir, m_ok = _detect_mirror_dir(settings)
        if m_dir:
            diag["backup_mirror_dir"] = m_dir
            diag["backup_mirror_exists"] = m_ok

    if not diag.get("store_health"):
        diag["store_health"] = _build_fallback_store_health(request)

    diag.setdefault("ok", True)
    diag.setdefault("stores", list(settings.stores.keys()))
    diag["sse_clients"] = sse_clients
    diag.setdefault("max_sse_clients", 32)
    diag["push_subscriptions_total"] = push_total
    diag["v3_stores"] = request.app.state.db_registry.all_health()
    diag["daemon"] = bridge.status_snapshot()
    diag["scheduler"] = request.app.state.scheduler.status()
    diag["unread_notifications"] = request.app.state.notifications.unread_count()
    return diag


@router.get("/api/hub/apk-qr")
def get_apk_qr(
    origin: str = Query(default="https://os.ninety-nine-vintage.store"),
) -> Response:
    base = origin.rstrip("/")
    svg = render_qr_svg(f"{base}/download/99-os.apk")
    return Response(content=svg, media_type="image/svg+xml")


@router.get("/api/hub/tokens", dependencies=[Depends(verify_admin_token)])
def list_tokens(request: Request, include_revoked: bool = False) -> dict[str, Any]:
    reg = request.app.state.token_registry
    return {
        "ok": True,
        "master": reg.master_info(),
        "tokens": reg.list_tokens(include_revoked=include_revoked),
        "available_stores": list(request.app.state.settings.stores.keys()),
    }


@router.post("/api/hub/tokens", dependencies=[Depends(verify_admin_token)])
def create_sub_token(body: CreateTokenRequest, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    created = reg.create_token(label=body.label, role=body.role, store_scope=body.store_scope)
    return {"ok": True, "token": created}


@router.post("/api/hub/tokens/{token_id}/rotate", dependencies=[Depends(verify_admin_token)])
def rotate_sub_token(token_id: str, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    try:
        updated = reg.rotate_sub_token(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "token": updated}


@router.post("/api/hub/tokens/{token_id}/revoke", dependencies=[Depends(verify_admin_token)])
def revoke_sub_token(token_id: str, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    try:
        revoked = reg.revoke_token(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "token": revoked}


@router.get("/api/hub/tokens/{token_id}/qr", dependencies=[Depends(verify_admin_token)])
def get_token_qr(token_id: str, request: Request) -> Response:
    reg = request.app.state.token_registry
    try:
        info = reg.get_token_info(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    svg = render_qr_svg(str(info.get("token") or ""))
    return Response(content=svg, media_type="image/svg+xml")
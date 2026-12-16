"""Admin hub endpoints: RBAC token registry, logs tail, alert history, and full backup."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import render_qr_svg
from nnos.v3_server.logging_setup import read_log_tail
from nnos.v3_server.security import verify_admin_token

router = APIRouter(tags=["admin-hub"])


class CreateTokenRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=80)
    role: str = Field(default="pickup", pattern="^(admin|pickup)$")
    store_scope: str = Field(default="all")


class MarkReadRequest(BaseModel):
    ids: list[str] | None = None


@router.get("/api/hub/logs/tail", dependencies=[Depends(verify_admin_token)])
@router.get("/api/v3/ops/logs/tail", dependencies=[Depends(verify_admin_token)])
def get_logs_tail(
    request: Request, lines: int = Query(default=120, ge=1, le=1000)
) -> dict[str, Any]:
    log_file = request.app.state.log_file
    return {
        "ok": True,
        "log_file": str(log_file),
        "lines": read_log_tail(log_file, lines=lines),
    }


@router.get("/api/push/history")
@router.get("/api/v3/notifications")
def list_notifications(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    unread_only: bool = Query(default=False),
) -> dict[str, Any]:
    store = request.app.state.notifications
    return {
        "ok": True,
        "unread_count": store.unread_count(),
        "items": store.list_items(limit=limit, unread_only=unread_only),
    }


@router.post("/api/push/history/read", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/notifications/read", dependencies=[Depends(verify_admin_token)])
def mark_notifications_read(body: MarkReadRequest, request: Request) -> dict[str, Any]:
    store = request.app.state.notifications
    changed = store.mark_read(body.ids)
    return {"ok": True, "marked_read": changed, "unread_count": store.unread_count()}


@router.post("/api/hub/backup/run", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/backup-all", dependencies=[Depends(verify_admin_token)])
def run_all_backups(request: Request) -> dict[str, Any]:
    return request.app.state.scheduler.run_all_backups_now()


@router.get("/api/hub/diagnostics")
@router.get("/api/v3/diagnostics")
def get_diagnostics(request: Request) -> dict[str, Any]:
    return {
        "ok": True,
        "stores": request.app.state.db_registry.all_health(),
        "daemon": request.app.state.daemon_bridge.status_snapshot(),
        "scheduler": request.app.state.scheduler.status(),
        "unread_notifications": request.app.state.notifications.unread_count(),
    }


@router.get("/api/hub/tokens", dependencies=[Depends(verify_admin_token)])
def list_tokens(request: Request, include_revoked: bool = False) -> dict[str, Any]:
    reg = request.app.state.token_registry
    return {
        "ok": True,
        "master": reg.master_info(),
        "tokens": reg.list_tokens(include_revoked=include_revoked),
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
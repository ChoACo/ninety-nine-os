"""Push notification history & v3 NotificationStore endpoints."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter()


class MarkReadRequest(BaseModel):
    notification_ids: list[str] | None = None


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
    store = request.app.state.notifications
    store.mark_read(None)
    return {"ok": True, "unread_count": store.unread_count()}


@router.get("/api/v3/notifications", dependencies=[Depends(verify_any_token)])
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

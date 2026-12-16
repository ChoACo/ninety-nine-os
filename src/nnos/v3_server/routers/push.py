"""Web Push subscription and VAPID endpoints backed by HubWebPushManager."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter(prefix="/api/push", tags=["push"])


class PushSubscribeRequest(BaseModel):
    subscription: dict[str, Any]
    device_label: str = Field(default="", max_length=120)
    role: str = Field(default="admin", max_length=32)


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=1)


class CustomPushRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=120)
    body: str = Field(default="", max_length=400)
    url: str = Field(default="/admin")


@router.get("/vapid-public-key")
def get_vapid_public_key(request: Request) -> dict[str, Any]:
    pm = request.app.state.push_manager
    key = pm.public_key_b64url() if hasattr(pm, "public_key_b64url") else ""
    return {"ok": True, "public_key": key, "vapid_public_key": key}


@router.post("/subscribe", dependencies=[Depends(verify_any_token)])
def subscribe_push(body: PushSubscribeRequest, request: Request) -> dict[str, Any]:
    pm = request.app.state.push_manager
    res = pm.subscribe(body.subscription, device_label=body.device_label, role=body.role)
    return {"ok": True, "subscription": res}


@router.post("/unsubscribe", dependencies=[Depends(verify_any_token)])
def unsubscribe_push(body: PushUnsubscribeRequest, request: Request) -> dict[str, Any]:
    pm = request.app.state.push_manager
    removed = pm.unsubscribe(body.endpoint)
    return {"ok": True, "removed": removed}


@router.get("/subscriptions", dependencies=[Depends(verify_admin_token)])
def list_subscriptions(request: Request) -> dict[str, Any]:
    pm = request.app.state.push_manager
    subs = pm.list_subscriptions() if hasattr(pm, "list_subscriptions") else []
    return {"ok": True, "subscriptions": subs}


@router.post("/send-custom", dependencies=[Depends(verify_admin_token)])
def send_custom_push(body: CustomPushRequest, request: Request) -> dict[str, Any]:
    pm = request.app.state.push_manager
    if request.app.state.settings.dry_run:
        return {"ok": True, "dry_run": True, "title": body.title}
    res = pm.send_notification(title=body.title, body=body.body, url=body.url)
    return {"ok": True, "result": res}
"""Web Push endpoints bridging PWA v4 to HubWebPushManager."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter(prefix="/api/push", tags=["push"])


class PushSubscribeRequest(BaseModel):
    subscription: dict[str, Any] = Field(default_factory=dict)
    endpoint: str = ""
    keys: dict[str, Any] = Field(default_factory=dict)
    device_label: str = ""
    user_agent: str = ""


class PushUnsubscribeRequest(BaseModel):
    endpoint: str = Field(..., min_length=1)


class PushCustomSendRequest(BaseModel):
    title: str = Field(default="99 OS 매장 안내")
    body: str = Field(..., min_length=1)
    url: str = Field(default="/pickup")
    tag: str = Field(default="nnos-custom")
    target_token_id: str = Field(default="all_pickup")
    urgent: bool = Field(default=True)


def _get_push(request: Request) -> Any:
    mgr = getattr(request.app.state, "push_manager", None)
    if mgr is None:
        raise HTTPException(status_code=503, detail="Web Push manager unavailable")
    return mgr


@router.get("/vapid-public-key")
def get_vapid_public_key(request: Request) -> dict[str, Any]:
    mgr = _get_push(request)
    return {
        "ok": True,
        "available": bool(getattr(mgr, "is_available", False)),
        "public_key": str(getattr(mgr, "vapid_public_key", "") or ""),
    }


@router.get("/preferences")
def get_push_preferences(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "get_preferences"):
        return dict(mgr.get_preferences(principal))
    return {"ok": True, "preferences": {}}


@router.post("/preferences")
def update_push_preferences(
    body: dict[str, Any],
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "update_preferences"):
        return dict(mgr.update_preferences(principal, body))
    return {"ok": True, "preferences": body}


@router.post("/subscribe")
def subscribe_push(
    body: PushSubscribeRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    sub_payload = body.subscription or {
        "endpoint": body.endpoint,
        "keys": body.keys,
    }
    return dict(
        mgr.subscribe(
            principal,
            subscription=sub_payload,
            device_label=body.device_label,
            user_agent=body.user_agent,
        )
    )


@router.post("/unsubscribe")
def unsubscribe_push(
    body: PushUnsubscribeRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    return dict(mgr.unsubscribe(principal, endpoint=body.endpoint))


@router.get("/subscriptions")
def list_push_subscriptions(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    is_admin = bool(getattr(principal, "is_admin", False))
    return dict(mgr.list_subscriptions(principal, include_all=is_admin))


@router.post("/test")
def test_push(
    request: Request,
    body: dict[str, Any] | None = None,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    delay_seconds = int((body or {}).get("delay_seconds", 0) or 0)
    if hasattr(mgr, "send_test_push"):
        return dict(mgr.send_test_push(principal, delay_seconds=delay_seconds))
    if hasattr(mgr, "send_test"):
        return dict(mgr.send_test(principal))
    return {"ok": True, "sent": 0}


@router.post("/send-custom")
def send_custom_push(
    body: PushCustomSendRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_admin_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    store = getattr(request.app.state, "notifications", None)
    if store is not None:
        store.record(
            level="urgent" if body.urgent else "info",
            category="custom_push",
            title=body.title,
            message=body.body,
            store_id="global",
        )
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        bus.publish(
            "custom_alert",
            "global",
            {"title": body.title, "body": body.body, "urgent": bool(body.urgent)},
        )
    if hasattr(mgr, "send_custom_push"):
        caller_id = str(getattr(principal, "token_id", "") or "")
        return dict(
            mgr.send_custom_push(
                body.target_token_id,
                title=body.title,
                body=body.body,
                urgent=body.urgent,
                url=body.url,
                caller_token_id=caller_id,
            )
        )
    if hasattr(mgr, "send_custom"):
        return dict(mgr.send_custom(title=body.title, body=body.body, url=body.url))
    return {"ok": True, "sent": 0}


@router.post("/subscribe-native")
def subscribe_native_push(
    body: dict[str, Any],
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "subscribe_native"):
        return dict(
            mgr.subscribe_native(
                principal,
                fcm_token=str(body.get("fcm_token") or body.get("token") or ""),
                device_label=str(body.get("device_label") or ""),
                platform=str(body.get("platform") or "android"),
            )
        )
    return {"ok": False, "error": "subscribe_native unavailable"}


@router.post("/subscriptions/remove")
def remove_push_subscription(
    body: dict[str, Any],
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    endpoint = str(body.get("endpoint") or "")
    sub_id = str(body.get("endpoint_id") or body.get("sub_id") or "")
    if sub_id and hasattr(mgr, "remove_subscription_by_id"):
        return dict(mgr.remove_subscription_by_id(principal, sub_id))
    if hasattr(mgr, "remove_subscription"):
        return dict(mgr.remove_subscription(principal, sub_id=sub_id, endpoint=endpoint))
    if endpoint and hasattr(mgr, "unsubscribe"):
        return dict(mgr.unsubscribe(principal, endpoint=endpoint))
    return {"ok": True, "removed": 0}


@router.post("/subscriptions/clear-all")
def clear_all_push_subscriptions(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_admin_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "clear_all_subscriptions"):
        return dict(mgr.clear_all_subscriptions(principal))
    if hasattr(mgr, "clear_subscriptions"):
        return dict(mgr.clear_subscriptions(principal))
    return {"ok": True, "removed": 0}

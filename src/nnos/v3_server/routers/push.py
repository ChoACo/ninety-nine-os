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
    title: str = Field(..., min_length=1)
    body: str = Field(default="")
    url: str = Field(default="/admin")
    tag: str = Field(default="nnos-custom")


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
    principal: Annotated[AuthPrincipal | None, Depends(verify_admin_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    return dict(mgr.list_subscriptions(principal))


@router.post("/test")
def test_push(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "send_test"):
        return dict(mgr.send_test(principal))
    return {"ok": True, "sent": 0}


@router.post("/send-custom", dependencies=[Depends(verify_admin_token)])
def send_custom_push(body: PushCustomSendRequest, request: Request) -> dict[str, Any]:
    mgr = _get_push(request)
    store = getattr(request.app.state, "notifications", None)
    if store is not None:
        store.add(
            title=body.title,
            body=body.body,
            severity="info",
            store_id="global",
            event_type="custom_push",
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
    sub_id = str(body.get("sub_id") or "")
    if hasattr(mgr, "remove_subscription"):
        return dict(mgr.remove_subscription(principal, sub_id=sub_id, endpoint=endpoint))
    if endpoint and hasattr(mgr, "unsubscribe"):
        return dict(mgr.unsubscribe(principal, endpoint=endpoint))
    return {"ok": True, "removed": 0}


@router.post("/subscriptions/clear-all")
def clear_all_push_subscriptions(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    mgr = _get_push(request)
    if hasattr(mgr, "clear_subscriptions"):
        return dict(mgr.clear_subscriptions(principal))
    return {"ok": True, "removed": 0}

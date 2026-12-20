"""Admin master & store pickup scoped token CRUD and QR generation."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import render_qr_svg
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


class CreateTokenRequest(BaseModel):
    label: str = Field(..., min_length=1, max_length=80)
    role: str = Field(default="pickup")
    store_scope: str = Field(default="all")


@router.get("/api/hub/tokens", dependencies=[Depends(verify_admin_token)])
def list_tokens(request: Request, include_revoked: bool = False) -> dict[str, Any]:
    reg = request.app.state.token_registry
    return {
        "ok": True,
        "master": reg.master_info(),
        "tokens": reg.list_tokens(include_revoked=include_revoked),
        "available_stores": list(request.app.state.settings.stores.keys()),
    }


def _publish_token_event(request: Request, event_type: str, token_id: str) -> None:
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None and hasattr(bus, "publish"):
        bus.publish(event_type, "system", {"token_id": token_id})


@router.post("/api/hub/tokens", dependencies=[Depends(verify_admin_token)])
def create_sub_token(body: CreateTokenRequest, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    created = reg.create_token(label=body.label, role=body.role, store_scope=body.store_scope)
    _publish_token_event(request, "hub_token_created", str(created.get("token_id") or ""))
    return {"ok": True, "token": created}


@router.post("/api/hub/token/rotate", dependencies=[Depends(verify_admin_token)])
def rotate_master_token(
    request: Request,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    reg = request.app.state.token_registry
    new_tok = str((body or {}).get("new_token") or "").strip() or None
    rotated = reg.rotate_master_token(new_tok)
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None and hasattr(bus, "publish"):
        bus.publish("token_rotated", "system", {"kind": "master"})
    return {"ok": True, "master": reg.master_info(), "token": rotated}


@router.post("/api/hub/tokens/{token_id}/rotate", dependencies=[Depends(verify_admin_token)])
def rotate_sub_token(token_id: str, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    try:
        updated = reg.rotate_sub_token(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _publish_token_event(request, "hub_token_rotated", token_id)
    return {"ok": True, "token": updated}


@router.post("/api/hub/tokens/{token_id}/revoke", dependencies=[Depends(verify_admin_token)])
def revoke_sub_token(token_id: str, request: Request) -> dict[str, Any]:
    reg = request.app.state.token_registry
    try:
        revoked = reg.revoke_token(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    _publish_token_event(request, "hub_token_revoked", token_id)
    return {"ok": True, "token": revoked}


@router.get("/api/hub/tokens/{token_id}/qr", dependencies=[Depends(verify_admin_token)])
def get_token_qr(
    token_id: str,
    request: Request,
    origin: str = Query(default=""),
) -> Response:
    reg = request.app.state.token_registry
    try:
        info = reg.get_token_info(token_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    raw_tok = str(info.get("token") or "")
    role = str(info.get("role") or "pickup").lower()
    entry_path = "/admin" if role == "admin" else "/pickup"
    raw_origin = origin.strip().rstrip("/")
    base = (
        raw_origin
        if raw_origin and not any(h in raw_origin for h in ("127.0.0.1", "localhost"))
        else "https://os.ninety-nine-vintage.store"
    )
    from urllib.parse import quote

    qr_target = f"{base}{entry_path}?token={quote(raw_tok, safe='')}" if raw_tok else base
    svg = render_qr_svg(qr_target)
    return Response(content=svg, media_type="image/svg+xml")

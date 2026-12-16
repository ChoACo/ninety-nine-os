"""Admin master & store pickup scoped token CRUD and QR generation."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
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

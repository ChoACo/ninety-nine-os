"""Compatibility endpoints for existing PWA v4 (/admin, /pickup)."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server import __version__
from nnos.v3_server.security import verify_any_token

router = APIRouter(tags=["legacy-compat"])


@router.get("/api/client/access-check")
def compat_access_check() -> dict[str, Any]:
    return {"ok": True, "allowed": True}


@router.get("/api/stores")
def compat_stores(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    all_ids = list(settings.stores.keys())
    auth_header = request.headers.get("authorization", "")
    raw_tok = (
        auth_header[7:].strip()
        if auth_header.lower().startswith("bearer ")
        else request.query_params.get("token", "").strip()
    )
    reg = getattr(request.app.state, "token_registry", None)
    principal = reg.authenticate(raw_tok) if (reg is not None and raw_tok) else None
    visible = list(principal.filter_stores(all_ids)) if principal is not None else all_ids
    details = [
        {
            "store_id": s["store_id"],
            "display_name": s["display_name"],
            "db_exists": s["db_exists"],
            "sku_count": s["tables"].get("skus", 0),
        }
        for s in request.app.state.db_registry.all_health()
        if s["store_id"] in visible
    ]
    return {
        "ok": True,
        "stores": visible,
        "store_details": details,
    }


@router.get("/api/hub/build-id")
def compat_build_id() -> dict[str, Any]:
    return {"ok": True, "build_id": f"v3-{__version__}", "mode": "v3_single_writer"}


@router.get("/api/auth/whoami")
def compat_whoami(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    settings = request.app.state.settings
    store_ids = list(settings.stores.keys())
    if principal is None:
        return {
            "ok": True,
            "role": "admin",
            "auth_required": False,
            "entry_path": "/admin",
            "stores": store_ids,
        }
    pub = principal.to_public_dict(available_stores=store_ids)
    return {"ok": True, "auth_required": True, **pub}
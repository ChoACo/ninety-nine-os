"""Compatibility endpoints so existing PWA v4 (/admin, /pickup) works smoothly on v3."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server import __version__
from nnos.v3_server.security import verify_any_token

router = APIRouter(tags=["legacy-compat"])


@router.get("/api/stores")
def compat_stores(request: Request) -> dict[str, Any]:
    stores = request.app.state.db_registry.all_health()
    return {
        "ok": True,
        "stores": [
            {
                "store_id": s["store_id"],
                "display_name": s["display_name"],
                "db_exists": s["db_exists"],
                "sku_count": s["tables"].get("skus", 0),
            }
            for s in stores
        ],
    }


@router.get("/api/hub/build-id")
def compat_build_id() -> dict[str, Any]:
    return {"ok": True, "build_id": f"v3-{__version__}"}


@router.get("/api/auth/whoami")
def compat_whoami(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)],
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
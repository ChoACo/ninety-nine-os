"""Unified inventory & manual sale confirmation routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


@router.post("/api/stores/{store_id}/sales/confirm", dependencies=[Depends(verify_admin_token)])
def pwa_sales_confirm(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.confirm_remote_sale,
            store_id,
            sku_id=str(body.get("sku_id") or ""),
            sold_price_krw=int(body.get("sold_price_krw") or 0),
            channel_code=str(body.get("channel_code") or "karrot"),
            hide_bunjang=bool(body.get("hide_bunjang", True)),
        )
    )
    get_hub_cache().invalidate(f"mc:{store_id}")
    get_hub_cache().invalidate(f"live:{store_id}")
    get_hub_cache().invalidate(f"band:{store_id}:")
    get_hub_cache().invalidate("diag:")
    return res


@router.get("/api/stores/{store_id}/inventory", dependencies=[Depends(verify_admin_token)])
def pwa_inventory(
    store_id: str,
    request: Request,
    q: str = Query(default=""),
    state: str = Query(default="ALL"),
    channel: str = Query(default="ALL"),
    limit: int = Query(default=120, ge=1, le=500),
) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(
        call_daemon(
            d.get_inventory_catalog,
            store_id,
            query=q,
            state=state,
            channel=channel,
            limit=limit,
        )
    )

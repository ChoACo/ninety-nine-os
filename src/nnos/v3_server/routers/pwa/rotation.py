"""Rotation candidates & scheduled publish routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


class RotationPublishRequest(BaseModel):
    sku_ids: list[str] = Field(default_factory=list)
    schedule_date: str = ""
    start_time: str = "10:00"
    interval_minutes: int = 0
    start_price_krw: int | None = None
    account_mode: str = "both"


class RotationStartPriceRequest(BaseModel):
    sku_ids: list[str] = Field(default_factory=list)
    start_price_krw: int | None = None
    discount_pct: float | None = None


@router.get(
    "/api/stores/{store_id}/rotation/candidates",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_candidates(
    store_id: str,
    request: Request,
    sort_by: str = Query(default="ai"),
    limit: int = Query(default=1000, ge=1, le=1000),
    search: str = Query(default=""),
    q: str = Query(default=""),
    include_unlisted: bool = Query(default=True),
    include_photos: bool = Query(default=True),
    force: bool = Query(default=False),
) -> dict[str, Any]:
    d = require_daemon(request)
    eff_search = (search or q).strip()

    def _load() -> dict[str, Any]:
        return dict(
            call_daemon(
                d.get_rotation_candidates,
                store_id,
                sort_by=sort_by,
                limit=limit,
                search=eff_search,
                include_unlisted=include_unlisted,
                include_photos=include_photos,
            )
        )

    if force or request.app.state.settings.env == "test":
        return _load()
    cache_key = (
        f"rotation:{store_id}:{sort_by}:{limit}:{int(include_unlisted)}"
        f":{int(include_photos)}:{eff_search}"
    )
    return get_hub_cache().get_or_set_swr(cache_key, 30.0, 180.0, _load)


@router.get(
    "/api/stores/{store_id}/rotation/publish/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_publish_status(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_rotation_publish_status, store_id))


@router.post(
    "/api/stores/{store_id}/rotation/publish/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_publish_start(
    store_id: str,
    body: RotationPublishRequest,
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.start_rotation_publish,
            store_id,
            sku_ids=body.sku_ids,
            schedule_date=body.schedule_date,
            start_time=body.start_time,
            interval_minutes=body.interval_minutes,
            start_price_krw=body.start_price_krw,
            account_mode=body.account_mode,
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/rotation/start-price",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_rotation_update_start_price(
    store_id: str,
    body: RotationStartPriceRequest,
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.update_rotation_start_prices,
            store_id,
            sku_ids=body.sku_ids,
            start_price_krw=body.start_price_krw,
            discount_pct=body.discount_pct,
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res

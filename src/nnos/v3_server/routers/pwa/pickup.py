"""Store pickup sold list (?date= supported) and pickup toggle routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field

from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_any_token

router = APIRouter()


class PickupToggleRequest(BaseModel):
    channel_code: str = Field(default="band")
    item_key: str = Field(..., min_length=1)
    picked_up: bool = Field(default=True)


@router.get("/api/stores/{store_id}/pickup/sold", dependencies=[Depends(verify_any_token)])
def pwa_pickup_sold(
    store_id: str,
    request: Request,
    channel: str = Query(default="band"),
    period: str = Query(default="7d"),
    date: str = Query(default=""),
    target_date: str = Query(default=""),
) -> dict[str, Any]:
    d = require_daemon(request)
    eff_date = date or target_date
    return dict(
        call_daemon(
            d.get_pickup_sold,
            store_id,
            channel=channel,
            period=period,
            target_date=eff_date,
        )
    )


@router.post("/api/stores/{store_id}/pickup/toggle", dependencies=[Depends(verify_any_token)])
def pwa_pickup_toggle(
    store_id: str,
    body: PickupToggleRequest,
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(
        call_daemon(
            d.toggle_pickup_mark,
            store_id,
            channel_code=body.channel_code,
            item_key=body.item_key,
            picked_up=body.picked_up,
        )
    )

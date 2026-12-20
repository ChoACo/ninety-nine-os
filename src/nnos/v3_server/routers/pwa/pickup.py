"""Store pickup sold list (?date= supported), toggle & cancel-sale routes."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.ledger.mobile_pickup_repo import record_pickup_cancellation_on_conn
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import require_store_access, verify_any_token

router = APIRouter()


class PickupToggleRequest(BaseModel):
    channel_code: str = Field(default="band")
    item_key: str = Field(..., min_length=1)
    picked_up: bool = Field(default=True)


class PickupCancelSaleRequest(BaseModel):
    channel_code: str = Field(default="band")
    item_key: str = Field(..., min_length=1)
    sku_id: str = Field(default="")
    reason: str = Field(default="노쇼/판매불가")


@router.get("/api/stores/{store_id}/pickup/sold")
def pwa_pickup_sold(
    store_id: str,
    request: Request,
    channel: str = Query(default="band"),
    period: str = Query(default="7d"),
    date: str = Query(default=""),
    target_date: str = Query(default=""),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    d = require_daemon(request)
    eff_date = date or target_date
    loader = lambda: dict(  # noqa: E731
        call_daemon(
            d.get_pickup_sold,
            store_id,
            channel=channel,
            period=period,
            target_date=eff_date,
        )
    )
    if request.app.state.settings.env == "test":
        return loader()
    return get_hub_cache().get_or_set_swr(
        f"pickup:{store_id}:{channel}:{period}:{eff_date}",
        8.0,
        180.0,
        loader,
    )


@router.post("/api/stores/{store_id}/pickup/toggle")
def pwa_pickup_toggle(
    store_id: str,
    body: PickupToggleRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.toggle_pickup_mark,
            store_id,
            channel_code=body.channel_code,
            item_key=body.item_key,
            picked_up=body.picked_up,
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


def _fallback_cancel_sale_in_db(
    request: Request,
    store_id: str,
    *,
    channel_code: str,
    item_key: str,
    sku_id: str,
    reason: str,
) -> dict[str, Any]:
    db_registry = getattr(request.app.state, "db_registry", None)
    if db_registry is None:
        raise HTTPException(
            status_code=501, detail="cancel_pickup_sale is not supported on this daemon"
        )
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")
    now_iso = datetime.now(UTC).isoformat()
    res = store_db.run_write(
        lambda conn: record_pickup_cancellation_on_conn(
            conn,
            channel_code=channel_code,
            item_key=item_key,
            sku_id=sku_id,
            reason=reason,
            cancelled_at=now_iso,
        )
    )
    return {"ok": True, "store_id": store_id, **res, "mode": "db_fallback"}


@router.post("/api/stores/{store_id}/pickup/cancel-sale")
def pwa_pickup_cancel_sale(
    store_id: str,
    body: PickupCancelSaleRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    bridge = request.app.state.daemon_bridge
    if bridge.is_attached and hasattr(bridge.daemon, "cancel_pickup_sale"):
        result = dict(
            call_daemon(
                bridge.daemon.cancel_pickup_sale,
                store_id,
                channel_code=body.channel_code,
                item_key=body.item_key,
                sku_id=body.sku_id,
                reason=body.reason,
            )
        )
        get_hub_cache().invalidate_store(store_id, hard=True)
    else:
        result = _fallback_cancel_sale_in_db(
            request,
            store_id,
            channel_code=body.channel_code,
            item_key=body.item_key,
            sku_id=body.sku_id,
            reason=body.reason,
        )
        get_hub_cache().invalidate_store(store_id, hard=True)
        event_bus = getattr(request.app.state, "event_bus", None)
        if event_bus is not None and hasattr(event_bus, "publish"):
            try:
                event_bus.publish(
                    "ledger_changed",
                    store_id,
                    {
                        "store_id": store_id,
                        "action": "pickup_cancel_sale",
                        "item_key": body.item_key,
                    },
                )
            except Exception:
                pass
    return {"ok": True, **result, "cancelled": True, "reason": body.reason}

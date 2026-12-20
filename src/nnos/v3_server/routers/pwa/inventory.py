"""Unified inventory & manual sale confirmation routes."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


class SkuEditRequest(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=300)
    brand: str | None = Field(default=None, max_length=120)
    size: str | None = Field(default=None, max_length=60)
    base_list_price_krw: int | None = Field(default=None, ge=0)
    sourcing_cost_krw: int | None = Field(default=None, ge=0)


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
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.get("/api/stores/{store_id}/inventory", dependencies=[Depends(verify_admin_token)])
def pwa_inventory(
    store_id: str,
    request: Request,
    q: str = Query(default=""),
    state: str = Query(default="ALL"),
    channel: str = Query(default="ALL"),
    limit: int = Query(default=1000, ge=1, le=1000),
    include_photos: bool = Query(default=False),
) -> dict[str, Any]:
    d = require_daemon(request)

    def _load() -> dict[str, Any]:
        return dict(
            call_daemon(
                d.get_inventory_catalog,
                store_id,
                query=q,
                state=state,
                channel=channel,
                limit=limit,
                include_photos=include_photos,
            )
        )

    if request.app.state.settings.env == "test" or q.strip():
        return _load()
    cache_key = (
        f"inventory:{store_id}:{state.upper()}:{channel.upper()}"
        f":{limit}:{int(include_photos)}"
    )
    return get_hub_cache().get_or_set_swr(cache_key, 5.0, 120.0, _load)


@router.patch("/api/stores/{store_id}/skus/{sku_id}", dependencies=[Depends(verify_admin_token)])
@router.post(
    "/api/stores/{store_id}/skus/{sku_id}/edit",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_edit_sku(
    store_id: str,
    sku_id: str,
    body: SkuEditRequest,
    request: Request,
) -> dict[str, Any]:
    import json
    import uuid
    from datetime import datetime, timedelta, timezone

    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    updates: list[str] = []
    params: list[Any] = []
    if body.title is not None:
        updates.append("title = ?")
        params.append(body.title.strip())
    if body.brand is not None:
        updates.append("brand = ?")
        params.append(body.brand.strip())
    if body.size is not None:
        updates.append("size = ?")
        params.append(body.size.strip() or "Free")
    if body.base_list_price_krw is not None:
        updates.append("base_list_price_krw = ?")
        params.append(int(body.base_list_price_krw))
    if body.sourcing_cost_krw is not None:
        updates.append("sourcing_cost_krw = ?")
        params.append(int(body.sourcing_cost_krw))
    if not updates:
        raise HTTPException(status_code=400, detail="수정할 필드가 없습니다.")

    now_iso = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")
    updates.extend(["lock_version = lock_version + 1", "updated_at = ?"])
    params.extend([now_iso, sku_id])

    def _apply(conn: Any) -> dict[str, Any]:
        cur_row = conn.execute(
            "SELECT state, title, brand, size, base_list_price_krw, "
            "sourcing_cost_krw, attributes_json FROM skus WHERE sku_id = ?;",
            (sku_id,),
        ).fetchone()
        if cur_row is None:
            raise KeyError(f"SKU not found: {sku_id}")
        try:
            attrs = json.loads(str(cur_row["attributes_json"] or "{}"))
            if not isinstance(attrs, dict):
                attrs = {}
        except Exception:
            attrs = {}

        cur_state = str(cur_row["state"] or "").upper()
        changed_fields: dict[str, dict[str, Any]] = {}
        dirty_candidates: list[str] = []
        checks = (
            ("title", "title", body.title.strip() if body.title is not None else None),
            ("brand", "brand", body.brand.strip() if body.brand is not None else None),
            ("size", "size", (body.size.strip() or "Free") if body.size is not None else None),
            (
                "price",
                "base_list_price_krw",
                int(body.base_list_price_krw) if body.base_list_price_krw is not None else None,
            ),
            (
                "sourcing_cost_krw",
                "sourcing_cost_krw",
                int(body.sourcing_cost_krw) if body.sourcing_cost_krw is not None else None,
            ),
        )
        for flag_name, col_name, new_val in checks:
            if new_val is None:
                continue
            old_val = cur_row[col_name]
            if old_val != new_val:
                changed_fields[col_name] = {"from": old_val, "to": new_val}
                if flag_name in {"title", "brand", "size", "price"}:
                    dirty_candidates.append(flag_name)

        if cur_state not in {"SOLD", "LIQUIDATED"} and dirty_candidates:
            dirty_fields = list(attrs.get("bunjang_dirty_fields") or [])
            for field_flag in dirty_candidates:
                if field_flag not in dirty_fields:
                    dirty_fields.append(field_flag)
            attrs["bunjang_sync_dirty"] = True
            attrs["bunjang_dirty_fields"] = dirty_fields

        cur = conn.execute(
            f"UPDATE skus SET {', '.join(updates)}, attributes_json = ? WHERE sku_id = ?;",
            [*params[:-1], json.dumps(attrs, ensure_ascii=False), params[-1]],
        )
        if int(cur.rowcount or 0) == 0:
            raise KeyError(f"SKU not found: {sku_id}")

        if cur_state:
            conn.execute(
                """
                INSERT INTO sku_events (
                    event_id, sku_id, from_state, to_state,
                    event_type, actor, correlation_id, payload_json, created_at
                ) VALUES (?, ?, ?, ?, 'SKU_EDITED', 'admin_pwa', ?, ?, ?);
                """,
                (
                    f"evt_{uuid.uuid4().hex[:16]}",
                    sku_id,
                    cur_state,
                    cur_state,
                    f"edit_{uuid.uuid4().hex[:12]}",
                    json.dumps({"changed": changed_fields}, ensure_ascii=False),
                    now_iso,
                ),
            )

        row = conn.execute(
            "SELECT sku_id, sku_code, title, brand, size, base_list_price_krw, "
            "sourcing_cost_krw, state, updated_at FROM skus WHERE sku_id = ?;",
            (sku_id,),
        ).fetchone()
        return dict(row)

    try:
        updated = store_db.run_write(_apply)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    bridge = getattr(request.app.state, "daemon_bridge", None)
    daemon = getattr(bridge, "daemon", None) if bridge is not None else None
    runtime = getattr(daemon, "_runtimes", {}).get(store_id) if daemon is not None else None
    if runtime is not None and getattr(runtime, "db", None) is not None:
        try:
            from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

            CoreSyncOrchestrator(runtime.db, store_profile_id=store_id).propagate_os_sku_to_band(
                sku_id
            )
        except Exception:
            pass

    get_hub_cache().invalidate_store(store_id, hard=True)
    app_bus = getattr(request.app.state, "event_bus", None)
    daemon_bus = getattr(daemon, "_event_bus", None) if daemon is not None else None
    payload = {"store_id": store_id, "action": "sku_edited", "sku_id": sku_id}
    for bus in (daemon_bus, app_bus):
        if bus is not None and hasattr(bus, "publish"):
            bus.publish("ledger_changed", store_id, payload)
            if bus is daemon_bus and app_bus is daemon_bus:
                break
    return {"ok": True, "store_id": store_id, "sku": updated}

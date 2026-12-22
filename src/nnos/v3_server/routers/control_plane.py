"""Control Plane API: Dynamic N-Store Registry, Unified AI FinOps, and Vintage Sync Webhook."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from nnos.v3_server.security import verify_admin_token

KST = timezone(timedelta(hours=9))
MICRO_USD_PER_USD = 1_000_000
router = APIRouter(prefix="/api/v3/control-plane", tags=["control-plane"])


class CenterStoreRegistration(BaseModel):
    store_id: str = Field(..., pattern="^[a-z0-9_]{2,40}$")
    display_name: str = Field(..., min_length=1, max_length=80)
    vintage_store_id: str | None = Field(default=None, max_length=120)
    settlement_mode: str = Field(
        default="commission_pct", pattern="^(commission_pct|net_profit_split)$"
    )
    owner_fee_pct: float = Field(default=15.0, ge=0.0, le=90.0)
    close_time_kst: str | None = Field(default=None, pattern="^\\d{2}:\\d{2}$")


class FinOpsBudgetUpdate(BaseModel):
    weekly_limit_usd: float = Field(..., ge=1.0, le=500.0)


class FinOpsConsumeBody(BaseModel):
    source: str = Field(..., min_length=1, max_length=40)
    micro_usd: int = Field(..., ge=0)


class _AtomicJsonStore:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()

    def read(self, default: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            if not self._path.is_file():
                return dict(default)
            try:
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                return raw if isinstance(raw, dict) else dict(default)
            except (OSError, ValueError):
                return dict(default)

    def write(self, data: dict[str, Any]) -> None:
        with self._lock:
            encoded = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
            fd, tmp = tempfile.mkstemp(prefix=".cp_", suffix=".tmp", dir=str(self._path.parent))
            try:
                os.write(fd, encoded)
                os.close(fd)
                os.replace(tmp, self._path)
            except Exception:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                raise


def _week_key_kst() -> str:
    iso = datetime.now(KST).isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _stores_file(request: Request) -> _AtomicJsonStore:
    state_dir = Path(request.app.state.settings.state_dir)
    return _AtomicJsonStore(state_dir / "control_plane_stores.json")


def _finops_file(request: Request) -> _AtomicJsonStore:
    return _AtomicJsonStore(Path(request.app.state.settings.state_dir) / "unified_finops.json")


def _default_stores() -> dict[str, Any]:
    return {
        "stores": {
            "ninety_nine": {
                "store_id": "ninety_nine",
                "display_name": "나인티나인 빈티지",
                "vintage_store_id": "ninety_nine",
                "settlement_mode": "commission_pct",
                "owner_fee_pct": 0.0,
                "close_time_kst": None,
            },
            "damine": {
                "store_id": "damine",
                "display_name": "다미네옷가게",
                "vintage_store_id": "damine",
                "settlement_mode": "commission_pct",
                "owner_fee_pct": 0.0,
                "close_time_kst": "21:00",
            },
        }
    }


@router.get("/stores", dependencies=[Depends(verify_admin_token)])
def list_dynamic_stores(request: Request) -> dict[str, Any]:
    data = _stores_file(request).read(_default_stores())
    return {"ok": True, "stores": list(data.get("stores", {}).values())}


@router.post("/stores", dependencies=[Depends(verify_admin_token)])
def register_dynamic_store(
    body: CenterStoreRegistration,
    request: Request,
) -> dict[str, Any]:
    store_io = _stores_file(request)
    data = store_io.read(_default_stores())
    stores = dict(data.get("stores") or {})
    stores[body.store_id] = body.model_dump()
    store_io.write({"stores": stores})
    return {"ok": True, "store": stores[body.store_id], "total_stores": len(stores)}


def _build_finops_snapshot(raw: dict[str, Any]) -> dict[str, Any]:
    wk = _week_key_kst()
    limit_micro = max(
        MICRO_USD_PER_USD, int(raw.get("weekly_limit_micro_usd") or 10 * MICRO_USD_PER_USD)
    )
    weeks = dict(raw.get("weeks") or {})
    spent = int(weeks.get(wk, 0))
    pct = min(100.0, round((spent / limit_micro) * 100.0, 1))
    if spent >= limit_micro:
        mode = "FREE_FALLBACK_100"
    elif spent >= int(limit_micro * 0.80):
        mode = "LOCAL_ONLY_80"
    else:
        mode = "OK"
    return {
        "week_key": wk,
        "spent_micro_usd": spent,
        "spent_usd": round(spent / MICRO_USD_PER_USD, 4),
        "weekly_limit_usd": round(limit_micro / MICRO_USD_PER_USD, 2),
        "utilization_pct": pct,
        "degradation_mode": mode,
    }


@router.get("/finops/budget", dependencies=[Depends(verify_admin_token)])
def get_unified_finops_budget(request: Request) -> dict[str, Any]:
    default_budget = {"weekly_limit_micro_usd": 10 * MICRO_USD_PER_USD, "weeks": {}}
    raw = _finops_file(request).read(default_budget)
    return {"ok": True, "budget": _build_finops_snapshot(raw)}


@router.put("/finops/budget", dependencies=[Depends(verify_admin_token)])
def update_unified_finops_budget(
    body: FinOpsBudgetUpdate,
    request: Request,
) -> dict[str, Any]:
    io_store = _finops_file(request)
    raw = io_store.read({"weekly_limit_micro_usd": 10 * MICRO_USD_PER_USD, "weeks": {}})
    raw["weekly_limit_micro_usd"] = int(round(body.weekly_limit_usd * MICRO_USD_PER_USD))
    io_store.write(raw)
    return {"ok": True, "budget": _build_finops_snapshot(raw)}


@router.post("/finops/budget/consume", dependencies=[Depends(verify_admin_token)])
def consume_unified_finops_budget(
    body: FinOpsConsumeBody,
    request: Request,
) -> dict[str, Any]:
    io_store = _finops_file(request)
    raw = io_store.read({"weekly_limit_micro_usd": 10 * MICRO_USD_PER_USD, "weeks": {}})
    wk = _week_key_kst()
    weeks = dict(raw.get("weeks") or {})
    weeks[wk] = int(weeks.get(wk, 0)) + int(body.micro_usd)
    raw["weeks"] = weeks
    io_store.write(raw)
    return {"ok": True, "source": body.source, "budget": _build_finops_snapshot(raw)}


@router.post("/webhooks/vintage")
async def receive_vintage_webhook(request: Request) -> dict[str, Any]:
    """Receive HMAC-signed ORDER_PAID / ORDER_CANCELLED events from ninety-nine-vintage."""
    secret = os.getenv("OS_PULSE_HMAC_SECRET", "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="OS_PULSE_HMAC_SECRET not configured")
    raw_body = await request.body()
    sig = (request.headers.get("x-vintage-signature") or "").strip().lower()
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not sig or not hmac.compare_digest(expected, sig):
        raise HTTPException(status_code=401, detail="Invalid webhook signature")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid JSON") from exc

    ev_type = str(payload.get("event_type") or "").upper()
    store_id = str(payload.get("store_id") or "ninety_nine")
    from nnos.channels.storefront.vintage_bridge import handle_vintage_webhook_event

    bridge_result = handle_vintage_webhook_event(
        event_type=ev_type,
        store_id=store_id,
        payload=payload,
        notifications=getattr(request.app.state, "notifications", None),
    )
    bus = getattr(request.app.state, "event_bus", None)
    if bus is not None:
        if ev_type == "ORDER_PAID":
            mapped = "sale_confirmed"
        elif ev_type in {"ORDER_CANCELLED", "ORDER_REFUNDED"}:
            mapped = "shipment_hold_cancelled"
        else:
            mapped = "ledger_changed"
        bus.publish(mapped, store_id=store_id, payload=payload)
    return {
        "ok": True,
        "accepted": True,
        "event_type": ev_type,
        "store_id": store_id,
        "bridge": bridge_result,
    }

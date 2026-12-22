"""FastAPI routes for AI CFO P&L, 4-sheet tax XLSX export, and executive briefings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response

from nnos.channels.bunjang.up_scheduler import BunjangUpCreditStore
from nnos.services.cfo_service import build_tax_accountant_xlsx, compute_store_pnl
from nnos.services.executive_briefing import build_executive_briefing
from nnos.v3_server.security import verify_admin_token

KST = timezone(timedelta(hours=9))
router = APIRouter(prefix="/api/v3/executive", tags=["executive"])


def _default_month() -> str:
    return datetime.now(KST).strftime("%Y-%m")


def _get_up_state(request: Request) -> dict[str, Any]:
    store: BunjangUpCreditStore | None = getattr(
        request.app.state, "bunjang_up_credit_store", None
    )
    if store is None:
        state_dir = Path(request.app.state.settings.state_dir)
        store = BunjangUpCreditStore(state_dir / "bunjang_up_credits.json")
        request.app.state.bunjang_up_credit_store = store
    return store.get_state()


@router.get("/cfo/pnl", dependencies=[Depends(verify_admin_token)])
def get_cfo_pnl(
    request: Request,
    store_id: str = Query(default="ninety_nine"),
    month: str = Query(default=""),
    monthly_fixed_cost_krw: int = Query(default=0, ge=0),
    monthly_target_revenue_krw: int = Query(default=0, ge=0),
    tax_regime: str = Query(default="general", pattern="^(general|simplified)$"),
) -> dict[str, Any]:
    """Return real-time SKU/channel P&L, BEP progress, and cashflow acceleration status."""
    period = month.strip() or _default_month()
    try:
        store_db = request.app.state.db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    with store_db.read_conn() as conn:
        report = compute_store_pnl(
            conn,
            store_id=store_id,
            period_month=period,
            monthly_fixed_cost_krw=monthly_fixed_cost_krw,
            monthly_target_revenue_krw=monthly_target_revenue_krw,
            tax_regime=tax_regime,
        )
    return {"ok": True, "pnl": report.to_dict()}


@router.get("/cfo/tax-export", dependencies=[Depends(verify_admin_token)])
def export_cfo_tax_xlsx(
    request: Request,
    store_id: str = Query(default="ninety_nine"),
    month: str = Query(default=""),
    tax_regime: str = Query(default="general", pattern="^(general|simplified)$"),
) -> Response:
    """Download 4-sheet Korean sole-proprietor tax workbook (.xlsx) for accountant handoff."""
    period = month.strip() or _default_month()
    try:
        store_db = request.app.state.db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    with store_db.read_conn() as conn:
        xlsx_bytes = build_tax_accountant_xlsx(
            conn,
            store_id=store_id,
            period_month=period,
            tax_regime=tax_regime,
        )
    filename = f"nnos_tax_{store_id}_{period}.xlsx"
    return Response(
        content=xlsx_bytes,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.get("/briefing/{slot}", dependencies=[Depends(verify_admin_token)])
def get_executive_briefing(
    slot: str,
    request: Request,
    store_id: str = Query(default="ninety_nine"),
    month: str = Query(default=""),
    monthly_fixed_cost_krw: int = Query(default=0, ge=0),
) -> dict[str, Any]:
    """Return 08:30 morning / 21:30 closing / weekly_picking executive briefing payload."""
    if slot not in {"morning", "closing", "weekly_picking"}:
        raise HTTPException(status_code=400, detail="Unsupported briefing slot")
    period = month.strip() or _default_month()
    try:
        store_db = request.app.state.db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not store_db.exists():
        raise HTTPException(status_code=503, detail=f"DB unavailable: {store_id}")

    with store_db.read_conn() as conn:
        pnl = compute_store_pnl(
            conn,
            store_id=store_id,
            period_month=period,
            monthly_fixed_cost_krw=monthly_fixed_cost_krw,
        )
        pending_l2 = 0
        sold_locks_24h = 0
        try:
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM optimization_proposals WHERE status = 'PENDING';"
            ).fetchone()
            if row is not None:
                pending_l2 += int(row["cnt"] or 0)
        except Exception:
            pass
        try:
            cutoff_24h = (datetime.now(KST) - timedelta(hours=24)).isoformat(timespec="seconds")
            row = conn.execute(
                "SELECT COUNT(*) AS cnt FROM skus WHERE state = 'SOLD' AND sold_at >= ?;",
                (cutoff_24h,),
            ).fetchone()
            if row is not None:
                sold_locks_24h = int(row["cnt"] or 0)
        except Exception:
            pass
        markdowns_today = 0
        try:
            row = conn.execute(
                "SELECT detail_json FROM scheduler_checkpoints "
                "WHERE task_key = 'bunjang_auto_markdown_policy' LIMIT 1;"
            ).fetchone()
            if row is not None and row["detail_json"]:
                import json

                detail = json.loads(str(row["detail_json"]))
                if str(detail.get("last_run_date") or "") == datetime.now(KST).date().isoformat():
                    markdowns_today = int(detail.get("today_approved_count") or 0)
        except Exception:
            pass

    up_state = _get_up_state(request)
    briefing = build_executive_briefing(
        slot=slot,
        pnl=pnl,
        bunjang_up_credits=up_state,
        l1_actions_summary={
            "markdowns": markdowns_today,
            "sold_locks": sold_locks_24h,
            "free_ups": int(up_state.get("free_used_today") or 0),
        },
        pending_l2_count=pending_l2,
    )
    return {"ok": True, "briefing": briefing}

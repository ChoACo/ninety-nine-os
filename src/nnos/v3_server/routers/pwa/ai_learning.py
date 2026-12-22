"""Learning AI status, recommendations, optimization lifecycle, impact & copy routes."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from nnos.domain.entities import KST, kst_now, kst_now_iso
from nnos.domain.enums import SkuState
from nnos.intelligence.auto_markdown import (
    get_auto_markdown_policy,
    rollback_auto_markdown_batch,
    run_guardrailed_auto_markdown,
    update_auto_markdown_policy,
)
from nnos.intelligence.band_channel_recommender import BandChannelRecommender
from nnos.intelligence.band_market_pricer import BandLearnedPricer
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.optimization_ai_rewriter import OptimizationAiRewriter
from nnos.intelligence.optimization_impact import OptimizationImpactTracker
from nnos.intelligence.platform_copy_adapter import (
    build_all_platform_copies,
    build_platform_copy,
)
from nnos.ledger.optimization_repo import (
    OptimizationProposal,
    OptimizationProposalRepository,
)
from nnos.ledger.sku_repo import SkuRepository
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


class AiRewriteRequest(BaseModel):
    sku_id: str = Field(..., min_length=1)
    platform: str = Field(default="bunjang")


class ProposalApproveRequest(BaseModel):
    edited_payload: dict[str, Any] | None = None
    apply_immediately: bool = False


class ProposalRejectRequest(BaseModel):
    reason: str = Field(default="", max_length=200)


class ProposalBatchApproveRequest(BaseModel):
    proposal_ids: list[str] | None = None
    diagnosis_code: str | None = None
    limit: int = Field(default=20, ge=1, le=100)


class ProposalApplyRequest(BaseModel):
    proposal_ids: list[str] | None = None


class AutoMarkdownPolicyRequest(BaseModel):
    enabled: bool | None = None
    max_daily_count: int | None = Field(default=None, ge=1, le=30)
    max_discount_pct: float | None = Field(default=None, ge=5.0, le=15.0)
    exclude_high_end: bool | None = None
    exclude_off_season: bool | None = None


def _get_store_runtime(request: Request, store_id: str) -> tuple[Any, Any]:
    d = require_daemon(request)
    runtimes = getattr(d, "_runtimes", None) or {}
    rt = runtimes.get(store_id)
    db = getattr(rt, "db", None) if rt is not None else None
    if rt is None or db is None:
        raise HTTPException(status_code=404, detail=f"Store runtime not found: {store_id}")
    return rt, db


def _get_store_db(request: Request, store_id: str) -> Any:
    _rt, db = _get_store_runtime(request, store_id)
    return db


def _emit_optimization_changed(
    request: Request, store_id: str, action: str, detail: dict[str, Any] | None = None
) -> None:
    try:
        get_hub_cache().invalidate_store(store_id, hard=True)
    except Exception:
        pass
    try:
        event_bus = getattr(request.app.state, "event_bus", None)
        if event_bus is not None:
            event_bus.publish(
                "optimization_updated",
                store_id,
                {"action": action, **dict(detail or {})},
            )
    except Exception:
        pass


def _count_table(conn: sqlite3.Connection, table: str, where: str = "") -> int:
    try:
        sql = f"SELECT COUNT(*) AS cnt FROM {table}" + (f" WHERE {where}" if where else "")
        row = conn.execute(sql).fetchone()
        return int(row["cnt"] or 0) if row is not None else 0
    except sqlite3.OperationalError:
        return 0


def _sku_listed_days(sku: Any, now: datetime) -> int | None:
    attrs = getattr(sku, "attributes", None) or {}
    raw = str(
        attrs.get("bunjang_registered_at")
        or getattr(sku, "first_listed_at", "")
        or getattr(sku, "sourced_at", "")
        or ""
    ).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=KST)
        return max(0, (now.date() - parsed.astimezone(KST).date()).days)
    except ValueError:
        try:
            d = datetime.strptime(raw[:10], "%Y-%m-%d").date()
            return max(0, (now.date() - d).days)
        except ValueError:
            return None


def _band_sold_brand_stats(db: Any) -> dict[str, int]:
    stats: dict[str, int] = {}
    try:
        with db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT LOWER(TRIM(brand)) AS b, COUNT(*) AS cnt
                FROM band_market_posts
                WHERE is_sold = 1 AND COALESCE(TRIM(brand), '') != ''
                GROUP BY LOWER(TRIM(brand));
                """
            ).fetchall()
        for row in rows:
            b = str(row["b"] or "").strip()
            if b:
                stats[b] = int(row["cnt"] or 0)
    except Exception:
        pass
    return stats


def _serialize_proposal(prop: OptimizationProposal, sku: Any | None) -> dict[str, Any]:
    cur_price = int(
        (sku.base_list_price_krw if sku is not None else 0)
        or prop.current_payload.get("base_list_price_krw")
        or 0
    )
    raw_prop_price = prop.proposed_payload.get("base_list_price_krw")
    prop_price = (
        int(raw_prop_price)
        if isinstance(raw_prop_price, int) and not isinstance(raw_prop_price, bool)
        else cur_price
    )
    discount_pct = (
        round(((cur_price - prop_price) / cur_price) * 100.0, 1)
        if cur_price > 0 and prop_price < cur_price
        else 0.0
    )
    metrics = prop.current_payload.get("metrics")
    return {
        "proposal_id": prop.proposal_id,
        "sku_id": prop.sku_id,
        "sku_code": str(getattr(sku, "sku_code", "") or ""),
        "title": str(getattr(sku, "title", "") or prop.current_payload.get("title") or ""),
        "brand": str(getattr(sku, "brand", "") or ""),
        "category": str(getattr(sku, "category", "") or ""),
        "proposal_type": prop.proposal_type,
        "diagnosis_code": prop.diagnosis_code,
        "status": prop.status,
        "reason_text": prop.reason_text,
        "current_price_krw": cur_price,
        "proposed_price_krw": prop_price,
        "discount_pct": discount_pct,
        "metrics": dict(metrics) if isinstance(metrics, dict) else {},
        "current_payload": prop.current_payload,
        "proposed_payload": prop.proposed_payload,
        "rejected_reason": prop.rejected_reason,
        "created_at": prop.created_at,
        "resolved_at": prop.resolved_at,
    }


@router.get(
    "/api/stores/{store_id}/ai/learning-status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_learning_status(store_id: str, request: Request) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _collect() -> dict[str, Any]:
        with db.read_connection() as conn:
            counts = {
                "market_warehouse_listings": _count_table(conn, "market_warehouse_listings"),
                "band_market_posts": _count_table(conn, "band_market_posts"),
                "historical_sale_records": _count_table(conn, "historical_sale_records"),
                "sale_outcomes": _count_table(conn, "sale_outcomes"),
                "optimization_proposals_pending": _count_table(
                    conn, "optimization_proposals", "status = 'PENDING'"
                ),
                "optimization_proposals_approved": _count_table(
                    conn, "optimization_proposals", "status = 'APPROVED'"
                ),
                "optimization_proposals_applied": _count_table(
                    conn, "optimization_proposals", "status = 'APPLIED'"
                ),
                "optimization_proposals_total": _count_table(conn, "optimization_proposals"),
            }
        total_records = (
            counts["market_warehouse_listings"]
            + counts["band_market_posts"]
            + counts["historical_sale_records"]
            + counts["sale_outcomes"]
        )
        return {
            "store_id": store_id,
            "counts": counts,
            "total_learning_records": total_records,
            "auto_markdown": get_auto_markdown_policy(db),
        }

    return dict(call_daemon(_collect))


@router.get(
    "/api/stores/{store_id}/ai/recommendations",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_recommendations(
    store_id: str,
    request: Request,
    limit: int = Query(default=20, ge=1, le=100),
    diagnose: bool = Query(default=False),
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _compute() -> dict[str, Any]:
        now = kst_now()
        if diagnose:
            OptimizationAdvisor(db, now=now).diagnose()

        sku_repo = SkuRepository(db)
        prop_repo = OptimizationProposalRepository(db)
        skus = (
            sku_repo.list_by_state(SkuState.LISTED)
            + sku_repo.list_by_state(SkuState.ROTATING)
            + sku_repo.list_by_state(SkuState.ANALYZED)
        )[:limit]

        pricer = BandLearnedPricer(db)
        try:
            pricer.prepare(skus)
        except Exception:
            pass
        recommender = BandChannelRecommender()
        brand_stats = _band_sold_brand_stats(db)

        pending_by_sku: dict[str, list[dict[str, Any]]] = {}
        try:
            for prop in prop_repo.list_proposals(status="PENDING"):
                pending_by_sku.setdefault(prop.sku_id, []).append(
                    {
                        "proposal_id": prop.proposal_id,
                        "diagnosis_code": prop.diagnosis_code,
                        "proposal_type": prop.proposal_type,
                        "reason_text": prop.reason_text,
                        "proposed_payload": prop.proposed_payload,
                    }
                )
        except Exception:
            pass

        items: list[dict[str, Any]] = []
        for sku in skus:
            listed_days = _sku_listed_days(sku, now)
            raw_views = sku.attributes.get("bunjang_views")
            views = (
                raw_views
                if isinstance(raw_views, int) and not isinstance(raw_views, bool) and raw_views >= 0
                else None
            )
            rec = recommender.recommend(
                sku,
                bunjang_listed_days=listed_days,
                bunjang_views=views,
                band_sold_brand_stats=brand_stats,
            )
            learned_rec = None
            try:
                learned_rec = pricer.recommend(sku, min_price_krw=5_000)
            except Exception:
                learned_rec = None
            items.append(
                {
                    "sku_id": sku.sku_id,
                    "sku_code": sku.sku_code,
                    "title": sku.title,
                    "brand": sku.brand,
                    "current_price_krw": int(sku.base_list_price_krw or 0),
                    "listed_days": listed_days,
                    "bunjang_views": views,
                    "band_recommended_price_krw": (
                        int(learned_rec.price_krw) if learned_rec is not None else None
                    ),
                    "band_confidence": (
                        float(learned_rec.confidence) if learned_rec is not None else 0.0
                    ),
                    "band_rationale": (
                        str(learned_rec.rationale) if learned_rec is not None else ""
                    ),
                    "band_learned": bool(learned_rec.learned) if learned_rec is not None else False,
                    "channel_recommendation": rec.kind.name,
                    "channel_badge": rec.badge_text,
                    "channel_reason": rec.reason,
                    "proposals": pending_by_sku.get(sku.sku_id, []),
                }
            )
        return {"store_id": store_id, "count": len(items), "items": items}

    return dict(call_daemon(_compute))


@router.get(
    "/api/stores/{store_id}/ai/proposals",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_list_proposals(
    store_id: str,
    request: Request,
    status: str = Query(default="PENDING"),
    diagnosis_code: str = Query(default=""),
    limit: int = Query(default=50, ge=1, le=200),
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _list() -> dict[str, Any]:
        repo = OptimizationProposalRepository(db)
        sku_repo = SkuRepository(db)
        norm_status = status.strip().upper()
        props = (
            repo.list_proposals(None)
            if norm_status in {"", "ALL"}
            else repo.list_proposals(norm_status)
        )
        diag_filter = diagnosis_code.strip().upper()
        if diag_filter:
            props = [p for p in props if p.diagnosis_code == diag_filter]
        total_filtered = len(props)
        sliced = props[:limit]
        items = [_serialize_proposal(p, sku_repo.get_sku(p.sku_id)) for p in sliced]
        counts = repo.status_counts()
        by_diagnosis: dict[str, int] = {}
        for p in repo.list_proposals("PENDING"):
            by_diagnosis[p.diagnosis_code] = by_diagnosis.get(p.diagnosis_code, 0) + 1
        return {
            "store_id": store_id,
            "status_filter": norm_status or "ALL",
            "status_counts": counts,
            "pending_by_diagnosis": by_diagnosis,
            "total": total_filtered,
            "count": len(items),
            "items": items,
            "auto_markdown": get_auto_markdown_policy(db),
        }

    return dict(call_daemon(_list))


@router.post(
    "/api/stores/{store_id}/ai/proposals/diagnose",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_run_diagnose(
    store_id: str,
    request: Request,
    ignore_recent_modified: bool = Query(default=False),
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _run() -> dict[str, Any]:
        created = OptimizationAdvisor(db).diagnose(
            ignore_recent_modified=ignore_recent_modified
        )
        counts = OptimizationProposalRepository(db).status_counts()
        return {
            "ok": True,
            "store_id": store_id,
            "created_count": len(created),
            "status_counts": counts,
        }

    res = dict(call_daemon(_run))
    _emit_optimization_changed(request, store_id, "diagnose", {"created": res["created_count"]})
    return res


@router.post(
    "/api/stores/{store_id}/ai/proposals/{proposal_id}/approve",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_approve_proposal(
    store_id: str,
    proposal_id: str,
    body: ProposalApproveRequest,
    request: Request,
) -> dict[str, Any]:
    rt, db = _get_store_runtime(request, store_id)

    def _approve() -> dict[str, Any]:
        res = rt.approve_optimization_proposal(
            proposal_id,
            edited_payload=body.edited_payload,
            apply_immediately=body.apply_immediately,
        )
        prop = res.get("proposal")
        sku = SkuRepository(db).get_sku(str(res.get("sku_id") or ""))
        return {
            "ok": True,
            "store_id": store_id,
            "proposal_id": proposal_id,
            "sku_id": res.get("sku_id"),
            "applied": bool(res.get("applied")),
            "proposal": _serialize_proposal(prop, sku) if prop is not None else None,
            "apply_result": res.get("apply_result"),
        }

    try:
        out = dict(call_daemon(_approve))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _emit_optimization_changed(
        request, store_id, "approve_proposal", {"proposal_id": proposal_id}
    )
    return out


@router.post(
    "/api/stores/{store_id}/ai/proposals/{proposal_id}/reject",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_reject_proposal(
    store_id: str,
    proposal_id: str,
    body: ProposalRejectRequest,
    request: Request,
) -> dict[str, Any]:
    rt, _db = _get_store_runtime(request, store_id)

    def _reject() -> dict[str, Any]:
        prop = rt.reject_optimization_proposal(proposal_id, body.reason)
        return {
            "ok": True,
            "store_id": store_id,
            "proposal_id": prop.proposal_id,
            "status": prop.status,
            "rejected_reason": prop.rejected_reason,
        }

    try:
        out = dict(call_daemon(_reject))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _emit_optimization_changed(
        request, store_id, "reject_proposal", {"proposal_id": proposal_id}
    )
    return out


@router.post(
    "/api/stores/{store_id}/ai/proposals/{proposal_id}/rewrite",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_rewrite_proposal(
    store_id: str,
    proposal_id: str,
    request: Request,
) -> dict[str, Any]:
    rt, db = _get_store_runtime(request, store_id)

    def _rewrite() -> dict[str, Any]:
        res = rt.rewrite_optimization_proposal_with_ai(proposal_id)
        prop = res.get("proposal")
        sku = SkuRepository(db).get_sku(prop.sku_id) if prop is not None else None
        return {
            "ok": True,
            "store_id": store_id,
            "proposal_id": proposal_id,
            "engine": res.get("engine"),
            "model": res.get("model"),
            "used_llm": res.get("engine") == "openrouter",
            "summary": res.get("summary"),
            "proposal": _serialize_proposal(prop, sku) if prop is not None else None,
        }

    try:
        out = dict(call_daemon(_rewrite))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    _emit_optimization_changed(
        request, store_id, "rewrite_proposal", {"proposal_id": proposal_id}
    )
    return out


@router.post(
    "/api/stores/{store_id}/ai/proposals/approve-batch",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_approve_batch(
    store_id: str,
    body: ProposalBatchApproveRequest,
    request: Request,
) -> dict[str, Any]:
    rt, db = _get_store_runtime(request, store_id)

    def _batch() -> dict[str, Any]:
        repo = OptimizationProposalRepository(db)
        pending = repo.list_proposals("PENDING")
        if body.proposal_ids:
            wanted = set(body.proposal_ids)
            targets = [p for p in pending if p.proposal_id in wanted]
        elif body.diagnosis_code:
            diag = body.diagnosis_code.strip().upper()
            targets = [p for p in pending if p.diagnosis_code == diag]
        else:
            targets = pending
        targets = targets[: body.limit]
        approved_ids: list[str] = []
        failed: list[dict[str, str]] = []
        for prop in targets:
            try:
                rt.approve_optimization_proposal(prop.proposal_id, apply_immediately=False)
                approved_ids.append(prop.proposal_id)
            except Exception as exc:
                failed.append({"proposal_id": prop.proposal_id, "error": str(exc)})
        return {
            "ok": len(failed) == 0,
            "store_id": store_id,
            "approved_count": len(approved_ids),
            "approved_proposal_ids": approved_ids,
            "failed_count": len(failed),
            "failed": failed,
            "status_counts": repo.status_counts(),
        }

    out = dict(call_daemon(_batch))
    _emit_optimization_changed(
        request, store_id, "approve_batch", {"approved_count": out["approved_count"]}
    )
    return out


@router.post(
    "/api/stores/{store_id}/ai/proposals/apply",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_apply_approved(
    store_id: str,
    body: ProposalApplyRequest,
    request: Request,
) -> dict[str, Any]:
    rt, _db = _get_store_runtime(request, store_id)

    def _apply() -> dict[str, Any]:
        res = rt.apply_approved_optimization_proposals(body.proposal_ids)
        return {"ok": int(res.get("failed_count") or 0) == 0, "store_id": store_id, **res}

    out = dict(call_daemon(_apply))
    _emit_optimization_changed(
        request, store_id, "apply_proposals", {"applied_count": out.get("applied_count", 0)}
    )
    return out


@router.get(
    "/api/stores/{store_id}/ai/impact",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_impact_summary(
    store_id: str,
    request: Request,
    limit: int = Query(default=30, ge=1, le=100),
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _impact() -> dict[str, Any]:
        tracker = OptimizationImpactTracker(db, now=kst_now())
        summary = tracker.summarize()
        sku_repo = SkuRepository(db)
        rows = []
        for imp in list(summary.by_proposal_id.values())[:limit]:
            sku = sku_repo.get_sku(imp.sku_id)
            rows.append(
                {
                    "proposal_id": imp.proposal_id,
                    "sku_id": imp.sku_id,
                    "title": str(getattr(sku, "title", "") or imp.sku_id),
                    "days_since_applied": imp.days_since_applied,
                    "views_before": imp.views_before,
                    "views_after": imp.views_after,
                    "delta_views": imp.delta_views,
                    "daily_views_before": imp.daily_views_before,
                    "daily_views_after": imp.daily_views_after,
                    "likes_before": imp.likes_before,
                    "likes_after": imp.likes_after,
                    "delta_likes": imp.delta_likes,
                    "price_before_krw": imp.price_before_krw,
                    "price_after_krw": imp.price_after_krw,
                    "sold_after_applied": imp.sold_after_applied,
                    "verdict": imp.verdict,
                    "verdict_label": imp.verdict_label(),
                }
            )
        return {
            "store_id": store_id,
            "total_applied": summary.total_applied,
            "sold_count": summary.sold_count,
            "improved_count": summary.improved_count,
            "monitoring_count": summary.monitoring_count,
            "flat_count": summary.flat_count,
            "avg_view_delta": summary.avg_view_delta,
            "avg_like_delta": summary.avg_like_delta,
            "conversion_rate_pct": summary.conversion_rate_pct,
            "items": rows,
        }

    return dict(call_daemon(_impact))


@router.get(
    "/api/stores/{store_id}/ai/auto-markdown",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_get_auto_markdown(store_id: str, request: Request) -> dict[str, Any]:
    db = _get_store_db(request, store_id)
    return {"store_id": store_id, "policy": call_daemon(lambda: get_auto_markdown_policy(db))}


@router.put(
    "/api/stores/{store_id}/ai/auto-markdown",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_update_auto_markdown(
    store_id: str,
    body: AutoMarkdownPolicyRequest,
    request: Request,
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)
    payload = body.model_dump(exclude_none=True)
    policy = call_daemon(lambda: update_auto_markdown_policy(db, payload))
    _emit_optimization_changed(
        request, store_id, "auto_markdown_policy", {"enabled": policy["enabled"]}
    )
    return {"ok": True, "store_id": store_id, "policy": policy}


@router.post(
    "/api/stores/{store_id}/ai/auto-markdown/run",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_run_auto_markdown(store_id: str, request: Request) -> dict[str, Any]:
    rt, db = _get_store_runtime(request, store_id)
    res = dict(call_daemon(lambda: run_guardrailed_auto_markdown(db, rt)))
    _emit_optimization_changed(
        request, store_id, "auto_markdown_run", {"approved_count": res.get("approved_count", 0)}
    )
    return {"ok": True, "store_id": store_id, **res}


@router.post(
    "/api/stores/{store_id}/ai/auto-markdown/rollback",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_rollback_auto_markdown(
    store_id: str,
    request: Request,
    batch_id: str | None = Query(default=None),
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)
    res = dict(call_daemon(lambda: rollback_auto_markdown_batch(db, batch_id=batch_id)))
    _emit_optimization_changed(
        request,
        store_id,
        "auto_markdown_rollback",
        {"restored_count": res.get("restored_count", 0)},
    )
    return {"store_id": store_id, **res}


@router.get(
    "/api/stores/{store_id}/skus/{sku_id}/platform-copy",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_sku_platform_copy(
    store_id: str,
    sku_id: str,
    request: Request,
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _build() -> dict[str, Any]:
        sku = SkuRepository(db).get_sku(sku_id)
        if sku is None:
            raise HTTPException(status_code=404, detail=f"SKU not found: {sku_id}")
        plain = store_id.strip().lower() == "damine"
        bundles = build_all_platform_copies(sku, plain_description=plain)
        return {
            "store_id": store_id,
            "sku_id": sku.sku_id,
            "copies": {
                ch: {
                    "channel": b.channel,
                    "title": b.title,
                    "body": b.body,
                    "price_krw": b.price_krw,
                    "plain_description": b.plain_description,
                }
                for ch, b in bundles.items()
            },
        }

    return dict(call_daemon(_build))


@router.post(
    "/api/stores/{store_id}/ai/rewrite",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_ai_rewrite(
    store_id: str,
    body: AiRewriteRequest,
    request: Request,
) -> dict[str, Any]:
    db = _get_store_db(request, store_id)

    def _rewrite() -> dict[str, Any]:
        sku = SkuRepository(db).get_sku(body.sku_id)
        if sku is None:
            raise HTTPException(status_code=404, detail=f"SKU not found: {body.sku_id}")

        prop_repo = OptimizationProposalRepository(db)
        pending = [
            p
            for p in prop_repo.list_proposals(status="PENDING")
            if p.sku_id == sku.sku_id
        ]
        proposal = (
            pending[0]
            if pending
            else OptimizationProposal(
                proposal_id=f"adhoc-{sku.sku_id}",
                sku_id=sku.sku_id,
                proposal_type="COMBINED",
                diagnosis_code="LOW_EXPOSURE",
                reason_text="검색 노출·클릭 전환 최적화",
                current_payload={"title": sku.title, "description": sku.description},
                proposed_payload={
                    "title": sku.title,
                    "description": sku.description,
                    "hashtags": sku.attributes.get("hashtags", []),
                },
                status="PENDING",
                rejected_reason="",
                created_at=kst_now_iso(),
                resolved_at=None,
            )
        )
        rewritten = OptimizationAiRewriter().rewrite(proposal, sku)
        platform = body.platform.strip().lower()
        band_copy = None
        if platform == "band":
            bundle = build_platform_copy(
                sku,
                channel="BAND",
                plain_description=(store_id.strip().lower() == "damine"),
                price_override_krw=int(sku.band_list_price_krw or 5_000),
            )
            band_copy = {"title": bundle.title, "body": bundle.body, "price_krw": bundle.price_krw}
        return {
            "store_id": store_id,
            "sku_id": sku.sku_id,
            "platform": platform,
            "title": rewritten.title,
            "hashtags": rewritten.hashtags,
            "description": rewritten.description,
            "engine": rewritten.engine,
            "model": rewritten.model,
            "summary": rewritten.summary,
            "source": rewritten.engine,
            "used_llm": rewritten.engine == "openrouter",
            "band_caption": band_copy,
        }

    return dict(call_daemon(_rewrite))

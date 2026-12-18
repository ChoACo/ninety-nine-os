"""Learning AI status, recommendations, and copy-rewrite routes."""

from __future__ import annotations

import sqlite3
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import SkuState
from nnos.intelligence.band_channel_recommender import BandChannelRecommender
from nnos.intelligence.band_market_pricer import BandLearnedPricer
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.optimization_ai_rewriter import OptimizationAiRewriter
from nnos.intelligence.platform_copy_adapter import build_platform_copy
from nnos.ledger.optimization_repo import (
    OptimizationProposal,
    OptimizationProposalRepository,
)
from nnos.ledger.sku_repo import SkuRepository
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


class AiRewriteRequest(BaseModel):
    sku_id: str = Field(..., min_length=1)
    platform: str = Field(default="bunjang")


def _get_store_db(request: Request, store_id: str) -> Any:
    d = require_daemon(request)
    runtimes = getattr(d, "_runtimes", None) or {}
    rt = runtimes.get(store_id)
    db = getattr(rt, "db", None) if rt is not None else None
    if db is None:
        raise HTTPException(status_code=404, detail=f"Store runtime not found: {store_id}")
    return db


def _count_table(conn: sqlite3.Connection, table: str, where: str = "") -> int:
    try:
        sql = f"SELECT COUNT(*) AS cnt FROM {table}" + (f" WHERE {where}" if where else "")
        row = conn.execute(sql).fetchone()
        return int(row["cnt"] or 0) if row is not None else 0
    except sqlite3.OperationalError:
        return 0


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
        if diagnose:
            OptimizationAdvisor(db).diagnose()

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
            rec = recommender.recommend(sku)
            learned_rec = None
            try:
                learned_rec = pricer.recommend(sku, floor_krw=5_000)
            except Exception:
                learned_rec = None
            items.append(
                {
                    "sku_id": sku.sku_id,
                    "sku_code": sku.sku_code,
                    "title": sku.title,
                    "brand": sku.brand,
                    "current_price_krw": int(sku.base_list_price_krw or 0),
                    "band_recommended_price_krw": (
                        int(learned_rec.recommended_price_krw)
                        if learned_rec is not None
                        else None
                    ),
                    "band_confidence": (
                        float(learned_rec.confidence) if learned_rec is not None else 0.0
                    ),
                    "band_rationale": (
                        str(learned_rec.rationale) if learned_rec is not None else ""
                    ),
                    "channel_recommendation": rec.kind.name,
                    "channel_badge": rec.badge_text,
                    "channel_reason": rec.reason,
                    "proposals": pending_by_sku.get(sku.sku_id, []),
                }
            )
        return {"store_id": store_id, "count": len(items), "items": items}

    return dict(call_daemon(_compute))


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
            "source": getattr(rewritten, "source", "deterministic"),
            "used_llm": getattr(rewritten, "source", "") == "llm",
            "band_caption": band_copy,
        }

    return dict(call_daemon(_rewrite))

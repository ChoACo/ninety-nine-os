"""PR-82: 3-Stage AI Price & Exposure Optimization Engine tests."""

from __future__ import annotations

import ast
import json
from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.optimization_ai_rewriter import OptimizationAiRewriter
from nnos.intelligence.optimization_impact import OptimizationImpactTracker
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.sku_repo import SkuRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr82.db")
    db.migrate()
    return db


def test_stage1_live_warehouse_requery_and_ctr_in_advisor(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    now = datetime(2026, 12, 15, 14, 0, 0, tzinfo=KST)
    wh = MarketWarehouseRepository(db)
    # Seed 4 SOLD comparables for Nike jacket around 30,000 KRW
    wh.upsert_listings(
        [
            {
                "platform": "bunjang",
                "remote_key": f"bj-{i}",
                "title": f"나이키 자켓 {i}",
                "price_krw": p,
                "status": "SOLD",
            }
            for i, p in enumerate((28_000, 30_000, 32_000, 30_000), start=1)
        ],
        brand_key="Nike",
        category_key="아우터 > 자켓",
        gender_target=GenderTarget.MEN,
        is_kids=False,
        now=now.isoformat(),
    )

    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="NN-PR82-WH",
            content_uid="uid-pr82-wh",
            title="[L] Nike 자켓",
            brand="Nike",
            category="아우터 > 자켓",
            size="L",
            gender_target=GenderTarget.MEN,
            base_list_price_krw=50_000,
            state=SkuState.LISTED,
            attributes={
                "market_tier": "MAINSTREAM",
                "bunjang_registered_at": "2026-11-25",
                "bunjang_views": 80,
                "bunjang_likes": 4,
            },
        )
        listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="pid-pr82-1",
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=50_000,
            published_at="2026-11-25T10:00:00+09:00",
        )

    advisor = OptimizationAdvisor(db, now=now)
    proposals = advisor.diagnose(ignore_recent_modified=True)
    assert len(proposals) == 1
    prop = proposals[0]
    metrics = prop.current_payload["metrics"]
    assert metrics["like_rate_pct"] == 5.0
    assert metrics["warehouse_signal"]["market_median_krw"] == 30_000
    assert metrics["warehouse_signal"]["sold_count"] == 4
    # Midpoint between 50,000 and 30,000 = 40,000, capped at 15% max drop (43,000)
    assert prop.proposed_payload["base_list_price_krw"] == 43_000
    assert "시세DB 4건(판매 4건) 중앙값 ₩30,000" in prop.reason_text
    assert "찜전환율 5.0%" in prop.reason_text


def test_stage2_hybrid_ai_rewriter_llm_and_local_fallback(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    opt_repo = OptimizationProposalRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="NN-PR82-AI",
            content_uid="uid-pr82-ai",
            title="Polo 맨투맨",
            brand="Polo Ralph Lauren",
            category="상의 > 맨투맨",
            size="L",
            material="면 100%",
            description="깨끗한 상품입니다.",
            base_list_price_krw=49_000,
            state=SkuState.LISTED,
            attributes={"hashtags": ["폴로"], "condition_signals": ["사용감 적음"]},
        )
    prop = opt_repo.upsert_pending_proposal(
        sku_id=sku.sku_id,
        proposal_type="COMBINED",
        diagnosis_code="LOW_CONVERSION",
        reason_text="조회 대비 전환 낮음",
        current_payload={"title": sku.title, "description": sku.description, "hashtags": ["폴로"]},
        proposed_payload={"title": sku.title, "description": sku.description, "hashtags": ["폴로"]},
    )

    # 1) Mocked OpenRouter JSON response
    def fake_llm(_prompt: str) -> str:
        return json.dumps(
            {
                "title": "[L] 폴로 랄프로렌 블랙 코튼 맨투맨",
                "hashtags": ["폴로랄프로렌", "폴로맨투맨", "남성맨투맨", "빈티지", "데일리"],
                "description": "[핵심 포인트] 폴로 랄프로렌 정품 면 100% L사이즈 맨투맨입니다.",
            },
            ensure_ascii=False,
        )

    ai_res = OptimizationAiRewriter(llm_caller=fake_llm).rewrite(prop, sku)
    assert ai_res.engine == "openrouter"
    assert "블랙" not in ai_res.title  # color words stripped cleanly
    assert len(ai_res.hashtags) == 5
    assert "핵심 포인트" in ai_res.description

    # 2) Offline / fallback deterministic Korean rewriter
    fallback_res = OptimizationAiRewriter(llm_caller=lambda _p: "").rewrite(prop, sku)
    assert fallback_res.engine == "local_rule_fallback"
    assert "[핵심 구매 포인트]" in fallback_res.description
    assert "사용감 적음" in fallback_res.description
    assert len(fallback_res.hashtags) >= 2

    # 3) Persist rewrite onto PENDING proposal via repository
    updated = opt_repo.update_pending_proposed_payload(
        prop.proposal_id,
        {
            "title": ai_res.title,
            "hashtags": ai_res.hashtags,
            "description": ai_res.description,
        },
        reason_suffix=ai_res.summary,
    )
    assert updated.status == "PENDING"
    assert updated.proposed_payload["title"] == ai_res.title
    assert ai_res.summary in updated.reason_text


def test_stage3_before_after_7day_impact_tracker(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    now = datetime(2026, 12, 15, 14, 0, 0, tzinfo=KST)
    sku_repo = SkuRepository(db)
    opt_repo = OptimizationProposalRepository(db)

    with db.write_transaction():
        sku_sold = sku_repo.create_sku(
            sku_code="NN-IMP-1",
            content_uid="uid-imp-1",
            title="판매완료 상품",
            base_list_price_krw=35_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=35_000,
            attributes={"bunjang_views": 90, "bunjang_likes": 5},
        )
        sku_improved = sku_repo.create_sku(
            sku_code="NN-IMP-2",
            content_uid="uid-imp-2",
            title="반응상승 상품",
            base_list_price_krw=42_000,
            state=SkuState.LISTED,
            attributes={"bunjang_views": 65, "bunjang_likes": 4},
        )
        sku_flat = sku_repo.create_sku(
            sku_code="NN-IMP-3",
            content_uid="uid-imp-3",
            title="보합 상품",
            base_list_price_krw=28_000,
            state=SkuState.LISTED,
            attributes={"bunjang_views": 31, "bunjang_likes": 0},
        )

    for sku, v0, l0, days_ago in (
        (sku_sold, 40, 1, 4),
        (sku_improved, 30, 1, 3),
        (sku_flat, 30, 0, 10),
    ):
        p = opt_repo.upsert_pending_proposal(
            sku_id=sku.sku_id,
            proposal_type="PRICE",
            diagnosis_code="PRICE_RESISTANCE",
            reason_text="가격 저항",
            current_payload={
                "base_list_price_krw": sku.base_list_price_krw + 5_000,
                "metrics": {"age_days": 20, "views": v0, "likes": l0},
            },
            proposed_payload={"base_list_price_krw": sku.base_list_price_krw},
        )
        opt_repo.approve_proposal(p.proposal_id)
        applied_iso = (now - timedelta(days=days_ago)).isoformat()
        opt_repo.mark_applied(
            p.proposal_id,
            baseline={"views": v0, "likes": l0, "price_krw": sku.base_list_price_krw + 5_000},
        )
        # Backdate applied_at + resolved_at for deterministic elapsed days
        with db.write_transaction() as conn:
            row = conn.execute(
                "SELECT current_payload_json FROM optimization_proposals WHERE proposal_id = ?;",
                (p.proposal_id,),
            ).fetchone()
            payload = json.loads(row["current_payload_json"])
            payload["applied_baseline"]["applied_at"] = applied_iso
            conn.execute(
                "UPDATE optimization_proposals SET current_payload_json = ?, resolved_at = ? "
                "WHERE proposal_id = ?;",
                (json.dumps(payload, ensure_ascii=False), applied_iso, p.proposal_id),
            )

    summary = OptimizationImpactTracker(db, now=now).summarize()
    assert summary.total_applied == 3
    assert summary.sold_count == 1
    assert summary.improved_count == 1
    assert summary.flat_count == 1
    assert summary.conversion_rate_pct == 33.3
    assert summary.avg_view_delta > 0


def test_stage4_ui_and_app_wiring_ast() -> None:
    oc_src = (REPO_ROOT / "src/nnos/hud/views/optimization_center.py").read_text(encoding="utf-8")
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    ast.parse(oc_src)
    ast.parse(app_src)
    assert "ai_rewrite_button" in oc_src
    assert "✨ AI 문구·제목 리라이팅" in oc_src
    assert "impact_banner_label" in oc_src
    assert "적용 전후 성과 추적" in oc_src
    assert "rewrite_optimization_proposal_with_ai" in app_src

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.entities import KST, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _create_active_listing(
    db: LedgerDatabase,
    *,
    suffix: str,
    now: datetime,
    age_days: int,
    price: int = 30_000,
    views: int | None = 0,
    likes: int | None = None,
    tier: str = "NON_MAINSTREAM",
    season: str = "ALL_SEASON",
    defer: bool = False,
    modified_days_ago: int | None = None,
    tags: list[str] | None = None,
) -> str:
    uow = LedgerUnitOfWork(db)
    sku = uow.register_sku(
        sku_code=f"NN-OPT-{suffix}",
        content_uid=f"opt-content-{suffix}",
        title=f"[M] Brand {suffix} 자켓",
        brand="Brand",
        size="M",
        category="자켓",
        base_list_price_krw=price,
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.PHOTOGRAPHED,
        event_type="TEST_PHOTOGRAPHED",
        actor="optimization_test",
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.ANALYZED,
        event_type="TEST_ANALYZED",
        actor="optimization_test",
    )
    uow.transition_sku_state(
        sku.sku_id,
        SkuState.LISTED,
        event_type="TEST_LISTED",
        actor="optimization_test",
    )
    registered = (now - timedelta(days=age_days)).date().isoformat()
    modified = (
        (now - timedelta(days=modified_days_ago)).date().isoformat()
        if modified_days_ago is not None
        else "2026-11-01"
    )
    attributes = {
        "hashtags": tags if tags is not None else ["기존태그"],
        "bunjang_registered_at": registered,
        "bunjang_modified_at": modified,
        "bunjang_views": views,
        "bunjang_likes": likes,
        "market_tier": tier,
        "garment_season": season,
        "defer_markdown_until_season": defer,
    }
    current = SkuRepository(db).get_sku(sku.sku_id)
    assert current is not None
    SkuRepository(db).update_sku(
        sku.sku_id,
        expected_lock_version=current.lock_version,
        attributes=attributes,
    )
    ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=f"remote-opt-{suffix}",
        listed_price_krw=price,
        listing_status=ListingStatus.ACTIVE,
        channel_payload={
            "bunjang_registered_at": registered,
            "bunjang_modified_at": modified,
            "bunjang_views": views,
            "bunjang_likes": likes,
        },
    )
    return sku.sku_id


def test_advisor_price_floor_search_only_high_end_hold_and_recent_edit_filter(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=KST)
    with LedgerDatabase(tmp_path / "advisor-matrix.sqlite3") as db:
        price_id = _create_active_listing(
            db,
            suffix="PRICE",
            now=now,
            age_days=7,
            price=17_000,
            views=35,
        )
        likes_only_id = _create_active_listing(
            db,
            suffix="LIKES-ONLY",
            now=now,
            age_days=8,
            price=30_000,
            views=None,
            likes=2,
        )
        exposure_id = _create_active_listing(
            db,
            suffix="EXPOSURE",
            now=now,
            age_days=7,
            price=40_000,
            views=2,
        )
        high_id = _create_active_listing(
            db,
            suffix="HIGH-SUMMER",
            now=now,
            age_days=12,
            price=80_000,
            views=45,
            likes=0,
            tier="HIGH_END",
            season="SUMMER",
            defer=True,
        )
        recent_id = _create_active_listing(
            db,
            suffix="RECENT-EDIT",
            now=now,
            age_days=15,
            views=90,
            modified_days_ago=2,
        )

        proposals = OptimizationAdvisor(db, now=now).diagnose()
        by_sku = {proposal.sku_id: proposal for proposal in proposals}

        assert by_sku[price_id].diagnosis_code == "PRICE_RESISTANCE"
        assert by_sku[price_id].proposed_payload["base_list_price_krw"] == 14_000
        assert by_sku[likes_only_id].diagnosis_code == "PRICE_RESISTANCE"
        assert by_sku[exposure_id].diagnosis_code == "LOW_EXPOSURE"
        assert by_sku[exposure_id].proposal_type in {"TITLE", "TAGS"}
        assert (
            by_sku[exposure_id].proposed_payload["base_list_price_krw"]
            == by_sku[exposure_id].current_payload["base_list_price_krw"]
        )
        assert by_sku[high_id].diagnosis_code == "LOW_CONVERSION"
        assert "description" in by_sku[high_id].proposed_payload
        assert (
            by_sku[high_id].proposed_payload["base_list_price_krw"]
            == by_sku[high_id].current_payload["base_list_price_krw"]
        )
        assert recent_id not in by_sku


def test_rejected_diagnosis_is_not_reproposed_for_fourteen_days(
    tmp_path: Path,
) -> None:
    now = kst_now()
    with LedgerDatabase(tmp_path / "advisor-reject.sqlite3") as db:
        sku_id = _create_active_listing(
            db,
            suffix="REJECT",
            now=now,
            age_days=9,
            price=30_000,
            views=40,
        )
        first = OptimizationAdvisor(db, now=now).diagnose()
        proposal = next(item for item in first if item.sku_id == sku_id)
        repository = OptimizationProposalRepository(db)
        repository.reject_proposal(proposal.proposal_id, "가격 인하를 원하지 않음")

        assert repository.is_recently_rejected(sku_id, proposal.diagnosis_code, within_days=14)
        assert OptimizationAdvisor(db, now=now + timedelta(days=10)).diagnose() == []


def test_forced_diagnosis_ignores_only_recent_modified_cooldown(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=KST)
    with LedgerDatabase(tmp_path / "advisor-forced-recent-edit.sqlite3") as db:
        sku_id = _create_active_listing(
            db,
            suffix="FORCED-OLD-REGISTRATION",
            now=now,
            age_days=30,
            views=45,
            likes=0,
            modified_days_ago=0,
        )

        proposals = OptimizationAdvisor(db, now=now).diagnose(
            ignore_recent_modified=True
        )

        assert any(proposal.sku_id == sku_id for proposal in proposals)
        assert OptimizationAdvisor(db, now=now).diagnose() == []


def test_applied_diagnosis_is_not_resurrected_by_forced_diagnosis(
    tmp_path: Path,
) -> None:
    now = kst_now()
    with LedgerDatabase(tmp_path / "advisor-applied.sqlite3") as db:
        sku_id = _create_active_listing(
            db,
            suffix="APPLIED",
            now=now,
            age_days=9,
            price=30_000,
            views=40,
        )
        repository = OptimizationProposalRepository(db)
        first = OptimizationAdvisor(db, now=now).diagnose()
        proposal = next(item for item in first if item.sku_id == sku_id)
        repository.approve_proposal(proposal.proposal_id)
        repository.mark_applied(proposal.proposal_id)
        assert repository.is_recently_applied(
            sku_id, proposal.diagnosis_code, within_days=14
        )

        assert (
            OptimizationAdvisor(db, now=now + timedelta(days=1)).diagnose(
                ignore_recent_modified=True
            )
            == []
        )
        assert repository.list_proposals("PENDING") == []
        stored = repository.get_proposal(proposal.proposal_id)
        assert stored is not None and stored.status == "APPLIED"

        reproposed = OptimizationAdvisor(
            db, now=now + timedelta(days=15)
        ).diagnose(ignore_recent_modified=True)
        assert any(item.sku_id == sku_id for item in reproposed)
        assert len(repository.list_proposals("PENDING")) == 1


def test_advisor_uses_370_sale_benchmark_for_wait_price_and_reason(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=KST)
    with LedgerDatabase(tmp_path / "advisor-learned-benchmark.sqlite3") as db:
        outcome_ids = [
            _create_active_listing(
                db,
                suffix=f"LEARNED-{index}",
                now=now,
                age_days=30,
                price=42_000,
                views=20,
            )
            for index in range(2)
        ]
        outcomes = SaleOutcomeRepository(db)
        for sku_id in outcome_ids:
            outcomes.upsert_sale_outcome(
                sku_id=sku_id,
                channel_code="BUNJANG",
                initial_list_price_krw=42_000,
                final_sold_price_krw=34_000,
                sold_at="2026-11-01T12:00:00+09:00",
                source="MANUAL_CONFIRM",
                brand="Brand",
                category="자켓",
                market_tier="NON_MAINSTREAM",
                days_to_sell=12,
                views_at_sale=10,
            )

        history = HistoricalSaleRepository(db)
        for index in range(368):
            history.insert_if_absent(
                external_order_id=f"bench-{index}",
                raw_title=f"Brand 자켓 학습 {index}",
                sold_price_krw=34_000,
                sold_at="2026-11-01T12:00:00+09:00",
                sold_month=11,
                brand="Brand",
                category="자켓",
                market_tier="NON_MAINSTREAM",
                days_to_sell=12,
                views_at_sale=10,
            )

        sku_id = _create_active_listing(
            db,
            suffix="LEARNED-TARGET",
            now=now,
            age_days=22,
            price=42_000,
            views=13,
            likes=0,
        )

        proposal = next(
            item for item in OptimizationAdvisor(db, now=now).diagnose() if item.sku_id == sku_id
        )

        assert proposal.diagnosis_code == "PRICE_RESISTANCE"
        assert proposal.proposed_payload["base_list_price_krw"] == 38_000
        assert "우리 상점 과거 370건 중앙값 34,000원" in proposal.reason_text
        assert "평균 12일 판매 기준" in proposal.reason_text
        assert "평균 판매 조회 10회" in proposal.reason_text
        assert "현재 22일차 42,000원 → 38,000원 조정 제안" in proposal.reason_text


def test_advisor_honors_learned_sale_delay_before_markdown(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 10, 12, tzinfo=KST)
    with LedgerDatabase(tmp_path / "advisor-learned-delay.sqlite3") as db:
        ids = [
            _create_active_listing(
                db,
                suffix=f"DELAY-SALE-{index}",
                now=now,
                age_days=40,
                price=40_000,
                views=10,
            )
            for index in range(3)
        ]
        outcomes = SaleOutcomeRepository(db)
        for sku_id in ids:
            outcomes.upsert_sale_outcome(
                sku_id=sku_id,
                channel_code="BUNJANG",
                initial_list_price_krw=40_000,
                final_sold_price_krw=38_000,
                sold_at="2026-11-01T12:00:00+09:00",
                source="MANUAL_CONFIRM",
                brand="Brand",
                category="자켓",
                market_tier="NON_MAINSTREAM",
                days_to_sell=30,
                views_at_sale=8,
            )
        target = _create_active_listing(
            db,
            suffix="DELAY-TARGET",
            now=now,
            age_days=15,
            price=42_000,
            views=20,
            likes=0,
        )

        proposals = OptimizationAdvisor(db, now=now).diagnose()

        assert all(item.sku_id != target for item in proposals)

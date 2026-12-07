from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import (
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    _calculate_statistics,
)
from nnos.intelligence.pricing_engine_v2 import (
    calculate_price_v2,
    estimate_nobrand_fair_price_krw,
    size_liquidity_factor,
)
from nnos.intelligence.sales_learner import SalesPricingLearner
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository


def test_market_percentiles_use_listing_weights_and_preserve_order() -> None:
    now = time.time()
    listings = [
        MarketListing(
            f"high similarity {index}",
            price,
            ListingStatus.AVAILABLE,
            updated_at_ts=now,
            visual_similarity=0.92,
        )
        for index, price in enumerate((13_000, 14_000))
    ]
    listings.extend(
        MarketListing(
            f"low similarity {index}",
            price,
            ListingStatus.AVAILABLE,
            updated_at_ts=now,
            visual_similarity=0.45,
        )
        for index, price in enumerate((10_000, 11_000, 12_000))
    )

    estimate = _calculate_statistics(
        listings,
        query="jacket",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )

    assert estimate.p50_krw > 12_000
    assert estimate.median_krw == estimate.p50_krw
    assert estimate.min_krw <= estimate.p25_krw <= estimate.p50_krw
    assert estimate.p50_krw <= estimate.p75_krw <= estimate.max_krw


def test_ask_only_bubble_adjustment_is_tiered_and_not_duplicated() -> None:
    estimate = BunjangPriceEstimate(
        median_krw=100_000,
        p25_krw=80_000,
        p50_krw=100_000,
        p75_krw=120_000,
        sample_count=5,
        sold_count=0,
    )
    common = {
        "estimate": estimate,
        "size": "M",
        "gender_target": GenderTarget.UNISEX,
        "visual_condition_grade": "A",
        "garment_season": "ALL_SEASON",
        "now": datetime(2026, 6, 15, tzinfo=KST),
    }
    mainstream = calculate_price_v2(**common, brand="Unknown", market_tier="MAINSTREAM")
    high_end = calculate_price_v2(**common, brand="WOOYOUNGMI", market_tier="HIGH_END")
    sold_sample = calculate_price_v2(
        **{
            **common,
            "estimate": BunjangPriceEstimate(
                median_krw=100_000,
                p25_krw=80_000,
                p50_krw=100_000,
                p75_krw=120_000,
                sample_count=5,
                sold_count=1,
            ),
        },
        brand="Unknown",
        market_tier="MAINSTREAM",
    )

    assert mainstream.market_price_krw == 90_000
    assert "판매중 호가 전용 보정 0.90×" in str(mainstream.pricing_steps[0]["basis"])
    assert high_end.market_price_krw == 92_000
    assert "판매중 호가 전용 보정 0.92×" in str(high_end.pricing_steps[0]["basis"])
    assert sold_sample.market_price_krw == 100_000
    assert "판매중 호가 전용 보정" not in str(sold_sample.pricing_steps[0]["basis"])


def test_size_liquidity_distinguishes_upper_eu_from_trouser_inches() -> None:
    assert size_liquidity_factor("50", "MEN", "반팔 티셔츠") == 1.0
    assert size_liquidity_factor("50", "MEN", "") == 1.0
    assert size_liquidity_factor("40", "MEN", "데님 팬츠") == 0.90
    assert size_liquidity_factor("XXS", "UNISEX", "코트") == 0.90
    assert size_liquidity_factor("XXS", "WOMEN", "코트") == 0.92
    assert size_liquidity_factor("110", "UNISEX", "셔츠") == 1.0


def test_other_brands_historical_category_bucket_cannot_discount_daks_coat(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "pr-15-historical.sqlite3") as db:
        history = HistoricalSaleRepository(db)
        for index in range(5):
            history.insert_if_absent(
                external_order_id=f"OTHER-COAT-{index}",
                raw_title=f"타 브랜드 코트 {index}",
                brand="Other Brand",
                category="코트",
                market_tier="MAINSTREAM",
                sold_price_krw=39_000,
                sold_at=f"2026-11-{index + 1:02d}T10:00:00+09:00",
                sold_month=11,
            )

        result = SalesPricingLearner(db).learn(
            brand="닥스",
            category="코트",
            market_tier="MAINSTREAM",
            market_price_krw=95_000,
            current_month=12,
        )

    assert result.learned_multiplier == 1.0
    assert result.historical_sample_count == 0
    assert result.learned_basis == "none"


def test_nobrand_consumer_fair_price_reflects_material_design_and_condition() -> None:
    coat_price, coat_basis = estimate_nobrand_fair_price_krw(
        category="코트",
        material="울 100%, 핸드메이드",
        title="핸드메이드 울 코트",
        design_appeal="HIGH",
        visual_condition_grade="A+",
        ai_suggested_price_krw=38_000,
    )
    tee_price, tee_basis = estimate_nobrand_fair_price_krw(
        category="티셔츠",
        material="얇은 폴리에스터",
        title="얇은 폴리 반팔티",
        design_appeal="LOW",
        visual_condition_grade="B",
        ai_suggested_price_krw=6_000,
    )

    assert 30_000 <= coat_price <= 50_000
    assert 5_000 <= tee_price <= 8_000
    assert "소재" in coat_basis and "디자인" in coat_basis and "상태" in coat_basis
    assert "50:50" in tee_basis

    coat_result = calculate_price_v2(
        estimate=BunjangPriceEstimate(),
        brand="보세",
        size="FREE",
        gender_target=GenderTarget.WOMEN,
        visual_condition_grade="A+",
        market_tier="NON_MAINSTREAM",
        garment_season="ALL_SEASON",
        category="코트",
        material="울 100%, 핸드메이드",
        title="핸드메이드 울 코트",
        design_appeal="HIGH",
        ai_suggested_price_krw=38_000,
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert 30_000 <= coat_result.market_price_krw <= 50_000
    assert "보세 체감가 (품목·소재·디자인·상태 반영)" in str(coat_result.pricing_steps[0]["basis"])

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime

from nnos.domain.entities import KST
from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import BunjangPriceEstimate
from nnos.intelligence.openrouter_client import _normalize_visual_condition_fields
from nnos.intelligence.pricing_engine_v2 import (
    PublicWebRetailPriceClient,
    calculate_price_v2,
    resolve_market_tier,
    season_status_for_month,
    size_liquidity_factor,
)


def _market_estimate() -> BunjangPriceEstimate:
    return BunjangPriceEstimate(
        recommended_krw=40_000,
        median_krw=40_000,
        sample_count=5,
        sold_count=1,
        p25_krw=20_000,
        p50_krw=40_000,
        p75_krw=60_000,
        source="bunjang_live",
    )


def test_visual_condition_grade_maps_to_market_percentile() -> None:
    estimate = _market_estimate()
    recommendations = {
        grade: calculate_price_v2(
            estimate=estimate,
            brand="Unknown Label",
            size="M",
            gender_target=GenderTarget.MEN,
            visual_condition_grade=grade,
            market_tier="MAINSTREAM",
            garment_season="ALL_SEASON",
            now=datetime(2026, 6, 15, tzinfo=KST),
        )
        for grade in ("S", "A+", "A", "B", "C")
    }

    assert recommendations["S"].recommended_krw == 60_000
    assert recommendations["A+"].recommended_krw == 60_000
    assert recommendations["A"].recommended_krw == 40_000
    assert recommendations["B"].recommended_krw == 30_000
    assert recommendations["C"].recommended_krw == 20_000
    assert recommendations["S"].percentile_used == "P75"
    assert recommendations["B"].percentile_used == "P35"
    fallback = calculate_price_v2(
        estimate=replace(estimate, p75_krw=0),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A+",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert fallback.market_price_krw == 44_800


def test_extreme_p75_is_clamped_for_top_visual_grades_and_steps_are_recorded() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(
            median_krw=100_000,
            p25_krw=80_000,
            p50_krw=100_000,
            p75_krw=320_000,
            sample_count=12,
            sold_count=4,
            source="bunjang_live",
        ),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A+",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        learned_multiplier=1.05,
        learned_sample_count=6,
        learned_avg_days_to_sell=18.5,
        learned_basis="brand_category_tier",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )

    assert result.market_price_krw == round(100_000 * 1.35)
    assert result.percentile_used == "P75"
    assert result.recommended_krw == 142_000
    assert [step["stage"] for step in result.pricing_steps] == [
        "기준가",
        "사이즈 유동성",
        "계절성 · 3-Tier",
        "자체 판매학습",
        "신품가 앵커",
        "하한선 · 반올림",
    ]
    assert result.pricing_steps[0]["amount_krw"] == 135_000
    assert "이상 분포 방어" in str(result.pricing_steps[0]["basis"])
    assert result.pricing_steps[-1]["amount_krw"] == result.recommended_krw


def test_ask_to_sold_ratio_corrects_low_sold_share_market_anchor() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(
            median_krw=40_000,
            p25_krw=35_000,
            p50_krw=40_000,
            p75_krw=45_000,
            sample_count=8,
            sold_count=3,
            ask_to_sold_ratio=0.65,
            source="bunjang_live",
        ),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )

    assert result.market_price_krw == 26_000
    assert result.ask_to_sold_ratio == 0.65
    assert result.percentile_used == "P50·ASK_TO_SOLD"
    assert "보정 적용" in str(result.pricing_steps[0]["basis"])


def test_december_off_season_branches_by_market_tier() -> None:
    common = {
        "estimate": BunjangPriceEstimate(),
        "brand": "Unknown Label",
        "size": "M",
        "gender_target": GenderTarget.UNISEX,
        "visual_condition_grade": "A",
        "garment_season": "SUMMER",
        "llm_price_krw": 100_000,
        "now": datetime(2026, 12, 10, tzinfo=KST),
    }
    non_mainstream = calculate_price_v2(**common, market_tier="NON_MAINSTREAM")
    mainstream = calculate_price_v2(**common, market_tier="MAINSTREAM")
    high_end = calculate_price_v2(**common, market_tier="HIGH_END")

    assert season_status_for_month("WINTER", 12) == "PEAK"
    assert season_status_for_month("SUMMER", 12) == "OFF_SEASON"
    assert non_mainstream.recommended_krw == 85_000
    assert mainstream.recommended_krw == 100_000
    assert high_end.recommended_krw == 100_000
    assert high_end.defer_markdown_until_season is True
    assert mainstream.defer_markdown_until_season is False

    in_season = calculate_price_v2(
        estimate=BunjangPriceEstimate(),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.UNISEX,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="SUMMER",
        llm_price_krw=100_000,
        now=datetime(2026, 7, 10, tzinfo=KST),
    )
    assert in_season.season_status == "PEAK"
    assert in_season.recommended_krw == 105_000


def test_gender_specific_size_liquidity_factors() -> None:
    assert size_liquidity_factor("100", GenderTarget.MEN) == 1.0
    assert size_liquidity_factor("32", GenderTarget.MEN, "데님 팬츠") == 1.0
    assert size_liquidity_factor("XS", GenderTarget.MEN) == 0.9
    assert size_liquidity_factor("40", GenderTarget.MEN) == 0.9
    assert size_liquidity_factor("27이하", GenderTarget.MEN) == 0.9
    assert size_liquidity_factor("55", GenderTarget.WOMEN) == 1.0
    assert size_liquidity_factor("FREE", GenderTarget.WOMEN) == 1.0
    assert size_liquidity_factor("XXL", GenderTarget.WOMEN) == 0.92
    assert size_liquidity_factor("88", GenderTarget.WOMEN) == 0.92
    assert size_liquidity_factor("88이상", GenderTarget.WOMEN) == 0.92
    assert size_liquidity_factor("XS", GenderTarget.UNISEX) == 0.9


def test_retail_caps_and_failed_public_lookup_fall_back_without_interrupting() -> None:
    class TimeoutTransport:
        def __init__(self) -> None:
            self.calls = 0
            self.timeouts: list[float] = []

        def get_text(
            self,
            _url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> str:
            del headers
            self.calls += 1
            self.timeouts.append(timeout_sec)
            raise TimeoutError("offline")

    transport = TimeoutTransport()
    retail = PublicWebRetailPriceClient(transport=transport)
    assert retail.get_retail_price(brand="Brand", product="Jacket") is None
    assert retail.get_retail_price(brand="Brand", product="Jacket") is None
    assert retail.get_retail_price(brand="Brand", product="Jacket") is None
    assert retail.get_retail_price(brand="Brand", product="Jacket") is None
    assert transport.calls == 3
    assert transport.timeouts == [3.0, 3.0, 3.0]

    estimate = BunjangPriceEstimate()
    s_grade = calculate_price_v2(
        estimate=estimate,
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="S",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        llm_price_krw=200_000,
        retail_price_krw=100_000,
    )
    a_grade = calculate_price_v2(
        estimate=estimate,
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        llm_price_krw=200_000,
        retail_price_krw=100_000,
    )
    fallback = calculate_price_v2(
        estimate=estimate,
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        llm_price_krw=50_000,
        retail_price_krw=None,
    )
    assert s_grade.recommended_krw == 85_000
    assert a_grade.recommended_krw == 75_000
    assert fallback.recommended_krw == 50_000


def test_public_retail_client_extracts_a_marked_retail_anchor() -> None:
    class RetailTransport:
        def get_text(
            self,
            _url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> str:
            del headers
            assert timeout_sec == 3.0
            return "<div>정가</div><strong>290,000원</strong>"

    client = PublicWebRetailPriceClient(transport=RetailTransport())
    assert client.get_retail_price(
        brand="Designer", product="Wool coat", category="코트"
    ) == 290_000


def test_verified_retail_anchor_guards_good_condition_from_severe_underpricing() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(
            median_krw=20_000,
            p25_krw=15_000,
            p50_krw=20_000,
            p75_krw=25_000,
            sample_count=5,
            source="bunjang_live",
        ),
        brand="PRADA",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="HIGH_END",
        garment_season="ALL_SEASON",
        llm_price_krw=100_000,
        retail_price_krw=500_000,
    )
    assert result.retail_anchor_warning == "신품 참고가 대비 과도한 저평가 의심"
    assert result.recommended_krw == 125_000


def test_learned_multiplier_respects_retail_cap_and_resale_floors() -> None:
    low_estimate = BunjangPriceEstimate(
        recommended_krw=16_000,
        median_krw=16_000,
        p25_krw=12_000,
        p50_krw=16_000,
        p75_krw=20_000,
        sample_count=5,
        sold_count=1,
        source="bunjang_live",
    )
    floored = calculate_price_v2(
        estimate=low_estimate,
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        learned_multiplier=0.85,
        learned_sample_count=4,
        learned_basis="brand_category_tier",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert floored.recommended_krw == 14_000
    assert floored.learned_multiplier == 0.85
    assert floored.learned_sample_count == 4

    vintage = calculate_price_v2(
        estimate=replace(
            low_estimate,
            p25_krw=20_000,
            p50_krw=30_000,
            sample_count=2,
            sold_count=0,
        ),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="C",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        learned_multiplier=0.85,
        vintage_tier="archive",
        rarity_class="MANIAC_VINTAGE",
        vintage_signals=["실물 USA 목택 및 아카이브 연대 표기"],
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert vintage.recommended_krw == 50_000

    capped = calculate_price_v2(
        estimate=_market_estimate(),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        retail_price_krw=30_000,
        learned_multiplier=1.15,
        learned_sample_count=4,
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert capped.learned_multiplier == 1.15
    assert capped.recommended_krw == 22_000

    neutral = calculate_price_v2(
        estimate=_market_estimate(),
        brand="Unknown Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="MAINSTREAM",
        garment_season="ALL_SEASON",
        learned_multiplier=1.15,
        learned_sample_count=2,
        now=datetime(2026, 6, 15, tzinfo=KST),
    )
    assert neutral.learned_multiplier == 1.0
    assert neutral.learned_sample_count == 2
    assert neutral.recommended_krw == 40_000


def test_reliable_local_market_disables_fixed_vintage_floor() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(
            recommended_krw=15_000,
            median_krw=15_000,
            p25_krw=15_000,
            p50_krw=15_000,
            p75_krw=18_000,
            sample_count=6,
            sold_count=1,
            source="bunjang_live",
        ),
        brand="Local Label",
        size="M",
        gender_target=GenderTarget.MEN,
        visual_condition_grade="A",
        market_tier="NON_MAINSTREAM",
        garment_season="ALL_SEASON",
        vintage_tier="semi_vintage",
        rarity_class="STANDARD",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )

    assert 15_000 <= result.recommended_krw <= 18_000
    assert "국내 시세 충분(6건)" in str(result.pricing_steps[-1]["basis"])
    assert "고정 빈티지 하한 미적용" in str(result.pricing_steps[-1]["basis"])


def test_cheap_no_brand_and_low_market_prices_are_not_raised_to_fifteen_thousand() -> None:
    cheap = calculate_price_v2(
        estimate=BunjangPriceEstimate(),
        brand="노브랜드",
        size="M",
        gender_target=GenderTarget.UNISEX,
        visual_condition_grade="A",
        market_tier="NON_MAINSTREAM",
        garment_season="ALL_SEASON",
        llm_price_krw=5_000,
        rarity_class="CHEAP_NOBRAND",
    )
    market = calculate_price_v2(
        estimate=BunjangPriceEstimate(
            recommended_krw=7_000,
            median_krw=7_000,
            p25_krw=7_000,
            p50_krw=7_000,
            p75_krw=8_000,
            sample_count=6,
            sold_count=2,
            source="bunjang_live",
        ),
        brand="Everyday Label",
        size="M",
        gender_target=GenderTarget.UNISEX,
        visual_condition_grade="A",
        market_tier="NON_MAINSTREAM",
        garment_season="ALL_SEASON",
        now=datetime(2026, 6, 15, tzinfo=KST),
    )

    assert cheap.recommended_krw == 10_000
    assert market.recommended_krw == 7_000


def test_maniac_vintage_uses_protection_when_domestic_market_is_empty() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(),
        brand="Archive Label",
        size="M",
        gender_target=GenderTarget.UNISEX,
        visual_condition_grade="A",
        market_tier="NON_MAINSTREAM",
        garment_season="ALL_SEASON",
        llm_price_krw=18_000,
        vintage_tier="semi_vintage",
        rarity_class="MANIAC_VINTAGE",
        vintage_signals=["실물 목택 USA 표기, 구형 로고"],
    )

    assert result.recommended_krw == 30_000
    assert "빈티지 보호 하한 30,000원" in str(result.pricing_steps[-1]["basis"])


def test_market_tier_uses_brand_market_samples_and_ai_prior() -> None:
    assert resolve_market_tier(
        brand="PRADA", p50_krw=20_000, sample_count=5, ai_market_tier="MAINSTREAM"
    ) == "HIGH_END"
    assert resolve_market_tier(
        brand="프라다", sample_count=0, ai_market_tier="NON_MAINSTREAM"
    ) == "HIGH_END"
    assert resolve_market_tier(
        brand="나이키", p50_krw=170_000, sample_count=5, ai_market_tier="HIGH_END"
    ) == "MAINSTREAM"
    assert resolve_market_tier(
        brand="Unknown", p50_krw=80_000, sample_count=5, ai_market_tier="MAINSTREAM"
    ) == "MAINSTREAM"
    assert resolve_market_tier(
        brand="Unknown", sample_count=0, ai_market_tier="HIGH_END"
    ) == "HIGH_END"


def test_visual_field_normalization_limits_and_aligns_legacy_condition() -> None:
    normalized = _normalize_visual_condition_fields(
        {
            "condition": "확인 필요",
            "visual_condition_grade": "C",
            "condition_signals": ["소매 미세 사용감", "pilling", "택 변색", "목 늘어짐"],
            "garment_season": "summer",
            "market_tier": "bad-tier",
        }
    )
    assert normalized["condition"] == "사용감 많음"
    assert normalized["visual_condition_grade"] == "C"
    assert normalized["condition_signals"] == ["소매 미세 사용감", "택 변색", "목 늘어짐"]
    assert normalized["garment_season"] == "SUMMER"
    assert normalized["market_tier"] == "MAINSTREAM"

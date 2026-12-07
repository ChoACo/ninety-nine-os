from __future__ import annotations

import random
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.budget.pricing_table import NORMAL_FAILOVER_MODEL
from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import (
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    _calculate_statistics,
)
from nnos.intelligence.comparable_judge import (
    COMPARABLE_JUDGE_SCHEMA,
    ComparableJudge,
    lookup_web_market_anchor_if_needed,
    should_lookup_web_market_anchor,
)
from nnos.intelligence.openrouter_client import (
    WEB_MARKET_ANCHOR_SCHEMA,
    OpenRouterClient,
    _normalize_web_market_anchor,
)
from nnos.intelligence.pricing_engine_v2 import calculate_price_v2
from nnos.ledger.ai_pricing_cache_repo import AiPricingCacheRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.vision_cache_repo import VisionCacheRepository
from nnos.services.analysis_service import AnalysisServiceMixin


class _FakeRoleClient:
    def __init__(self, data: Mapping[str, object] | None = None, error: Exception | None = None):
        self.data = dict(data or {})
        self.error = error
        self.calls: list[tuple[str, str, dict[str, object]]] = []

    def call_role(self, role: str, prompt: str, **kwargs: object) -> SimpleNamespace:
        self.calls.append((role, prompt, kwargs))
        if self.error is not None:
            raise self.error
        return SimpleNamespace(data=self.data)


def _comparable_estimate() -> BunjangPriceEstimate:
    titles_prices = (
        ("노스페이스 800 서밋 시리즈 다운 자켓", 500_000),
        ("리리앤코 라이프 시리즈 자켓", 40_000),
        ("247시리즈 맨투맨", 35_000),
        ("시리즈 코듀로이 워크 자켓", 110_000),
    )
    listings = tuple(
        {
            "platform": "bunjang",
            "status": "available",
            "price_krw": price,
            "title": title,
            "url": f"https://m.bunjang.co.kr/products/{index}",
            "thumbnail_url": "",
            "visual_similarity": None,
        }
        for index, (title, price) in enumerate(titles_prices)
    )
    return BunjangPriceEstimate(
        recommended_krw=100_000,
        min_krw=35_000,
        median_krw=40_000,
        max_krw=500_000,
        sample_count=4,
        query="시리즈 코듀로이 워크 자켓",
        source="bunjang_live",
        platforms_used=("bunjang",),
        raw_count=4,
        sample_listings=listings,
    )


def _judge_response(kept: list[int]) -> dict[str, object]:
    all_indices = set(range(4))
    kept_set = set(kept)
    reasons = (
        "타 브랜드(247시리즈)",
        "타 브랜드(노스페이스 서밋 시리즈)",
        "타 브랜드(리리앤코 라이프 시리즈)",
        "타깃 프리미엄 서브라인 불일치",
    )
    return {
        "kept_indices": kept,
        "rejected": [
            {"index": index, "reason": reasons[index]}
            for index in sorted(all_indices - kept_set)
        ],
        "confidence": "HIGH",
    }


def test_comparable_judge_removes_ambiguous_series_false_matches() -> None:
    client = _FakeRoleClient(_judge_response([3]))
    reviewed = ComparableJudge(client).review_estimate(
        _comparable_estimate(),
        brand="SERIES / series;",
        model_line="코듀로이 워크",
        category="자켓",
        gender_target="MEN",
    )

    assert reviewed.applied is True
    assert reviewed.estimate.judge_candidate_count == 4
    assert reviewed.estimate.judge_kept_count == 1
    assert reviewed.estimate.judge_rejected_count == 3
    assert reviewed.estimate.sample_count == 1
    assert reviewed.estimate.sample_listings[0]["title"] == "시리즈 코듀로이 워크 자켓"
    assert reviewed.estimate.median_krw == 110_000
    assert client.calls[0][0] == "condition"
    assert client.calls[0][2]["images"] == ()
    assert client.calls[0][2]["allow_web_plugin"] is False
    assert client.calls[0][2]["response_schema"] == COMPARABLE_JUDGE_SCHEMA
    assert "노스페이스" in client.calls[0][1]


def test_judge_cache_hit_avoids_second_openrouter_call(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "hybrid-cache.sqlite3")
    try:
        cache = AiPricingCacheRepository(db)
        client = _FakeRoleClient(_judge_response([3]))
        judge = ComparableJudge(client, cache)
        kwargs = {
            "brand": "SERIES",
            "model_line": "코듀로이 워크",
            "category": "자켓",
            "gender_target": "MEN",
        }

        first = judge.review_estimate(_comparable_estimate(), **kwargs)
        second = judge.review_estimate(_comparable_estimate(), **kwargs)

        assert first.estimate.sample_count == second.estimate.sample_count == 1
        assert len(client.calls) == 1
    finally:
        db.close()


def test_force_refresh_bypasses_and_replaces_judge_cache(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "force-judge-cache.sqlite3")
    try:
        cache = AiPricingCacheRepository(db)
        client = _FakeRoleClient(_judge_response([3]))
        judge = ComparableJudge(client, cache)
        kwargs = {
            "brand": "SERIES",
            "model_line": "코듀로이 워크",
            "category": "자켓",
            "gender_target": "MEN",
            "sku_id": "sku-force-judge",
        }

        judge.review_estimate(_comparable_estimate(), **kwargs)
        judge.review_estimate(_comparable_estimate(), **kwargs)
        refreshed = judge.review_estimate(
            _comparable_estimate(), **kwargs, force_refresh=True
        )

        assert refreshed.applied is True
        assert len(client.calls) == 2
        assert client.calls[-1][2]["force_refresh"] is True
    finally:
        db.close()


def test_clear_all_ai_caches_reports_each_deleted_count(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "clear-all-ai-cache.sqlite3")
    try:
        vision = VisionCacheRepository(db)
        vision.save_analysis(
            cache_key="vision-one",
            model_name="writing",
            image_sha256_sequence=("a" * 64,),
            locked_fields=(),
            payload={"model_line": "", "style_code": ""},
            sku_id="sku-clear",
        )
        pricing = AiPricingCacheRepository(db)
        pricing.save_comparable_judgment("judge-one", {"kept_indices": []}, sku_id="sku-clear")
        pricing.save_web_anchor("anchor-one", {"used_mid_krw": 10_000}, sku_id="sku-clear")

        counts = AnalysisServiceMixin.clear_all_ai_caches(SimpleNamespace(db=db))

        assert counts == {
            "vision_analysis_cache": 1,
            "comparable_judge_cache": 1,
            "web_anchor_cache": 1,
        }
    finally:
        db.close()


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), RuntimeError("budget limit exceeded")],
)
def test_judge_failures_keep_program_candidates_without_interrupting(
    error: Exception,
) -> None:
    estimate = _comparable_estimate()
    result = ComparableJudge(_FakeRoleClient(error=error)).review_estimate(
        estimate,
        brand="SERIES",
        category="자켓",
        gender_target="MEN",
    )

    assert result.applied is False
    assert result.estimate.sample_count == estimate.sample_count
    assert result.estimate.sample_listings == estimate.sample_listings
    assert result.estimate.judge_kept_count == 4
    assert result.estimate.judge_rejected_count == 0
    assert "미적용" in result.status


def test_all_rejected_routes_to_web_anchor_only_when_gate_requires_it() -> None:
    client = _FakeRoleClient(_judge_response([]))
    result = ComparableJudge(client).review_estimate(
        _comparable_estimate(),
        brand="SERIES",
        category="자켓",
        gender_target="MEN",
    )

    assert result.applied is True
    assert result.estimate.sample_count == 0
    assert result.estimate.sample_listings == ()
    assert should_lookup_web_market_anchor(
        domestic_sample_count=result.estimate.sample_count,
        market_tier="MAINSTREAM",
        style_code="",
        model_line="",
        retail_price_krw=100_000,
    )
    assert not should_lookup_web_market_anchor(
        domestic_sample_count=3,
        market_tier="MAINSTREAM",
        style_code="",
        model_line="",
        retail_price_krw=100_000,
    )
    assert not should_lookup_web_market_anchor(
        domestic_sample_count=3,
        market_tier="HIGH_END",
        style_code="1183C522-200",
        model_line="MEXICO 66 NM",
        retail_price_krw=None,
    )


def test_normal_failover_model_is_the_low_cost_nano() -> None:
    assert NORMAL_FAILOVER_MODEL == "openai/gpt-4.1-nano"


def test_web_lookup_callback_is_not_called_for_three_regular_comparables() -> None:
    class AnchorLookup:
        calls = 0

        def lookup_web_market_anchor(self, **_kwargs: object) -> dict[str, object]:
            self.calls += 1
            return {"used_mid_krw": 240_000}

    client = AnchorLookup()
    not_needed, not_invoked = lookup_web_market_anchor_if_needed(
        client,
        domestic_sample_count=3,
        market_tier="MAINSTREAM",
        style_code="",
        model_line="",
        retail_price_krw=100_000,
        brand="SERIES",
        category="자켓",
        gender_target="MEN",
    )
    needed, invoked = lookup_web_market_anchor_if_needed(
        client,
        domestic_sample_count=2,
        market_tier="MAINSTREAM",
        style_code="",
        model_line="",
        retail_price_krw=100_000,
        brand="SERIES",
        category="자켓",
        gender_target="MEN",
    )

    assert not_invoked is False
    assert not_needed is None
    assert invoked is True
    assert needed == {"used_mid_krw": 240_000}
    assert client.calls == 1


def test_web_anchor_uses_governed_web_role_and_custom_ttl_cache(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "web-anchor-cache.sqlite3")
    try:
        cache = AiPricingCacheRepository(db)
        role_client = _FakeRoleClient(
            {
                "retail_price_krw": 450_000,
                "resale_new_krw": 495_000,
                "used_low_krw": 180_000,
                "used_mid_krw": 240_000,
                "used_high_krw": 300_000,
                "matched_model_name": "MEXICO 66 NM 1183C522-200",
                "sources": [{"title": "KREAM", "url": "https://kream.co.kr/products/123"}],
                "confidence": "HIGH",
            }
        )
        client = object.__new__(OpenRouterClient)
        client.call_role = role_client.call_role  # type: ignore[attr-defined]
        kwargs = {
            "brand": "ONITSUKA TIGER",
            "model_line": "MEXICO 66 NM",
            "style_code": "1183C522-200",
            "category": "스니커즈",
            "gender_target": "UNISEX",
            "cache": cache,
            "sku_id": "sku-anchor",
        }

        first = client.lookup_web_market_anchor(**kwargs)
        second = client.lookup_web_market_anchor(**kwargs)
        refreshed = client.lookup_web_market_anchor(**kwargs, force_refresh=True)

        assert first == second
        assert refreshed == first
        assert first is not None and first["used_mid_krw"] == 240_000
        assert len(role_client.calls) == 2
        assert role_client.calls[0][0] == "anchor"
        assert role_client.calls[0][2]["allow_web_plugin"] is True
        assert role_client.calls[0][2]["response_schema"] == WEB_MARKET_ANCHOR_SCHEMA
        assert '"properties"' in role_client.calls[0][1]
        assert '"used_mid_krw"' in role_client.calls[0][1]
        assert role_client.calls[1][2]["force_refresh"] is True
    finally:
        db.close()


def test_web_anchor_drops_prices_without_valid_citations() -> None:
    result = _normalize_web_market_anchor(
        {
            "retail_price_krw": 450_000,
            "resale_new_krw": None,
            "used_low_krw": 180_000,
            "used_mid_krw": 240_000,
            "used_high_krw": 300_000,
            "matched_model_name": "MEXICO 66 NM",
            "sources": [],
            "confidence": "HIGH",
        }
    )

    assert result["retail_price_krw"] is None
    assert result["used_mid_krw"] is None
    assert result["confidence"] == "LOW"


def test_sparse_verified_web_used_mid_flows_through_existing_price_engine() -> None:
    result = calculate_price_v2(
        estimate=BunjangPriceEstimate(),
        brand="Onitsuka Tiger",
        size="270mm",
        gender_target=GenderTarget.UNISEX,
        visual_condition_grade="A",
        market_tier="HIGH_END",
        garment_season="ALL_SEASON",
        llm_price_krw=240_000,
        retail_price_krw=450_000,
    )

    assert result.market_price_krw == 240_000
    assert result.recommended_krw == 240_000


def test_distribution_percentiles_always_share_effective_price_population() -> None:
    randomizer = random.Random(145)
    for _ in range(80):
        prices = [randomizer.randint(8_000, 600_000) for _ in range(8)]
        prices.extend((1_000, 9_000_000))
        listings = [
            MarketListing(
                title=f"브랜드 자켓 매물 {index}",
                price=price,
                status=ListingStatus.AVAILABLE,
                query="브랜드 자켓",
                platform="bunjang",
            )
            for index, price in enumerate(prices)
        ]
        estimate = _calculate_statistics(
            listings,
            query="브랜드 자켓",
            source="bunjang_live",
            platforms_used=("bunjang",),
        )

        assert (
            estimate.min_krw
            <= estimate.p25_krw
            <= estimate.p50_krw
            <= estimate.p75_krw
            <= estimate.max_krw
        )

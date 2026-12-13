"""PR-51: Pricing search, deduplication, distribution, and valuation precision tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import (
    ListingStatus,
    MarketListing,
    _calculate_statistics,
    _deduplicate_listings,
)
from nnos.intelligence.deterministic_query import (
    DeterministicQueryBuilder,
    sanitize_style_code,
)
from nnos.intelligence.pricing_engine_v2 import (
    PublicWebRetailPriceClient,
    size_liquidity_factor,
)
from nnos.intelligence.sales_learner import SalesPricingLearner
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository


@pytest.mark.parametrize(
    ("code", "brand"),
    [
        ("N/A", "아디다스"),
        ("n/a", "DEWL"),
        ("NONE", "닥스"),
        ("없음", "나이키"),
        ("SATUR-JK-001", "SATUR"),
        ("AB", "아디다스"),
        ("ABCDEF", "아디다스"),
    ],
)
def test_invalid_and_synthetic_style_codes_are_stripped(code: str, brand: str) -> None:
    assert sanitize_style_code(code, brand=brand) == ""


@pytest.mark.parametrize("code", ["DMW18567Z105", "GN3490", "T146MSH107M1", "1183C522-200"])
def test_real_style_codes_are_preserved(code: str) -> None:
    assert sanitize_style_code(code, brand="EIDER") == code


def test_deterministic_query_never_includes_na_or_exact_size() -> None:
    dewl = DeterministicQueryBuilder.build(
        "DEWL",
        "패딩",
        GenderTarget.WOMEN,
        style_code="N/A",
        size="100",
    )
    assert dewl.style_query == ""
    assert all("N/A" not in q for q in dewl.queries)
    assert all("100" not in q for q in dewl.queries)
    assert dewl.primary_korean_query == "DEWL 여성 패딩"

    thursday = DeterministicQueryBuilder.build(
        "Thursday Island",
        "셔츠",
        GenderTarget.WOMEN,
        model_line="BEAU",
        size="100(L)",
    )
    assert all("100(L)" not in q for q in thursday.queries)


def test_deduplicate_listings_collapses_spam_reuploads_and_cross_platform_clones() -> None:
    spam = [
        MarketListing(
            title="85 아디다스 덕다운 패딩 | 1207B46",
            price=15_000,
            status=ListingStatus.AVAILABLE,
            url=f"https://m.bunjang.co.kr/products/{1000 + idx}",
            platform="bunjang",
        )
        for idx in range(10)
    ]
    cross_platform = [
        MarketListing(
            title="듀엘(DEWL) 구스 다운 롱패딩 / 여 66 라이트 핑크 베이지",
            price=70_000,
            status=ListingStatus.AVAILABLE,
            url="https://fruitsfamily.com/product/123",
            platform="fruitsfamily",
            visual_similarity=0.65,
        ),
        MarketListing(
            title="듀엘(DEWL) 구스 다운 롱패딩 / 여 66 라이트 핑크 베이지",
            price=70_000,
            status=ListingStatus.AVAILABLE,
            url="https://m.bunjang.co.kr/products/9999",
            platform="bunjang",
            visual_similarity=0.61,
        ),
    ]
    deduped = _deduplicate_listings([*spam, *cross_platform])
    assert len(deduped) == 2
    assert deduped[0].price == 15_000
    assert deduped[1].price == 70_000
    assert deduped[1].visual_similarity == 0.65


def test_calculate_statistics_preserves_high_similarity_listings_without_cluster_clip() -> None:
    """High-similarity comparables (46.9k/73k/100k or 65k/70k) must not be wiped out."""
    daks_samples = [
        MarketListing(
            title="90 닥스 다운 패딩 점퍼",
            price=30_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.88,
        ),
        MarketListing(
            title="남자닥스 경량 패딩 점퍼 블랙",
            price=45_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=None,
        ),
        MarketListing(
            title="닥스 거위털누빔패딩점퍼/자켓/105",
            price=65_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.50,
        ),
        MarketListing(
            title="22년 닥스 남성 구스다운 하이넥 경량패딩",
            price=70_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.58,
        ),
    ]
    est = _calculate_statistics(
        daks_samples,
        query="닥스 패딩",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )
    assert est.max_krw == 70_000
    assert est.p75_krw >= 65_000

    puffer_samples = [
        MarketListing(
            title="아디다스 오리지널 아디컬러 패딩 그린/화이트 XL",
            price=95_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.55,
        ),
        MarketListing(
            title="M 아디다스 덕다운 푸퍼 패딩 95",
            price=53_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.50,
        ),
        MarketListing(
            title="아디다스 푸퍼 패딩 네이비",
            price=49_000,
            status=ListingStatus.AVAILABLE,
            visual_similarity=0.48,
        ),
    ]
    puffer_est = _calculate_statistics(
        puffer_samples,
        query="아디다스 GN3490",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )
    assert puffer_est.max_krw == 95_000
    assert puffer_est.p75_krw == 95_000


def test_women_standard_chest_sizes_90_to_105_are_not_penalized() -> None:
    for size in ("90", "95", "100", "105"):
        assert size_liquidity_factor(size, GenderTarget.WOMEN, "여성 아우터 > 패딩 코트") == 1.0
    assert size_liquidity_factor("88", GenderTarget.WOMEN, "여성 아우터 > 패딩 코트") == 0.92
    assert size_liquidity_factor("110", GenderTarget.WOMEN, "여성 아우터 > 패딩 코트") == 0.92


def test_sales_learner_never_uses_cross_category_historical_brand_for_outerwear(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "learner-cross-cat.sqlite3") as db:
        repo = HistoricalSaleRepository(db)
        for idx in range(5):
            repo.insert_if_absent(
                external_order_id=f"ADIDAS-TEE-{idx}",
                raw_title=f"아디다스 반팔티 {idx}",
                brand="아디다스",
                category="반팔 티셔츠",
                market_tier="MAINSTREAM",
                sold_price_krw=18_000,
                sold_at=f"2026-11-{idx + 1:02d}T10:00:00+09:00",
                sold_month=11,
            )

        result = SalesPricingLearner(db).learn(
            brand="아디다스",
            category="아우터 > 패딩 > 숏패딩",
            market_tier="MAINSTREAM",
            market_price_krw=60_000,
            current_month=12,
        )
        assert result.applied is False
        assert result.learned_multiplier == 1.0
        assert result.learned_basis == "none"


def test_public_web_retail_client_ignores_generic_secondhand_sale_price() -> None:
    class _HtmlTransport:
        def get_text(self, url: str, *, headers: object, timeout_sec: float) -> str:
            del url, headers, timeout_sec
            return "<div>헬로마켓 헨리코튼 골프 패딩 판매가 70,000원</div>"

    client = PublicWebRetailPriceClient(transport=_HtmlTransport())
    assert client.get_retail_price(brand="헨리코튼", product="골프 패딩") is None

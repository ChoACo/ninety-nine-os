from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlparse

import pytest

from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import (
    BunjangMarketPriceClient,
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    _calculate_statistics,
    _contains_title_term,
    _density_peak_cluster,
    _korean_brand_query_alias,
    _listing_rejection_reason,
    _listing_relevance_weight,
    build_search_query,
    build_wide_search_query,
    recency_weight_for_age_days,
    resolve_market_recommended_price,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository


@pytest.mark.parametrize(
    ("brand", "expected"),
    (
        ("BOSS", "휴고보스"),
        ("EIDER", "아이더"),
        ("LUCKY CHOUETTE", "럭키슈에뜨"),
        ("FRED PERRY", "프레드페리"),
    ),
)
def test_korean_brand_query_aliases_cover_common_korean_stock_brands(
    brand: str, expected: str
) -> None:
    assert _korean_brand_query_alias(brand) == expected


class _FakeTransport:
    """Deterministic ``HttpTransport`` keyed by the ``q`` query parameter."""

    def __init__(
        self,
        responses: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        error: Exception | None = None,
        errors_by_query: Mapping[str, Exception] | None = None,
        html_by_platform: Mapping[str, str] | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.error = error
        self.errors_by_query = dict(errors_by_query or {})
        self.html_by_platform = dict(html_by_platform or {})
        self.calls: list[str] = []
        self.html_calls: list[str] = []

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        del headers, timeout_sec
        self.calls.append(url)
        params = parse_qs(urlparse(url).query)
        query = params.get("q", [f"pid:{params.get('pid', [''])[0]}"])[0]
        if query in self.errors_by_query:
            raise self.errors_by_query[query]
        if self.error is not None:
            raise self.error
        return self.responses.get(query, {"list": []})

    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        del headers, timeout_sec
        self.html_calls.append(url)
        host = urlparse(url).netloc
        platform = (
            "karrot"
            if "daangn.com" in host
            else "joongna"
            if "joongna.com" in host
            else "fruitsfamily"
            if "fruitsfamily.com" in host
            else host
        )
        return self.html_by_platform.get(platform, "")


def _row(
    title: str,
    price: int,
    *,
    status: str = "0",
    pid: str = "",
    **extra: object,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "name": title,
        "price": price,
        "status": status,
        "pid": pid,
    }
    payload.update(extra)
    return payload


def test_live_estimate_filters_ads_and_outliers_and_rounds_recommendation() -> None:
    narrow = build_search_query(brand="테스트브랜드", category="코트")
    transport = _FakeTransport(
        {
            narrow: {
                "list": [
                    _row("테스트브랜드 코트 A", 10_000, pid="1"),
                    _row("테스트브랜드 코트 B", 20_000, pid="2"),
                    _row("테스트브랜드 코트 C", 30_000, status="2", pid="3"),
                    _row("테스트브랜드 코트 D", 40_000, pid="4"),
                    _row("테스트브랜드 코트 E", 50_000, pid="5"),
                    _row("광고 테스트브랜드 코트", 30_000, pid="6"),
                    _row("테스트브랜드 코트 저가", 1_000, pid="7"),
                    _row("테스트브랜드 코트 프리미엄", 900_000, pid="8"),
                    _row("테스트브랜드 코트 박스", 30_000, pid="9"),
                ]
            }
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="테스트브랜드",
        category="코트",
    )

    assert estimate.sample_count == 5
    assert estimate.median_krw == 30_000
    assert estimate.recommended_krw == 27_000
    assert estimate.recommended_krw % 1_000 == 0
    assert estimate.min_krw == 20_000
    assert estimate.max_krw == 40_000
    assert estimate.sold_count == 1
    assert estimate.outlier_count == 1
    assert len(estimate.sample_listings) == 5
    assert estimate.sample_listings[0]["status"] == "sold"
    assert estimate.sample_listings[0]["price_krw"] == 30_000
    assert all(item["price_krw"] != 900_000 for item in estimate.sample_listings)
    assert len(transport.calls) == 1


def test_market_search_uses_deterministic_query_instead_of_free_llm_text() -> None:
    narrow = build_search_query(
        ["스트라이프"],
        brand="테스트브랜드",
        category="코트",
    )
    wide = build_wide_search_query(brand="테스트브랜드", category="코트")
    assert narrow != wide
    transport = _FakeTransport(
        {
            narrow: {"list": []},
            wide: {
                "list": [
                    _row("테스트브랜드 코트 A", 10_000, pid="1"),
                    _row("테스트브랜드 코트 B", 20_000, pid="2"),
                    _row("테스트브랜드 코트 C", 30_000, pid="3"),
                ]
            },
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="테스트브랜드",
        category="코트",
        search_keywords=["스트라이프"],
    )

    assert estimate.sample_count == 3
    assert estimate.query == wide
    assert estimate.used_wide_query is False
    assert len(transport.calls) == 1


def test_short_brand_terms_require_independent_ascii_token_and_fall_back_safely() -> None:
    assert not _contains_title_term("AAPE 퀼팅 자켓", "AA")
    assert not _contains_title_term("KAAL 퀼팅 자켓", "AA")
    assert not _contains_title_term("IAMXIAA 퀼팅 자켓", "AA")
    assert not _contains_title_term("자켓AA25", "AA")
    assert _contains_title_term("AA 퀼팅 자켓", "AA")

    narrow = build_search_query(brand="AA", category="자켓")
    transport = _FakeTransport(
        {
            narrow: {
                "list": [
                    _row("AAPE 퀼팅 자켓", 30_000, pid="aape"),
                    _row("KAAL 퀼팅 자켓", 31_000, pid="kaal"),
                    _row("IAMXIAA 퀼팅 자켓", 32_000, pid="iamxiaa"),
                    _row("자켓AA25", 33_000, pid="aa25"),
                    _row("AA 퀼팅 자켓", 34_000, pid="aa-token"),
                ]
            }
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="AA",
        category="자켓",
    )

    assert estimate.sample_count == 1
    assert estimate.sample_listings[0]["title"] == "AA 퀼팅 자켓"
    assert estimate.source == "global_ai_fallback"


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out"), URLError("offline")],
)
def test_transport_failures_never_raise_and_return_llm_fallback(
    error: Exception,
) -> None:
    transport = _FakeTransport(error=error)
    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="테스트브랜드",
        category="코트",
        search_keywords=["스트라이프"],
    )

    assert estimate.sample_count == 0
    assert estimate.recommended_krw == 0

    decision = resolve_market_recommended_price(
        estimate=estimate,
        llm_price_krw=25_000,
        vintage_tier="standard",
    )

    assert decision.source == "global_ai_fallback"
    assert decision.recommended_krw == 25_000


def test_semi_vintage_guard_survives_low_live_market_estimate() -> None:
    estimate = BunjangPriceEstimate(
        recommended_krw=12_000,
        min_krw=8_000,
        median_krw=10_000,
        max_krw=15_000,
        sample_count=5,
        query="저가 코트",
        source="bunjang_live",
    )

    decision = resolve_market_recommended_price(
        estimate=estimate,
        llm_price_krw=50_000,
        vintage_tier="semi_vintage",
    )

    assert decision.source == "bunjang_live"
    assert decision.estimate.recommended_krw == 12_000
    assert decision.recommended_krw == 30_000

    standard = resolve_market_recommended_price(
        estimate=estimate,
        llm_price_krw=50_000,
        vintage_tier="standard",
    )
    assert standard.recommended_krw == 12_000


def _jsonld_karrot_rows(*rows: tuple[str, int]) -> str:
    import json

    items = [
        {
            "@type": "Product",
            "name": title,
            "url": f"https://www.daangn.com/kr/buy-sell/{index}/",
            "offers": {
                "@type": "Offer",
                "price": str(price),
                "priceCurrency": "KRW",
                "availability": "https://schema.org/InStock",
            },
        }
        for index, (title, price) in enumerate(rows, start=1)
    ]
    return '<script type="application/ld+json">' + json.dumps(items) + "</script>"


def _joongna_cards(*rows: tuple[str, int]) -> str:
    return "".join(
        f'<a href="/product/{index}"><img alt="{title} 이미지"><span>{price:,}원</span></a>'
        for index, (title, price) in enumerate(rows, start=1)
    )


def _fruitsfamily_cards(*rows: tuple[str, int]) -> str:
    return "".join(
        f'<a href="/product/ff-{index}"><img alt="{title} 이미지"><span>{price:,}원</span></a>'
        for index, (title, price) in enumerate(rows, start=1)
    )


def _jsonld_fruitsfamily_rows(*rows: tuple[str, int]) -> str:
    import json

    items = [
        {
            "@type": "Product",
            "name": title,
            "url": f"https://fruitsfamily.com/product/{index}",
            "offers": {
                "@type": "Offer",
                "price": str(price),
                "priceCurrency": "KRW",
                "availability": "https://schema.org/InStock",
            },
        }
        for index, (title, price) in enumerate(rows, start=1)
    ]
    return '<script type="application/ld+json">' + json.dumps(items) + "</script>"


def _next_data_fruitsfamily_rows(*rows: tuple[str, int]) -> str:
    import json

    items = [
        {
            "productName": title,
            "salePrice": price,
            "productUrl": f"/products/next-{index}",
            "saleStatus": "available",
        }
        for index, (title, price) in enumerate(rows, start=1)
    ]
    return (
        '<script id="__NEXT_DATA__" type="application/json">'
        + json.dumps({"props": {"pageProps": {"products": items}}})
        + "</script>"
    )


def test_bunjang_three_samples_still_collect_karrot_and_joongna() -> None:
    narrow = build_search_query(brand="Test Brand", category="코트")
    transport = _FakeTransport(
        {
            narrow: {
                "data": {
                    "responses": {
                        "mainGrid": {
                            "searchResponse": {
                                "data": [
                                    _row("Test Brand 코트 A", 20_000, status="SELLING", pid="a"),
                                    _row("Test Brand 코트 B", 30_000, status="SELLING", pid="b"),
                                    _row("Test Brand 코트 C", 40_000, status="SELLING", pid="c"),
                                ]
                            }
                        }
                    }
                }
            }
        },
        html_by_platform={
            "karrot": _jsonld_karrot_rows(("Test Brand 코트 D", 35_000)),
            "joongna": _joongna_cards(("Test Brand 코트 E", 36_000)),
        },
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트"
    )

    assert estimate.sample_count >= 3
    assert "bunjang" in estimate.platforms_used
    assert "karrot" in estimate.platforms_used
    assert "joongna" in estimate.platforms_used
    assert len(transport.html_calls) == 3
    assert len(transport.calls) == 1


def test_bunjang_404_falls_through_to_karrot_success() -> None:
    narrow = build_search_query(brand="Test Brand", category="코트")
    wide = build_wide_search_query(brand="Test Brand", category="코트")
    not_found = HTTPError("https://api.bunjang.co.kr", 404, "Not Found", {}, None)
    transport = _FakeTransport(
        errors_by_query={narrow: not_found, wide: not_found},
        html_by_platform={
            "karrot": _jsonld_karrot_rows(
                ("Test Brand 코트 A", 20_000),
                ("Test Brand 코트 B", 30_000),
                ("Test Brand 코트 C", 40_000),
            )
        },
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트"
    )

    assert estimate.sample_count == 3
    assert estimate.source == "karrot_live"
    assert estimate.platforms_used == ("karrot",)
    assert len(transport.html_calls) == 3
    assert "daangn.com/kr/buy-sell/" in transport.html_calls[0]


def test_insufficient_bunjang_and_karrot_samples_add_joongna() -> None:
    narrow = build_search_query(brand="Test Brand", category="코트")
    transport = _FakeTransport(
        {
            narrow: {"list": [_row("Test Brand 코트 Bunjang", 20_000, pid="b1")]},
        },
        html_by_platform={
            "karrot": _jsonld_karrot_rows(("Test Brand 코트 Karrot", 30_000)),
            "joongna": _joongna_cards(
                ("Test Brand 코트 Joongna A", 40_000),
                ("Test Brand 코트 Joongna B", 50_000),
            ),
        },
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트"
    )

    assert estimate.sample_count == 4
    assert estimate.source == "multi_kr_live"
    assert estimate.platforms_used == ("bunjang", "karrot", "joongna")
    assert len(transport.html_calls) == 3


def test_all_domestic_platforms_shortfall_uses_global_ai_and_vintage_floor() -> None:
    narrow = build_search_query(brand="Test Brand", category="코트")
    transport = _FakeTransport(
        {
            narrow: {"list": [_row("Test Brand 코트 Bunjang", 12_000, pid="b1")]},
        },
        html_by_platform={
            "karrot": _jsonld_karrot_rows(("Test Brand 코트 Karrot", 14_000)),
            "joongna": "<main>검색 결과가 없습니다.</main>",
        },
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트"
    )
    decision = resolve_market_recommended_price(
        estimate=estimate,
        llm_price_krw=20_000,
        vintage_tier="semi_vintage",
    )

    assert estimate.sample_count == 2
    assert estimate.source == "global_ai_fallback"
    assert estimate.platforms_used == ("bunjang", "karrot")
    assert decision.source == "global_ai_fallback"
    assert decision.recommended_krw == 30_000


def test_deterministic_query_prefers_korean_primary_for_english_brand() -> None:
    transport = _FakeTransport(
        {
            "STONE ISLAND 자켓": {"list": []},
            "스톤아일랜드 자켓": {
                "list": [
                    _row("스톤아일랜드 자켓 A", 30_000, pid="ko-a"),
                    _row("스톤아일랜드 자켓 B", 40_000, pid="ko-b"),
                    _row("스톤아일랜드 자켓 C", 50_000, pid="ko-c"),
                ]
            },
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="STONE ISLAND", category="자켓"
    )

    assert estimate.sample_count == 3
    assert estimate.source == "bunjang_live"
    assert estimate.query in {"스톤아일랜드 자켓", "STONE ISLAND 자켓"}
    assert (
        "q=%EC%8A%A4%ED%86%A4%EC%95%84%EC%9D%BC%EB%9E%9C%EB%93%9C+%EC%9E%90%EC%BC%93"
        in transport.calls[0]
    )


def test_recent_sold_weight_and_price_percentiles_are_preserved() -> None:
    import time

    now = time.time()
    estimate = _calculate_statistics(
        [
            MarketListing(
                "Test Brand jacket sold",
                30_000,
                status=ListingStatus.SOLD,
                updated_at_ts=now - 10 * 86_400,
            ),
            MarketListing(
                "Test Brand jacket old",
                40_000,
                status=ListingStatus.AVAILABLE,
                updated_at_ts=now - 200 * 86_400,
            ),
        ],
        query="Test Brand jacket",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )

    # Six-band freshness and the 60-day AVAILABLE ask penalty are both applied.
    assert estimate.recommended_krw == 28_000
    assert (estimate.p25_krw, estimate.p50_krw, estimate.p75_krw) == (
        30_000,
        30_000,
        30_000,
    )
    assert estimate.recent_sold_count == 1


def test_six_band_recency_and_long_available_penalty() -> None:
    assert recency_weight_for_age_days(0) == 1.5
    assert recency_weight_for_age_days(730) == 0.1
    assert recency_weight_for_age_days(None) == 0.75
    now = time.time()
    fresh_and_stale = _calculate_statistics(
        [
            MarketListing(
                "Sample jacket fresh",
                30_000,
                ListingStatus.AVAILABLE,
                updated_at_ts=now,
            ),
            MarketListing(
                "Sample jacket stale",
                40_000,
                ListingStatus.AVAILABLE,
                updated_at_ts=now - 61 * 86_400,
            ),
        ],
        query="Sample jacket",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )
    without_stale_penalty = _calculate_statistics(
        [
            MarketListing(
                "Sample jacket fresh",
                30_000,
                ListingStatus.AVAILABLE,
                updated_at_ts=now,
            ),
            MarketListing(
                "Sample jacket stale",
                40_000,
                ListingStatus.AVAILABLE,
                updated_at_ts=now - 59 * 86_400,
            ),
        ],
        query="Sample jacket",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )
    assert fresh_and_stale.recommended_krw <= without_stale_penalty.recommended_krw


def test_ask_to_sold_ratio_is_bounded_and_preserved() -> None:
    now = time.time()
    listings = [
        MarketListing(
            f"Sample jacket sold {index}",
            price,
            ListingStatus.SOLD,
            updated_at_ts=now,
        )
        for index, price in enumerate((20_000, 22_000, 24_000))
    ]
    listings.extend(
        MarketListing(
            f"Sample jacket available {index}",
            price,
            ListingStatus.AVAILABLE,
            updated_at_ts=now,
        )
        for index, price in enumerate((40_000, 42_000, 44_000, 46_000, 48_000))
    )

    estimate = _calculate_statistics(
        listings,
        query="Sample jacket",
        source="bunjang_live",
        platforms_used=("bunjang",),
    )

    assert estimate.ask_to_sold_ratio == 0.65


def test_retail_new_titles_are_rejected_and_style_code_is_weighted() -> None:
    new_item = MarketListing(
        "Sample 자켓 미개봉 새상품",
        90_000,
        ListingStatus.AVAILABLE,
        query="Sample 자켓",
    )
    assert (
        _listing_rejection_reason(
            new_item,
            brand="Sample",
            category="자켓",
            gender_target=GenderTarget.UNISEX,
        )
        == "new_retail"
    )
    matched = MarketListing("Sample 12345 자켓 노바체크", 45_000)
    assert (
        _listing_relevance_weight(matched, style_code="12345", features=("노바체크", "체크"))
        == 2.25
    )


def test_other_registered_brand_is_rejected_before_ai_judgment() -> None:
    listing = MarketListing(
        "노스페이스 800 서밋 시리즈 다운 자켓",
        500_000,
        ListingStatus.AVAILABLE,
        query="시리즈 다운 자켓",
    )

    assert (
        _listing_rejection_reason(
            listing,
            brand="SERIES / series;",
            category="다운 자켓",
            gender_target=GenderTarget.UNISEX,
        )
        == "other_brand_conflict"
    )


def test_single_live_result_merges_recent_warehouse_samples(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "hybrid-market.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        now = time.time()
        stored: list[dict[str, object]] = []
        for index, (status, price) in enumerate(
            (
                ("SOLD", 28_000),
                ("SOLD", 30_000),
                ("SOLD", 32_000),
                ("AVAILABLE", 38_000),
                ("AVAILABLE", 40_000),
                ("AVAILABLE", 42_000),
            )
        ):
            stored.append(
                {
                    "platform": "bunjang",
                    "remote_key": f"warehouse-{index}",
                    "title": f"Sample 자켓 비교 {index}",
                    "price_krw": price,
                    "status": status,
                    "posted_at_ts": now - index * 86_400,
                }
            )
        repo.upsert_listings(
            stored,
            brand_key="Sample",
            category_key="자켓",
            gender_target="UNISEX",
            is_kids=False,
        )
        query = "Sample 자켓"
        transport = _FakeTransport(
            {query: {"list": [_row("Sample 자켓 live", 35_000, pid="live-one")]}}
        )
        estimate = BunjangMarketPriceClient(
            transport=transport,
            warehouse_repository=repo,
        ).estimate(
            brand="Sample",
            category="자켓",
            gender_target=GenderTarget.UNISEX,
        )

        assert estimate.sample_count >= 7
        assert estimate.warehouse_sample_count >= 6
        assert estimate.warehouse_sold_count >= 3
        assert estimate.recommended_krw > 0
    finally:
        db.close()


def test_karrot_three_consecutive_timeouts_open_circuit_breaker() -> None:
    class TimeoutTransport:
        def __init__(self) -> None:
            self.calls = 0
            self.timeouts: list[float] = []

        def get_json(
            self,
            _url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> Mapping[str, Any]:
            del headers, timeout_sec
            return {}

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
            raise TimeoutError("timed out")

    from nnos.domain.enums import GenderTarget

    transport = TimeoutTransport()
    client = BunjangMarketPriceClient(transport=transport)  # type: ignore[arg-type]
    for _ in range(3):
        assert (
            client._fetch_html_platform(
                "karrot",
                "Test Brand jacket",
                brand="Test Brand",
                category="자켓",
                gender_target=GenderTarget.MEN,
            )
            == []
        )

    assert (
        client._fetch_html_platform(
            "karrot",
            "Test Brand jacket",
            brand="Test Brand",
            category="자켓",
            gender_target=GenderTarget.MEN,
        )
        == []
    )
    assert transport.calls == 3
    assert transport.timeouts == [3.0, 3.0, 3.0]


def test_korean_brand_alias_does_not_match_partial_brand_substrings() -> None:
    assert _korean_brand_query_alias("AMI") == "아미"
    assert _korean_brand_query_alias("POLO Ralph Lauren") == "폴로"
    assert _korean_brand_query_alias("DYNAMIC LABEL") is None
    assert _korean_brand_query_alias("POLOSHIRT LABEL") is None


def test_adult_search_hard_blocks_kids_in_narrow_and_wide_queries() -> None:
    from nnos.domain.enums import GenderTarget

    narrow = "Brand 자켓"
    transport = _FakeTransport(
        {
            narrow: {
                "list": [
                    _row("Brand 남성 스트라이프 자켓 성인", 30_000, pid="adult"),
                    _row("Brand 공용 자켓 성인 A", 31_000, pid="adult-b"),
                    _row("Brand 남성 자켓 성인 B", 32_000, pid="adult-c"),
                    _row("Brand 아동 스트라이프 자켓", 20_000, pid="child"),
                    _row("Brand 키즈 스트라이프 자켓", 20_000, pid="kids"),
                    _row("Brand 주니어 스트라이프 자켓", 20_000, pid="junior"),
                    _row("Brand 스트라이프 자켓 140호", 20_000, pid="size"),
                    _row(
                        "Brand 스트라이프 자켓 옵션",
                        20_000,
                        pid="size-attribute",
                        size="140호",
                    ),
                ]
            },
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Brand",
        category="자켓",
        search_keywords=["스트라이프"],
        gender_target=GenderTarget.MEN,
    )

    titles = [str(item["title"]) for item in estimate.sample_listings]
    assert len(transport.calls) == 1
    assert all(
        not any(term in title for term in ("아동", "키즈", "주니어", "140호")) for title in titles
    )
    assert estimate.sample_count == 3


def test_adult_strict_search_excludes_other_gender_until_sample_shortfall() -> None:
    from nnos.domain.enums import GenderTarget

    narrow = "Brand 자켓"
    enough_transport = _FakeTransport(
        {
            narrow: {
                "list": [
                    _row("Brand 여성 스트라이프 자켓", 24_000, pid="women"),
                    _row("Brand 남성 스트라이프 자켓 A", 30_000, pid="men-a"),
                    _row("Brand 남성 스트라이프 자켓 B", 32_000, pid="men-b"),
                    _row("Brand 남성 스트라이프 자켓 C", 34_000, pid="men-c"),
                    _row("Brand 공용 스트라이프 자켓", 31_000, pid="unisex"),
                    _row("Brand women stripe 자켓", 29_000, pid="english-women"),
                ]
            },
        }
    )
    enough = BunjangMarketPriceClient(transport=enough_transport).estimate(
        brand="Brand",
        category="자켓",
        search_keywords=["스트라이프"],
        gender_target=GenderTarget.MEN,
    )
    assert len(enough_transport.calls) == 1
    assert all(
        "여성" not in str(item["title"]) and "women" not in str(item["title"]).casefold()
        for item in enough.sample_listings
    )
    assert any("공용" in str(item["title"]) for item in enough.sample_listings)

    short_transport = _FakeTransport(
        {
            narrow: {
                "list": [
                    _row("Brand 남성 스트라이프 자켓 A", 30_000, pid="short-men-a"),
                    _row("Brand 남성 스트라이프 자켓 B", 32_000, pid="short-men-b"),
                ]
            },
        }
    )
    expanded = BunjangMarketPriceClient(transport=short_transport).estimate(
        brand="Brand",
        category="자켓",
        search_keywords=["스트라이프"],
        gender_target=GenderTarget.MEN,
    )
    assert len(short_transport.calls) == 1
    assert expanded.sample_count == 2
    assert all("여성" not in str(item["title"]) for item in expanded.sample_listings)


def test_kids_search_uses_adult_fallback_when_kids_sample_is_below_three() -> None:
    from nnos.domain.enums import GenderTarget

    query = build_search_query(brand="Brand", category="자켓", gender_target=GenderTarget.KIDS)
    adult_query = build_wide_search_query(
        brand="Brand", category="자켓", gender_target=GenderTarget.UNISEX
    )
    transport = _FakeTransport(
        {
            query: {
                "list": [
                    _row("Brand 키즈 자켓 A", 20_000, pid="kids-a"),
                    _row("Brand 아동 자켓 B", 22_000, pid="kids-b"),
                    _row("Brand 남성 자켓 성인", 30_000, pid="adult"),
                ]
            },
            adult_query: {"list": [_row("Brand 남성 자켓 성인", 30_000, pid="adult-fallback")]},
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Brand", category="자켓", gender_target=GenderTarget.KIDS
    )

    assert len(transport.calls) == 3
    assert estimate.sample_count == 3
    assert any("남성" in str(item["title"]) for item in estimate.sample_listings)
    assert any("키즈" in str(item["title"]) for item in estimate.sample_listings)


def test_kids_search_allows_adult_fallback_only_when_first_pass_has_no_kids() -> None:
    from nnos.domain.enums import GenderTarget

    query = build_search_query(brand="Brand", category="자켓", gender_target=GenderTarget.KIDS)
    adult_query = build_wide_search_query(
        brand="Brand", category="자켓", gender_target=GenderTarget.UNISEX
    )
    transport = _FakeTransport(
        {
            query: {"list": [_row("Brand 남성 자켓 성인", 30_000, pid="adult")]},
            adult_query: {"list": [_row("Brand 남성 자켓 성인", 30_000, pid="adult-fallback")]},
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Brand", category="자켓", gender_target=GenderTarget.KIDS
    )

    assert len(transport.calls) == 3
    assert estimate.sample_count == 1
    assert any("남성" in str(item["title"]) for item in estimate.sample_listings)


def test_kids_search_keeps_first_pass_kids_only_when_sample_is_sufficient() -> None:
    from nnos.domain.enums import GenderTarget

    query = build_search_query(brand="Brand", category="자켓", gender_target=GenderTarget.KIDS)
    transport = _FakeTransport(
        {
            query: {
                "list": [
                    _row("Brand 키즈 자켓 A", 20_000, pid="kids-a"),
                    _row("Brand 아동 자켓 B", 22_000, pid="kids-b"),
                    _row("Brand 주니어 자켓 C", 24_000, pid="kids-c"),
                    _row("Brand 남성 자켓 성인", 30_000, pid="adult"),
                ]
            }
        }
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Brand", category="자켓", gender_target=GenderTarget.KIDS
    )

    assert len(transport.calls) == 1
    assert estimate.sample_count == 3
    assert all("남성" not in str(item["title"]) for item in estimate.sample_listings)


def test_fruitsfamily_html_and_jsonld_are_parsed_as_fruitsfamily_listings() -> None:
    from nnos.domain.enums import GenderTarget

    transport = _FakeTransport(
        html_by_platform={
            "fruitsfamily": _jsonld_fruitsfamily_rows(("Test Brand 코트 JSON", 30_000))
            + _next_data_fruitsfamily_rows(("Test Brand 코트 Next", 35_000))
            + _fruitsfamily_cards(("Test Brand 코트 HTML", 40_000))
        }
    )
    client = BunjangMarketPriceClient(transport=transport)

    listings = client._fetch_html_platform(
        "fruitsfamily",
        "Test Brand 코트",
        brand="Test Brand",
        category="코트",
        gender_target=GenderTarget.MEN,
    )

    assert {item.title for item in listings} == {
        "Test Brand 코트 JSON",
        "Test Brand 코트 Next",
        "Test Brand 코트 HTML",
    }
    assert {item.platform for item in listings} == {"fruitsfamily"}
    assert {item.price for item in listings} == {30_000, 35_000, 40_000}
    assert all("fruitsfamily.com" in item.url for item in listings)
    assert len(transport.html_calls) == 1


def test_fruitsfamily_three_consecutive_timeouts_open_circuit_breaker() -> None:
    from nnos.domain.enums import GenderTarget

    class TimeoutTransport:
        def __init__(self) -> None:
            self.calls = 0
            self.timeouts: list[float] = []

        def get_json(
            self,
            _url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> Mapping[str, Any]:
            del headers, timeout_sec
            return {}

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
            raise TimeoutError("timed out")

    transport = TimeoutTransport()
    client = BunjangMarketPriceClient(transport=transport)  # type: ignore[arg-type]
    for _ in range(3):
        assert (
            client._fetch_html_platform(
                "fruitsfamily",
                "Test Brand 코트",
                brand="Test Brand",
                category="코트",
                gender_target=GenderTarget.MEN,
            )
            == []
        )

    assert (
        client._fetch_html_platform(
            "fruitsfamily",
            "Test Brand 코트",
            brand="Test Brand",
            category="코트",
            gender_target=GenderTarget.MEN,
        )
        == []
    )
    assert transport.calls == 3
    assert transport.timeouts == [3.0, 3.0, 3.0]


def test_high_end_bunjang_estimate_includes_fruitsfamily_comparables() -> None:
    query = build_search_query(brand="Test Brand", category="코트")
    transport = _FakeTransport(
        {
            query: {
                "list": [
                    _row("Test Brand 코트 Bunjang A", 30_000, pid="b1"),
                    _row("Test Brand 코트 Bunjang B", 40_000, pid="b2"),
                    _row("Test Brand 코트 Bunjang C", 50_000, pid="b3"),
                ]
            }
        },
        html_by_platform={
            "fruitsfamily": _jsonld_fruitsfamily_rows(("Test Brand 코트 Fruits", 45_000))
        },
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트", market_tier="HIGH_END"
    )

    assert estimate.sample_count == 4
    assert estimate.source == "multi_kr_live"
    assert estimate.platforms_used == ("bunjang", "fruitsfamily")
    assert any(item["platform"] == "fruitsfamily" for item in estimate.sample_listings)
    assert len(transport.html_calls) == 3


def test_shortfall_fallbacks_run_concurrently_and_isolate_one_timeout() -> None:
    query = build_search_query(brand="Test Brand", category="코트")
    all_started = threading.Event()
    lock = threading.Lock()

    class ConcurrentTransport:
        def __init__(self) -> None:
            self.active = 0
            self.max_active = 0

        def get_json(
            self,
            url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> Mapping[str, Any]:
            del headers, timeout_sec
            requested = parse_qs(urlparse(url).query)["q"][0]
            assert requested == query
            return {"list": [_row("Test Brand 코트 Bunjang", 20_000, pid="b1")]}

        def get_text(
            self,
            url: str,
            *,
            headers: Mapping[str, str],
            timeout_sec: float,
        ) -> str:
            del headers, timeout_sec
            host = urlparse(url).netloc
            with lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                if self.active == 3:
                    all_started.set()
            all_started.wait(timeout=1.0)
            with lock:
                self.active -= 1
            if "fruitsfamily.com" in host:
                raise TimeoutError("FruitsFamily timed out")
            if "daangn.com" in host:
                return _jsonld_karrot_rows(("Test Brand 코트 Karrot", 30_000))
            return _joongna_cards(
                ("Test Brand 코트 Joongna A", 40_000),
                ("Test Brand 코트 Joongna B", 50_000),
            )

    transport = ConcurrentTransport()
    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Test Brand", category="코트"
    )

    assert transport.max_active == 3
    assert estimate.sample_count == 4
    assert estimate.platforms_used == ("bunjang", "karrot", "joongna")
    assert estimate.source == "multi_kr_live"


def test_density_cluster_iqr_radius_cap_excludes_high_price_outlier() -> None:
    samples = [
        *((100_000, 1.0, False),) * 3,
        *((120_000, 1.0, False),) * 3,
        (400_000, 1.0, False),
        (900_000, 1.0, False),
    ]

    cluster = _density_peak_cluster(samples)

    assert len(cluster) == 6
    assert {price for price, _weight, _sold in cluster} == {100_000, 120_000}


def test_pid_similar_products_merge_and_bunjang_thumbnail_template_is_resolved() -> None:
    rows = [
        {
            "type": "PRODUCT",
            "pid": f"sim-{index}",
            "productName": f"시리즈(series) 코듀로이 워크 자켓 {index}",
            "productPrice": price,
            "status": 0,
            "isAd": False,
            "productImage": (f"https://media.bunjang.co.kr/product/{index}_w{{res}}.jpg?crop=0"),
        }
        for index, price in enumerate((110_000, 100_000, 110_000, 80_000))
    ]
    transport = _FakeTransport({"pid:452122662": {"data": {"data": rows}}})

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="series;", category="자켓", bunjang_pid="452122662"
    )

    assert estimate.sample_count == 4
    assert {int(item["price_krw"]) for item in estimate.sample_listings} == {
        80_000,
        100_000,
        110_000,
    }
    assert estimate.source == "bunjang_live"
    assert len(estimate.sample_listings) == 4
    assert all("w292.jpg" in str(item["thumbnail_url"]) for item in estimate.sample_listings)
    assert any("product-detail?pid=452122662" in url for url in transport.calls)


def test_similar_product_api_failure_falls_back_to_regular_bunjang_search() -> None:
    query = "시리즈 자켓"
    regular_rows = [
        _row(f"시리즈 자켓 {letter}", price, pid=str(index))
        for index, (letter, price) in enumerate((("A", 60_000), ("B", 70_000), ("C", 80_000)))
    ]
    transport = _FakeTransport(
        {query: {"list": regular_rows}},
        errors_by_query={"pid:99999": TimeoutError("temporary outage")},
    )

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="series;", category="자켓", bunjang_pid="99999"
    )

    assert estimate.sample_count == 3
    assert estimate.query == query
    assert estimate.source == "bunjang_live"


def test_premium_model_similars_exclude_generic_line_when_two_model_hits_exist() -> None:
    rows = [
        {
            "pid": f"onitsuka-{index}",
            "productName": title,
            "productPrice": price,
            "status": 0,
            "isAd": False,
        }
        for index, (title, price) in enumerate(
            (
                ("오니츠카타이거 MEXICO 66 NM 스니커즈", 210_000),
                ("오니츠카타이거 MEXICO 66 NM 1183C522-200 스니커즈", 220_000),
                ("오니츠카타이거 기본 스니커즈", 50_000),
                ("오니츠카타이거 스니커즈 일반형", 60_000),
            )
        )
    ]
    transport = _FakeTransport({"pid:452": {"data": {"data": rows}}})

    estimate = BunjangMarketPriceClient(transport=transport).estimate(
        brand="Onitsuka Tiger",
        category="스니커즈",
        style_code="1183C522-200",
        model_line="MEXICO 66 NM",
        bunjang_pid="452",
    )

    assert estimate.sample_count == 2
    assert all("NM" in str(item["title"]) for item in estimate.sample_listings)
    assert all(int(item["price_krw"]) >= 200_000 for item in estimate.sample_listings)
    search_calls = [url for url in transport.calls if "?q=" in url]
    assert parse_qs(urlparse(search_calls[0]).query)["q"][0] == ("오니츠카타이거 1183C522-200")

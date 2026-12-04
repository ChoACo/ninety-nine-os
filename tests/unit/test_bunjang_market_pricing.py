from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from urllib.error import URLError
from urllib.parse import parse_qs, urlparse

import pytest

from nnos.intelligence.bunjang_market_pricing import (
    BunjangMarketPriceClient,
    BunjangPriceEstimate,
    build_search_query,
    build_wide_search_query,
    resolve_market_recommended_price,
)


class _FakeTransport:
    """Deterministic ``HttpTransport`` keyed by the ``q`` query parameter."""

    def __init__(
        self,
        responses: Mapping[str, Mapping[str, Any]] | None = None,
        *,
        error: Exception | None = None,
    ) -> None:
        self.responses = dict(responses or {})
        self.error = error
        self.calls: list[str] = []

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        del headers, timeout_sec
        self.calls.append(url)
        if self.error is not None:
            raise self.error
        query = parse_qs(urlparse(url).query)["q"][0]
        return self.responses[query]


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
    assert len(transport.calls) == 1


def test_narrow_query_without_samples_falls_back_to_wide_query_once() -> None:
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
    assert estimate.used_wide_query is True
    assert len(transport.calls) == 2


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

    assert decision.source == "llm_fallback"
    assert decision.recommended_krw == 25_000


def test_semi_vintage_guard_survives_low_live_market_estimate() -> None:
    estimate = BunjangPriceEstimate(
        recommended_krw=12_000,
        min_krw=8_000,
        median_krw=10_000,
        max_krw=15_000,
        sample_count=5,
        query="저가 코트",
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

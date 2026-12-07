from __future__ import annotations

from nnos.domain.enums import GenderTarget
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE
from nnos.intelligence.deterministic_query import DeterministicQueryBuilder


def test_series_alias_produces_korean_query_variants() -> None:
    jacket = DeterministicQueryBuilder.build("series;", "자켓", GenderTarget.MEN)
    corduroy = DeterministicQueryBuilder.build(
        "SERIES", "코듀로이 워크 자켓", GenderTarget.MEN
    )

    assert jacket.primary_korean_query == "시리즈 자켓"
    assert corduroy.primary_korean_query == "시리즈 코듀로이 워크 자켓"


def test_style_code_and_premium_model_queries_keep_required_priority() -> None:
    queries = DeterministicQueryBuilder.build(
        "Onitsuka Tiger",
        "스니커즈",
        GenderTarget.MEN,
        style_code="1183C522-200",
        model_line="MEXICO 66 NM",
    )

    assert queries.queries == (
        "오니츠카타이거 1183C522-200",
        "오니츠카타이거 MEXICO 66 NM 스니커즈",
        "ONITSUKA TIGER MEXICO 66 NM 스니커즈",
        "오니츠카타이거 스니커즈",
        "ONITSUKA TIGER 스니커즈",
    )


def test_shared_brand_alias_table_includes_domestic_market_brands() -> None:
    assert len(BRAND_ALIAS_TABLE) >= 80
    for alias in (
        "SERIES",
        "KOLONSPORT",
        "ONITSUKATIGER",
        "WOOYOUNGMI",
        "SOLIDHOMME",
        "SYSTEMHOMME",
        "TIMEHOMME",
        "KUHO",
        "LEMAIRE",
        "SALOMON",
        "ASICS",
        "MUSINSASTANDARD",
        "MATINKIM",
        "NANAMICA",
        "KAPITAL",
    ):
        assert alias in BRAND_ALIAS_TABLE

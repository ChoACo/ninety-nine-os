from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from nnos.domain.enums import GenderTarget
from nnos.intelligence.deterministic_query import DeterministicQueryBuilder
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository


def test_deterministic_query_builder_returns_same_set_ten_times() -> None:
    results = [
        DeterministicQueryBuilder.build(
            "STONE ISLAND", "자켓", GenderTarget.MEN, "7415Q0123"
        )
        for _ in range(10)
    ]

    assert all(result == results[0] for result in results)
    assert results[0].style_query == "스톤아일랜드 7415Q0123"
    assert results[0].primary_korean_query == "스톤아일랜드 자켓"
    assert results[0].primary_english_query == "STONE ISLAND 자켓"


def test_warehouse_tracks_price_and_available_to_sold_transition(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "market-warehouse.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        first_seen = "2026-12-01T09:00:00+09:00"
        repo.upsert_listings(
            [
                {
                    "platform": "bunjang",
                    "remote_key": "item-1",
                    "title": "브랜드 자켓",
                    "price_krw": 50_000,
                    "status": "AVAILABLE",
                }
            ],
            brand_key="브랜드",
            category_key="자켓",
            gender_target="MEN",
            now=first_seen,
        )
        repo.upsert_listings(
            [
                {
                    "platform": "bunjang",
                    "remote_key": "item-1",
                    "title": "브랜드 자켓",
                    "price_krw": 45_000,
                    "status": "SOLD",
                }
            ],
            brand_key="브랜드",
            category_key="자켓",
            gender_target="MEN",
            now="2026-12-02T09:00:00+09:00",
        )
        rows = repo.list_bucket(
            brand_key="브랜드", category_key="자켓", is_kids=False
        )

        assert len(rows) == 1
        assert rows[0]["status"] == "SOLD"
        assert rows[0]["observed_sold_at"] == "2026-12-02T09:00:00+09:00"
        history = json.loads(str(rows[0]["price_history_json"]))
        assert [item["price_krw"] for item in history] == [50_000, 50_000, 45_000]
    finally:
        db.close()


def test_prune_removes_365_day_available_but_preserves_sold_history(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "market-prune.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        now = datetime(2026, 12, 8, tzinfo=UTC)
        stale_seen = (now - timedelta(days=366)).isoformat()
        repo.upsert_listings(
            [
                {
                    "platform": "karrot",
                    "remote_key": "stale-available",
                    "title": "브랜드 코트",
                    "price_krw": 35_000,
                    "status": "AVAILABLE",
                },
                {
                    "platform": "joongna",
                    "remote_key": "old-sold",
                    "title": "브랜드 코트 거래완료",
                    "price_krw": 30_000,
                    "status": "SOLD",
                },
            ],
            brand_key="브랜드",
            category_key="코트",
            now=stale_seen,
        )

        assert repo.prune_stale_records(now=now) == 1
        rows = repo.list_bucket(brand_key="브랜드", category_key="코트", is_kids=False)
        assert len(rows) == 1
        assert rows[0]["status"] == "SOLD"
    finally:
        db.close()


def test_bucket_filter_keeps_kids_and_adult_rows_separate(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "market-gender-scope.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        repo.upsert_listings(
            [
                {
                    "platform": "bunjang",
                    "remote_key": "adult",
                    "title": "브랜드 성인 자켓",
                    "price_krw": 30_000,
                    "gender_target": "UNISEX",
                    "is_kids": False,
                },
                {
                    "platform": "bunjang",
                    "remote_key": "child",
                    "title": "브랜드 키즈 자켓",
                    "price_krw": 20_000,
                    "gender_target": "KIDS",
                    "is_kids": True,
                },
            ],
            brand_key="브랜드",
            category_key="자켓",
        )

        adults = repo.list_bucket(brand_key="브랜드", category_key="자켓", is_kids=False)
        kids = repo.list_bucket(brand_key="브랜드", category_key="자켓", is_kids=True)

        assert [row["remote_key"] for row in adults] == ["adult"]
        assert [row["remote_key"] for row in kids] == ["child"]
    finally:
        db.close()


def test_capacity_guard_prunes_oldest_available_then_oldest_sold(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "market-capacity.sqlite3")
    try:
        repo = MarketWarehouseRepository(db)
        repo.upsert_listings(
            [
                {
                    "platform": "bunjang",
                    "remote_key": "old-sold",
                    "title": "브랜드 코트 판매완료",
                    "price_krw": 20_000,
                    "status": "SOLD",
                }
            ],
            brand_key="브랜드",
            category_key="코트",
            now="2026-12-01T09:00:00+09:00",
        )
        repo.upsert_listings(
            [
                {
                    "platform": "karrot",
                    "remote_key": "new-sold",
                    "title": "브랜드 코트 거래완료",
                    "price_krw": 22_000,
                    "status": "SOLD",
                }
            ],
            brand_key="브랜드",
            category_key="코트",
            now="2026-12-02T09:00:00+09:00",
        )
        repo.upsert_listings(
            [
                {
                    "platform": "joongna",
                    "remote_key": "available",
                    "title": "브랜드 코트",
                    "price_krw": 25_000,
                    "status": "AVAILABLE",
                }
            ],
            brand_key="브랜드",
            category_key="코트",
            now="2026-12-03T09:00:00+09:00",
        )

        assert repo.prune_stale_records(
            now=datetime(2026, 12, 8, tzinfo=UTC), max_rows=1
        ) == 2
        remaining = repo.list_bucket(brand_key="브랜드", category_key="코트", is_kids=False)
        assert len(remaining) == 1
        assert remaining[0]["remote_key"] == "new-sold"
    finally:
        db.close()

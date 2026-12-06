from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlparse

from openpyxl import Workbook

from nnos.intelligence.settlement_importer import (
    BunjangShopHistoryClient,
    ShopSale,
    parse_settlement_workbook,
    seed_historical_sales,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository


class _ShopClient:
    def __init__(self, sales: list[ShopSale]) -> None:
        self.sales = sales

    def list_completed_sales(self, shop_id: str) -> list[ShopSale]:
        assert shop_id == "3089880"
        return self.sales


class _ShopApiTransport:
    def __init__(self) -> None:
        self.urls: list[str] = []

    def get_json(self, url: str, **_kwargs: object) -> dict[str, object]:
        self.urls.append(url)
        path = urlparse(url).path
        if path.endswith("/specs/shop"):
            return {"data": {"searchSpec": {"policyKey": "pw.product.shop"}}}
        if path.endswith("/web/search"):
            return {
                "data": {
                    "responses": {
                        "mainGrid": {
                            "searchResponse": {
                                "data": [
                                    {
                                        "pid": 456123456,
                                        "name": "[M] Nike 울 코트",
                                        "price": 50_000,
                                        "status": "SOLD_OUT",
                                        "favoriteCount": 6,
                                        "updatedAt": "2026-11-01T10:00:00Z",
                                    },
                                    {
                                        "pid": 456123457,
                                        "name": "판매중 제외",
                                        "price": 30_000,
                                        "status": "SELLING",
                                        "updatedAt": "2026-11-01T10:00:00Z",
                                    },
                                ],
                                "cursor": "",
                            }
                        }
                    }
                }
            }
        if path.endswith("/456123456/detail/web"):
            return {
                "data": {
                    "product": {
                        "updatedAt": "2026-11-01T10:00:00Z",
                        "registeredAt": "2026-10-01T10:00:00Z",
                        "metrics": {"viewCount": 123, "favoriteCount": 7},
                        "category": {"id": "310260500", "name": "코트"},
                    }
                }
            }
        raise AssertionError(f"Unexpected public Bunjang request: {url}")


def _make_workbook(path: Path) -> None:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "거래상태",
            "상품명",
            "상품금액",
            "주문일",
            "주문번호",
            "입금정보",
            "구매상점명",
            "사업자번호",
            "현금영수증발행일",
            "현금영수증 승인번호",
        ]
    )
    sheet.append(
        [
            "입금완료",
            "[M] Nike 울 코트",
            50_000,
            datetime(2026, 11, 1),
            "ORDER-1",
            "SENSITIVE-BANK-ACCOUNT",
            "SENSITIVE-SHOP-NAME",
            "SENSITIVE-BIZ-NUMBER",
            "SENSITIVE-CASH-DATE",
            "SENSITIVE-CASH-APPROVAL",
        ]
    )
    sheet.append(
        ["입금완료", "배송비", 3_500, datetime(2026, 11, 1), "ORDER-SHIPPING"]
    )
    sheet.append(
        ["취소", "[L] Adidas 재킷", 30_000, datetime(2026, 11, 2), "ORDER-CANCELLED"]
    )
    sheet.append(
        ["입금완료", "무료 상품", 0, datetime(2026, 11, 2), "ORDER-ZERO"]
    )
    workbook.save(path)


def test_parser_filters_rows_and_does_not_persist_sensitive_values(
    tmp_path: Path,
) -> None:
    workbook_path = tmp_path / "settlement.xlsx"
    _make_workbook(workbook_path)

    parsed = parse_settlement_workbook(workbook_path)

    assert len(parsed) == 1
    assert parsed[0].external_order_id == "ORDER-1"
    assert parsed[0].sold_price_krw == 50_000
    assert parsed[0].sold_month == 11
    with LedgerDatabase(tmp_path / "ledger.sqlite3") as db:
        summary = seed_historical_sales(db=db, xlsx_paths=[workbook_path])
        assert summary.inserted_rows == 1
        with db.read_connection() as conn:
            rows = conn.execute("SELECT * FROM historical_sale_records").fetchall()
        assert len(rows) == 1
        stored_text = " ".join(str(value) for value in rows[0])
        assert "SENSITIVE-" not in stored_text
        assert rows[0]["raw_title"] == "[M] Nike 울 코트"
        assert rows[0]["brand"] == "Nike"
        assert rows[0]["size"] == "M"


def test_repeat_import_is_idempotent(tmp_path: Path) -> None:
    workbook_path = tmp_path / "settlement.xlsx"
    _make_workbook(workbook_path)
    with LedgerDatabase(tmp_path / "ledger.sqlite3") as db:
        first = seed_historical_sales(db=db, xlsx_paths=[workbook_path])
        second = seed_historical_sales(db=db, xlsx_paths=[workbook_path])

        assert first.inserted_rows == 1
        assert first.duplicate_rows == 0
        assert second.inserted_rows == 0
        assert second.duplicate_rows == 1
        assert HistoricalSaleRepository(db).summary_metrics()["total_count"] == 1


def test_shop_match_enriches_official_category_and_sale_metrics(
    tmp_path: Path,
) -> None:
    workbook_path = tmp_path / "settlement.xlsx"
    _make_workbook(workbook_path)
    client = _ShopClient(
        [
            ShopSale(
                pid="456123456",
                raw_title="[M] Nike 울 코트",
                sold_price_krw=50_000,
                sold_at="2026-11-01T10:00:00+09:00",
                sold_month=11,
                likes_at_sale=7,
                category="코트",
                views_at_sale=123,
                listed_at="2026-10-01T10:00:00+09:00",
                days_to_sell=31,
            )
        ]
    )
    with LedgerDatabase(tmp_path / "ledger.sqlite3") as db:
        summary = seed_historical_sales(
            db=db,
            xlsx_paths=[workbook_path],
            shop_id="3089880",
            shop_client=cast(Any, client),
        )

        records = HistoricalSaleRepository(db).list_records()

    assert summary.matched_rows == 1
    assert summary.inserted_rows == 1
    assert len(records) == 1
    assert records[0].remote_listing_id == "456123456"
    assert records[0].category == "코트"
    assert records[0].days_to_sell == 31
    assert records[0].views_at_sale == 123
    assert records[0].likes_at_sale == 7


def test_public_shop_client_uses_verified_page_search_and_detail_responses() -> None:
    transport = _ShopApiTransport()

    sales = BunjangShopHistoryClient(transport=cast(Any, transport)).list_completed_sales(
        "3089880"
    )

    assert len(sales) == 1
    assert sales[0].pid == "456123456"
    assert sales[0].category == "코트"
    assert sales[0].views_at_sale == 123
    assert sales[0].likes_at_sale == 7
    assert sales[0].days_to_sell == 31
    assert any(urlparse(url).path.endswith("/specs/shop") for url in transport.urls)
    assert any(urlparse(url).path.endswith("/web/search") for url in transport.urls)
    assert any(
        urlparse(url).path.endswith("/456123456/detail/web") for url in transport.urls
    )


def test_shop_fetch_failure_falls_back_to_settlement_only(tmp_path: Path) -> None:
    workbook_path = tmp_path / "settlement.xlsx"
    _make_workbook(workbook_path)

    class BrokenClient:
        def list_completed_sales(self, shop_id: str) -> list[ShopSale]:
            raise RuntimeError("offline")

    with LedgerDatabase(tmp_path / "ledger.sqlite3") as db:
        summary = seed_historical_sales(
            db=db,
            xlsx_paths=[workbook_path],
            shop_id="3089880",
            shop_client=cast(Any, BrokenClient()),
        )

    assert summary.inserted_rows == 1
    assert summary.shop_fetch_error == "offline"


def test_database_has_only_expected_historical_record_columns(tmp_path: Path) -> None:
    db_path = tmp_path / "ledger.sqlite3"
    with LedgerDatabase(db_path) as db:
        with db.read_connection() as conn:
            columns = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(historical_sale_records)")
            }
    assert "입금정보" not in columns
    assert "구매상점명" not in columns
    assert "사업자번호" not in columns
    assert "현금영수증발행일" not in columns
    assert "현금영수증 승인번호" not in columns

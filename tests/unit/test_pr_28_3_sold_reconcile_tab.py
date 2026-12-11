from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-28-3-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "sold-reconcile.sqlite3")
    yield db
    db.close()


def _create_sku(
    db: LedgerDatabase,
    suffix: str,
    *,
    state: SkuState,
    sold_channel: str | None = None,
    sold_price: int | None = None,
    sold_at: str | None = None,
    brand: str = "브랜드",
) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-PR283-{suffix}",
        content_uid=f"pr283-content-{suffix}",
        title=f"대조 상품 {suffix}",
        brand=brand,
        size="M",
        category="의류",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            UPDATE skus
            SET state = ?, sold_channel = ?, final_sold_price = ?, sold_at = ?
            WHERE sku_id = ?;
            """,
            (state.value, sold_channel, sold_price, sold_at, sku.sku_id),
        )
    return sku.sku_id


def _add_bunjang_listing(
    db: LedgerDatabase,
    sku_id: str,
    *,
    pid: str,
    status: ListingStatus,
    price: int = 25_000,
) -> None:
    ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=pid,
        remote_url=f"https://m.bunjang.co.kr/products/{pid}",
        listed_price_krw=price,
        listing_status=status,
    )


def _finish_view_task(view: InventoryMatrixView) -> None:
    task = view._task
    if task is not None and task.isRunning():
        task.wait()


def test_sold_reconcile_tab_queries_union_and_filters_platform_summary(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    band_hidden_id = _create_sku(
        ledger_db,
        "BAND-HIDDEN",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=10_000,
        sold_at="2026-12-11T10:00:00+09:00",
    )
    band_active_id = _create_sku(
        ledger_db,
        "BAND-ACTIVE",
        state=SkuState.SOLD,
        sold_channel="band",
        sold_price=20_000,
        sold_at="2026-12-10T10:00:00+09:00",
    )
    hidden_unsold_id = _create_sku(
        ledger_db,
        "HIDDEN-UNSOLD",
        state=SkuState.LISTED,
        brand="숨김브랜드",
    )
    bunjang_sold_id = _create_sku(
        ledger_db,
        "BUNJANG-SOLD",
        state=SkuState.SOLD,
        sold_channel="bunjang",
        sold_price=30_000,
        sold_at="2026-12-09T10:00:00+09:00",
    )
    _add_bunjang_listing(
        ledger_db,
        band_hidden_id,
        pid="pid-band-hidden",
        status=ListingStatus.DELISTED,
    )
    _add_bunjang_listing(
        ledger_db,
        band_active_id,
        pid="pid-band-active",
        status=ListingStatus.ACTIVE,
    )
    _add_bunjang_listing(
        ledger_db,
        hidden_unsold_id,
        pid="pid-unsold-hidden",
        status=ListingStatus.DELISTED,
    )
    _add_bunjang_listing(
        ledger_db,
        bunjang_sold_id,
        pid="pid-bunjang-sold",
        status=ListingStatus.DELISTED,
    )

    view = InventoryMatrixView(ledger_db)
    try:
        _finish_view_task(view)
        assert view.session_tabs.count() == 4
        assert view.session_tabs.tabText(3) == "💰 판매완료 · 숨김 대조"
        view.session_tabs.setCurrentIndex(3)

        rows = {row["sku_id"]: row for row in view._sold_reconcile_all_rows}
        assert set(rows) == {
            band_hidden_id,
            band_active_id,
            hidden_unsold_id,
            bunjang_sold_id,
        }
        assert rows[band_hidden_id]["reconcile_code"] == "OK_BAND_HIDDEN"
        assert rows[band_active_id]["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE"
        assert rows[hidden_unsold_id]["reconcile_code"] == "BJ_HIDDEN_UNSOLD"
        assert rows[bunjang_sold_id]["reconcile_code"] == "OK_BJ_SOLD"
        assert view.sold_reconcile_table.rowCount() == 3
        assert view.sold_reconcile_summary_label.text() == (
            "판매완료 3건 (번개장터 1 · 네이버밴드 2 · 기타 0) · 총 매출 ₩60,000 | "
            "번장 숨김 3건 · 불일치: 번장숨김필요 1건 · 판매기록없는숨김 1건"
        )
        assert view.sold_reconcile_filter_buttons["SOLD"].text() == "전체 판매완료 (3)"
        assert (
            view.sold_reconcile_filter_buttons["BAND_SOLD_BJ_ACTIVE"].text()
            == "⚠️ 밴드판매 · 번장 노출중 (1)"
        )
        assert (
            view.sold_reconcile_filter_buttons["BJ_HIDDEN_UNSOLD"].text()
            == "⚠️ 번장숨김 · 판매기록 없음 (1)"
        )
        assert view.sold_reconcile_filter_buttons["ALL"].text() == "전체 대조 (4)"

        view.sold_reconcile_filter_buttons["BAND_SOLD_BJ_ACTIVE"].click()
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 8).text() == "⚠️ 번장 숨김 필요"
        view.sold_reconcile_filter_buttons["BJ_HIDDEN_UNSOLD"].click()
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 8).text() == "⚠️ 판매기록 없는 숨김"
        view.sold_reconcile_filter_buttons["SOLD"].click()
        assert view.sold_reconcile_table.rowCount() == 3

        view.sold_reconcile_filter_buttons["ALL"].click()
        assert view.sold_reconcile_table.rowCount() == 4
        view.sold_platform_combo.setCurrentIndex(
            view.sold_platform_combo.findData("band")
        )
        assert view.sold_reconcile_table.rowCount() == 2
        view.sold_platform_combo.setCurrentIndex(
            view.sold_platform_combo.findData("bunjang")
        )
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 1).text() == "대조 상품 BUNJANG-SOLD"
        view.sold_platform_combo.setCurrentIndex(
            view.sold_platform_combo.findData("other")
        )
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 1).text() == "대조 상품 HIDDEN-UNSOLD"

        view.sold_platform_combo.setCurrentIndex(0)
        view.sold_search_input.setText("숨김브랜드")
        assert view.sold_reconcile_table.rowCount() == 1
        assert view.sold_reconcile_table.item(0, 1).text() == "대조 상품 HIDDEN-UNSOLD"
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import GenderTarget
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-28-2-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "band-status-filters.sqlite3")
    yield db
    db.close()


def _finish_view_task(view: InventoryMatrixView) -> None:
    task = view._task
    if task is not None and task.isRunning():
        task.wait()


def test_confirmed_band_url_keeps_permanent_match_after_reload_and_live_scan(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-PR282-SOLD",
        content_uid="pr282-sold-content",
        title="영구 매칭 나이키 자켓",
        brand="나이키",
        size="M",
        category="자켓",
        gender_target=GenderTarget.WOMEN,
    )
    post_url = "https://www.band.us/band/123/post/permanent"
    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            UPDATE skus
            SET state = 'SOLD', sold_channel = 'band', sold_account_id = 'slot2',
                sold_reference_url = ?, final_sold_price = 14500,
                sold_at = '2026-12-11T13:00:00+09:00'
            WHERE sku_id = ?;
            """,
            (post_url, sku.sku_id),
        )
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                body_text, brand, size, gender_target, category, list_price_krw,
                comment_count, comments_summary, is_sold, sold_price_krw, scraped_at
            ) VALUES (?, '123', 'slot2', 1, ?, ?, ?, '나이키', 'M', 'WOMEN',
                      '자켓', 20000, 2, '14,500원 판매완료', 1, 14500, ?);
            """,
            (
                "post-permanent",
                post_url,
                "2026-12-11T12:00:00+09:00",
                "나이키 자켓\n판매합니다",
                "2026-12-11T13:01:00+09:00",
            ),
        )

    view = InventoryMatrixView(ledger_db)
    try:
        _finish_view_task(view)
        view._refresh_band_sold_table()
        persisted = view._band_all_rows[0]
        assert persisted["status_label"] == "판매확정 완료"
        assert persisted["matched_sku_id"] == sku.sku_id
        assert persisted["matched_sku_title"] == "영구 매칭 나이키 자켓"
        assert persisted["match_rationale"] == "판매확정 완료 (영구 매칭)"
        assert persisted["sold_price_krw"] == 14_500

        view.band_status_filter_buttons["판매확정 완료"].click()
        checkbox = view.band_sold_table.item(0, 0)
        assert checkbox is not None
        assert checkbox.checkState() == Qt.CheckState.Unchecked
        assert not checkbox.flags() & Qt.ItemFlag.ItemIsEnabled

        view._apply_band_scan_result(
            {
                "rows": [
                    {
                        "account_id": "slot2",
                        "status_label": "낙찰 확정",
                        "sold_price_krw": 14_500,
                        "title": "나이키 자켓",
                        "posted_at": "2026-12-11T12:00:00+09:00",
                        "post_url": post_url,
                        "matched_sku_id": "temporary-match",
                        "matched_sku_title": "임시 매칭",
                        "match_rationale": "임시 후보 매칭",
                    }
                ]
            }
        )
        live = view._band_all_rows[0]
        assert live["status_label"] == "판매확정 완료"
        assert live["matched_sku_id"] == sku.sku_id
        assert live["matched_sku_title"] == "영구 매칭 나이키 자켓"
        assert live["match_rationale"] == "판매확정 완료 (영구 매칭)"
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 7).text() == "영구 매칭 나이키 자켓"
        assert view.band_sold_table.item(0, 7).text() != "미매칭"
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp


def _filter_row(
    status: str, date: str, title: str, *, is_sold: bool = False
) -> dict[str, object]:
    return {
        "account_id": "default",
        "status_label": status,
        "sold_price_krw": 12_000 if status != "진행중" else None,
        "list_price_krw": 12_000,
        "posted_at": f"{date}T10:00:00+09:00",
        "title": title,
        "size": "M",
        "comment_count": 1,
        "post_url": f"https://www.band.us/band/123/post/{title}",
        "matched_sku_id": "",
        "matched_sku_title": "",
        "match_rationale": "미매칭",
        "is_sold": is_sold,
    }


def test_band_status_and_date_filters_cross_filter_and_count_rows(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        _finish_view_task(view)
        view._apply_band_scan_result(
            {
                "rows": [
                    _filter_row("낙찰 확정", "2026-12-11", "confirmed"),
                    _filter_row("입찰 후보", "2026-12-11", "bid"),
                    _filter_row(
                        "판매확정 완료", "2026-12-10", "completed", is_sold=True
                    ),
                    _filter_row("진행중", "2026-12-10", "running"),
                ]
            }
        )

        assert view.band_status_filter_buttons["낙찰 확정"].isChecked()
        assert view.band_sold_table.rowCount() == 1
        assert view.band_status_filter_buttons["낙찰 확정"].text() == "낙찰 확정(대기) (1)"
        assert view.band_status_filter_buttons["입찰 후보"].text() == "입찰 후보 (1)"
        assert view.band_status_filter_buttons["판매확정 완료"].text() == "판매확정 완료 (1)"
        assert view.band_status_filter_buttons["ALL"].text() == "전체 (4)"
        assert view.band_summary_label.text() == (
            "낙찰 확정(대기) 1건 · 입찰 후보 1건 · "
            "판매확정 완료 1건 · 전체 4건"
        )
        assert view.band_date_combo.itemText(0) == "전체 날짜"
        assert view.band_date_combo.itemText(1) == "2026-12-11 (2건)"
        assert view.band_date_combo.itemText(2) == "2026-12-10 (2건)"

        view.band_status_filter_buttons["입찰 후보"].click()
        assert view.band_sold_table.rowCount() == 1
        view.band_date_combo.setCurrentIndex(2)
        assert view.band_date_combo.currentData() == "2026-12-10"
        assert view.band_sold_table.rowCount() == 0

        view.band_status_filter_buttons["판매확정 완료"].click()
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 2).text() == "판매확정 완료"

        view.band_status_filter_buttons["ALL"].click()
        assert view.band_sold_table.rowCount() == 2
        view.band_date_combo.setCurrentIndex(0)
        assert view.band_sold_table.rowCount() == 4
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp


def test_band_daily_table_and_date_combo_stay_synchronized(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        _finish_view_task(view)
        view._apply_band_scan_result(
            {
                "rows": [
                    _filter_row("낙찰 확정", "2026-12-11", "confirmed"),
                    _filter_row("입찰 후보", "2026-12-10", "bid"),
                ]
            }
        )
        view.band_status_filter_buttons["ALL"].click()

        daily_row = next(
            row
            for row in range(view.band_daily_table.rowCount())
            if view.band_daily_table.item(row, 0).text() == "2026-12-10"
        )
        view.band_daily_table.cellClicked.emit(daily_row, 0)
        assert view.band_date_combo.currentData() == "2026-12-10"
        assert view.band_sold_table.rowCount() == 1

        view.band_date_combo.setCurrentIndex(view.band_date_combo.findData("2026-12-11"))
        assert view.band_daily_table.currentRow() == 0
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 2).text() == "낙찰 확정"
    finally:
        _finish_view_task(view)
        view.close()
    _ = qapp

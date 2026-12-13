"""PR-31.2 tests for the simplified 30-day BAND workspace."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import KST
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-31-2-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-31-2.sqlite3")
    yield db
    db.close()


def _wait_for_view(view: InventoryMatrixView) -> None:
    task = view._task
    if task is not None and task.isRunning():
        task.wait()


def _band_row(posted_date: str, title: str, *, sold: bool = False) -> dict[str, object]:
    return {
        "account_id": "default",
        "status_label": "판매확정" if sold else "게시중",
        "posted_at": f"{posted_date}T12:00:00+09:00",
        "title": title,
        "size": "M",
        "sold_price_krw": 12_000 if sold else None,
        "list_price_krw": 15_000,
        "comment_count": 1,
        "winning_or_last_comment": "@buyer 12" if sold else "최근 댓글",
        "post_url": f"https://www.band.us/band/123/post/{title}",
        "matched_sku_id": "sku-1" if sold else "",
        "matched_sku_title": "상품" if sold else "",
        "match_rationale": "확정" if sold else "미매칭",
        "is_sold": sold,
    }


def test_inventory_band_tab_uses_two_filters_and_only_recent_30_days(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    today = datetime.now(KST).date()
    boundary = (today - timedelta(days=30)).isoformat()
    too_old = (today - timedelta(days=31)).isoformat()
    view = InventoryMatrixView(ledger_db)
    try:
        _wait_for_view(view)
        view._apply_band_scan_result(
            {
                "rows": [
                    _band_row(boundary, "30일 경계 게시물"),
                    _band_row(today.isoformat(), "최근 판매확정", sold=True),
                    _band_row(too_old, "31일 초과 게시물"),
                ]
            }
        )

        assert set(view.band_status_filter_buttons) == {"POSTED", "SOLD"}
        assert [
            view.band_status_filter_buttons[key].text().rsplit(" (", 1)[0]
            for key in ("POSTED", "SOLD")
        ] == ["게시 상품 (30일)", "판매확정 완료"]
        assert view.band_status_filter_buttons["POSTED"].isChecked()
        assert len(view._band_all_rows) == 2
        assert {row["title"] for row in view._band_all_rows} == {
            "30일 경계 게시물",
            "최근 판매확정",
        }
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 2).text() == "게시중"

        view.band_status_filter_buttons["SOLD"].click()
        assert view.band_sold_table.rowCount() == 1
        assert view.band_sold_table.item(0, 2).text() == "판매확정"
        assert [
            view.band_daily_table.horizontalHeaderItem(column).text()
            for column in range(view.band_daily_table.columnCount())
        ] == ["날짜", "판매 건수", "판매 금액 합계", "판매 상품 내역"]
        assert "입찰 후보" not in view.band_summary_label.text()
        assert "낙찰 확정" not in view.band_sales_total_label.text()
    finally:
        _wait_for_view(view)
        view.close()
    _ = qapp


def test_band_workspace_tabs_are_profile_scoped_and_have_no_disposal_duplicate(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    ninety_nine = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    damine_db = LedgerDatabase(ledger_db.db_path.parent / "pr-31-2-damine.sqlite3")
    damine = MissionControlWindow(damine_db, store_profile_id="damine")
    try:
        assert [
            ninety_nine.band_workspace.tabText(index)
            for index in range(ninety_nine.band_workspace.count())
        ] == [
            "🎨 밴드 작업실",
            "📋 30일 게시 · 판매확정",
            "📅 예약 · 로테이션",
        ]
        assert [
            damine.band_workspace.tabText(index)
            for index in range(damine.band_workspace.count())
        ] == [
            "🎨 밴드 작업실",
            "📋 30일 게시 · 판매확정",
            "📅 예약 · 로테이션",
            "🕘 9시 마감 · 권한",
        ]
        for window in (ninety_nine, damine):
            assert all(
                "저가 처분 추천" not in window.band_workspace.tabText(index)
                for index in range(window.band_workspace.count())
            )
    finally:
        ninety_nine.close()
        damine.close()
        damine_db.close()
    _ = qapp


def test_legacy_band_learning_buttons_are_hidden_from_reservation_flow(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    window = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    try:
        legacy_buttons = (
            window.cashflow.band_match_button,
            window.cashflow.band_learning_button,
            window.cashflow.band_daily_button,
        )
        assert all(button.isHidden() for button in legacy_buttons)
        assert window.band_workspace.widget(2) is window.cashflow.band_reservation_tab
    finally:
        window.close()
    _ = qapp


def test_hud_views_still_contain_no_raw_sql() -> None:
    views_dir = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    source_files = tuple(views_dir.rglob("*.py"))
    assert source_files
    for source_path in source_files:
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name

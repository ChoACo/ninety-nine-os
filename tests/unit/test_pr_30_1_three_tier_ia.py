from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication, QLabel

from nnos.hud.app import MissionControlWindow
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-1-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr-30-1.sqlite3")
    yield db
    db.close()


def test_six_menu_sidebar_routes_to_three_tier_hubs(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    try:
        assert [button.text() for button in window.nav_buttons] == [
            "📊 관제 대시보드 ▾",
            "🎨 원장 작업실",
            "📦 통합 관리 ▸",
            "⚡ 번개장터 ▸",
            "🟢 네이버밴드 ▸",
            "⚙ 설정 · 로그인",
        ]
        expected = (
            window.dashboard_hub,
            window.studio,
            window.inventory_matrix,
            window.bunjang_workspace,
            window.band_workspace,
            window.settings,
        )
        for button, target in zip(window.nav_buttons, expected, strict=True):
            button.click()
            assert window.stack.currentWidget() is target
        assert [widget.text() for widget in window.sidebar.findChildren(QLabel)] == [
            "OS 코어",
            "판매 채널",
            "시스템",
        ]
    finally:
        window.close()
    _ = qapp


def test_dashboard_hub_exception_count_and_tab_entry(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db)  # type: ignore[arg-type]
    try:
        window._set_exception_count(3)
        assert window.dashboard_hub.tabText(1) == "⚠ 예외 승인함 (3)"
        assert window.nav_buttons[0].text() == "📊 관제 대시보드 (⚠3) ▾"
        assert window.nav_groups[0].sub_buttons[1].text() == "⚠ 예외 승인함 (3)"
        window.dashboard_hub.open_exceptions_tab()
        assert window.dashboard_hub.currentWidget() is window.exceptions
        window._set_exception_count(0)
        assert window.dashboard_hub.tabText(1) == "⚠ 예외 승인함 (0)"
        assert window.nav_buttons[0].text() == "📊 관제 대시보드 ▾"
    finally:
        window.close()
    _ = qapp


def test_channel_workspaces_keep_three_tabs_and_guard_band_permissions(
    qapp: object, ledger_db: object
) -> None:
    window = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")  # type: ignore[arg-type]
    try:
        assert [window.bunjang_workspace.tabText(i) for i in range(4)] == [
            "🎨 번장 작업실",
            "⚡ 번장 상품 · 동기화",
            "📈 가격 · 노출 최적화 (0)",
            "🔥 번장 급매 · 복구",
        ]
        assert [window.band_workspace.tabText(i) for i in range(3)] == [
            "🎨 밴드 작업실",
            "📋 30일 게시 · 판매확정",
            "📅 예약 · 로테이션",
        ]
        assert window.band_workspace.count() == 3
        assert all(
            "저가 처분" not in window.band_workspace.tabText(i)
            for i in range(window.band_workspace.count())
        )
        assert window.bunjang_workspace.widget(1).layout().itemAt(0).widget() is not None
        assert window.band_workspace.widget(1) is window.band_workspace.sales_scan_view
        assert window.band_workspace.widget(2) is window.cashflow.band_reservation_tab
        assert window.band_workspace.count() == 3
        assert window.band_workspace.indexOf(window.optimization.band_tab) == -1
        assert window.inventory_matrix.band_comment_close_button.isHidden()
        assert not window.inventory_matrix.band_comment_close_button.isEnabled()
    finally:
        window.close()

    damine_db = LedgerDatabase(ledger_db.db_path.parent / "damine-pr-30-1.sqlite3")
    damine = MissionControlWindow(damine_db, store_profile_id="damine")
    try:
        QTest.qWait(100)
        assert [damine.band_workspace.tabText(i) for i in range(4)] == [
            "🎨 밴드 작업실",
            "📋 30일 게시 · 판매확정",
            "📅 예약 · 로테이션",
            "🕘 9시 마감 · 권한",
        ]
        guard = damine.band_workspace.widget(3).findChild(
            QLabel, "bandPermissionGuard"
        )
        assert guard is not None
        assert "21:00 댓글 마감 / 21:30 댓글 열기" in guard.text()
        assert not damine.inventory_matrix.band_comment_close_button.isHidden()
        assert damine.inventory_matrix.band_comment_close_button.isEnabled()
        assert "21:00 댓글 마감" in damine.inventory_matrix.band_permission_status_label.text()
    finally:
        damine.close()
        damine_db.close()
    _ = qapp


def test_every_hud_view_file_avoids_raw_sql() -> None:
    views_dir = Path(__file__).parents[2] / "src" / "nnos" / "hud" / "views"
    source_files = tuple(views_dir.glob("*.py"))
    assert source_files
    for source_path in source_files:
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name

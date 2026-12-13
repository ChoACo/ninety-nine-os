"""PR-31.3 tests for animated, single-layer accordion navigation."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import QEasingCurve
from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from nnos.hud.app import MissionControlWindow
from nnos.hud.widgets.accordion_sidebar import AccordionNavGroup
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-31-3-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-31-3.sqlite3")
    yield db
    db.close()


def test_accordion_group_uses_animated_expand_collapse_and_active_subcategory(
    qapp: QApplication,
) -> None:
    selected: list[str] = []
    group = AccordionNavGroup("📦 통합 관리")
    first = group.add_subcategory("전체 재고", lambda: selected.append("inventory"))
    group.add_subcategory("판매완료 · 숨김 대조", lambda: selected.append("sold"))
    try:
        assert group.sub_container.maximumHeight() == 0
        assert not group.is_expanded
        assert group.header_button.text().endswith("▸")
        group.header_button.click()
        assert group.is_expanded
        assert group.animation.duration() == 180
        assert group.animation.easingCurve().type() == QEasingCurve.Type.OutCubic
        QTest.qWait(45)
        assert group.sub_container.maximumHeight() > 0
        QTest.qWait(180)
        assert group.sub_container.maximumHeight() >= first.sizeHint().height()
        assert group.header_button.text().endswith("▾")

        group.sub_buttons[1].click()
        assert selected == ["sold"]
        assert group.sub_buttons[1].property("subNavActive") is True
        assert first.property("subNavActive") is False

        group.header_button.click()
        QTest.qWait(220)
        assert not group.is_expanded
        assert group.sub_container.maximumHeight() == 0
        assert group.sub_container.isHidden()
        assert group.header_button.text().endswith("▸")
    finally:
        group.close()
    _ = qapp


def test_sidebar_subcategories_route_to_stack_and_internal_tabs(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    window = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    try:
        assert len(window.nav_buttons) == 6
        assert window.nav_groups[0].sub_buttons[1].text() == "⚠ 예외 승인함 (0)"

        window.nav_groups[0].sub_buttons[1].click()
        assert window.stack.currentWidget() is window.dashboard_hub
        assert window.dashboard_hub.currentIndex() == 1
        assert window.nav_groups[0].sub_buttons[1].property("subNavActive") is True

        window.nav_groups[2].sub_buttons[1].click()
        assert window.stack.currentWidget() is window.inventory_matrix
        assert window.inventory_matrix.session_tabs.currentIndex() == 1

        window.nav_groups[3].sub_buttons[3].click()
        assert window.stack.currentWidget() is window.bunjang_workspace
        assert window.bunjang_workspace.currentIndex() == 3

        window.nav_groups[4].sub_buttons[2].click()
        assert window.stack.currentWidget() is window.band_workspace
        assert window.band_workspace.currentIndex() == 2
        assert window.nav_groups[3].is_expanded is False
        assert window.nav_groups[4].is_expanded is True

        window.nav_buttons[1].click()
        assert window.stack.currentWidget() is window.studio
        assert window.nav_buttons[1].text() == "🎨 원장 작업실"
    finally:
        window.close()
    _ = qapp


def test_all_workspace_tab_bars_are_hidden(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        tab_widgets = (
            window.dashboard_hub,
            window.inventory_matrix.session_tabs,
            window.bunjang_workspace,
            window.band_workspace,
        )
        assert all(widget.tabBar().isHidden() for widget in tab_widgets)
    finally:
        window.close()
    _ = qapp


def test_band_sidebar_permission_subcategory_is_damine_only(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    ninety_nine = MissionControlWindow(ledger_db, store_profile_id="ninety_nine")
    damine_db = LedgerDatabase(ledger_db.db_path.parent / "pr-31-3-damine.sqlite3")
    damine = MissionControlWindow(damine_db, store_profile_id="damine")
    try:
        assert [button.text() for button in ninety_nine.nav_groups[4].sub_buttons] == [
            "밴드 작업실",
            "30일 게시 · 판매확정",
            "예약 · 로테이션",
        ]
        assert [button.text() for button in damine.nav_groups[4].sub_buttons] == [
            "밴드 작업실",
            "30일 게시 · 판매확정",
            "예약 · 로테이션",
            "9시 마감 · 권한",
        ]
    finally:
        ninety_nine.close()
        damine.close()
        damine_db.close()
    _ = qapp


def test_hud_views_remain_free_of_raw_sql() -> None:
    views_dir = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    for source_path in views_dir.rglob("*.py"):
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name

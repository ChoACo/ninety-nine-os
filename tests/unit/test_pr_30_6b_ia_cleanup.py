from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QPushButton

from nnos.hud.app import MissionControlWindow
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-6b-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr-30-6b.sqlite3")
    yield db
    db.close()


def test_bunjang_workspace_has_no_band_liquidation_or_optimization_tabs(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        cashflow_tabs = window.cashflow.sub_tabs
        assert cashflow_tabs.count() == 1
        assert cashflow_tabs.tabText(0) == "⚡ 번개장터 급매"
        assert cashflow_tabs.tabBar().isHidden()
        assert window.bunjang_workspace.tabText(2) == "🔥 번장 급매 · 복구"

        optimization_tabs = window.optimization.subtabs
        assert optimization_tabs.count() == 1
        assert "밴드 저가 처분" not in optimization_tabs.tabText(0)
        assert window.optimization.band_tab not in [
            optimization_tabs.widget(index)
            for index in range(optimization_tabs.count())
        ]
    finally:
        window.close()
    _ = qapp


def test_band_workspace_includes_visible_disposal_recommendations(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        index = window.band_workspace.indexOf(window.optimization.band_tab)
        assert index >= 0
        assert window.band_workspace.tabText(index) == "🏷 밴드 저가 처분 추천"
        assert window.optimization.band_tab.isHidden() is False
    finally:
        window.close()
    _ = qapp


def test_inventory_matrix_action_bars_do_not_offer_remote_delete(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        pages = (
            window.inventory_matrix.session_tabs.widget(0),
            window.bunjang_workspace.widget(0),
        )
        for page in pages:
            assert page is not None
            delete_buttons = [
                button
                for button in page.findChildren(QPushButton)
                if "선택 원격 삭제" in button.text()
            ]
            assert delete_buttons == []
    finally:
        window.close()
    _ = qapp


def test_dashboard_legacy_catchup_checkpoint_card_is_hidden(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        assert window.dashboard.checkpoint_frame.isHidden()
        assert window.dashboard.catchup_button.isHidden()
    finally:
        window.close()
    _ = qapp


def test_hud_view_files_contain_no_raw_sql() -> None:
    views_dir = Path(__file__).parents[2] / "src" / "nnos" / "hud" / "views"
    source_files = tuple(views_dir.glob("*.py"))
    assert source_files
    for source_path in source_files:
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name

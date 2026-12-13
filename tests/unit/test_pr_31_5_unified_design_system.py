"""PR-31.5 regression checks for the shared HUD design system."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QFrame, QPushButton, QTableWidget

from nnos.hud.app import MissionControlWindow
from nnos.hud.theme import DARK_MONOCHROME_QSS
from nnos.hud.widgets.design_system import (
    apply_unified_table_style,
    make_page_header,
    set_button_variant,
    style_surface_card,
)
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-31-5-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-31-5.sqlite3")
    yield db
    db.close()


def test_theme_contains_shared_semantic_roles_and_button_variants() -> None:
    assert 'QLabel[role="pageTitle"]' in DARK_MONOCHROME_QSS
    assert 'QFrame[role="surfaceCard"]' in DARK_MONOCHROME_QSS
    assert 'QFrame[role="kpiCard"]' in DARK_MONOCHROME_QSS
    assert 'QPushButton[variant="primary"]' in DARK_MONOCHROME_QSS
    assert 'QPushButton[variant="subtle"]' in DARK_MONOCHROME_QSS
    assert 'QTableWidget, QTableView' in DARK_MONOCHROME_QSS


def test_design_system_helpers_assign_properties_and_table_metrics(
    qapp: QApplication,
) -> None:
    header = make_page_header("대시보드", "운영 현황")
    title = header.findChild(type(header.title_label), "pageTitleLabel")
    assert title is not None
    assert title.text() == "대시보드"
    assert title.property("role") == "pageTitle"
    assert header.subtitle_label.text() == "운영 현황"

    table = QTableWidget(0, 2)
    apply_unified_table_style(table)
    assert table.property("unifiedTable") is True
    assert table.horizontalHeader().minimumHeight() == 34
    assert table.horizontalHeader().maximumHeight() == 34
    assert table.verticalHeader().defaultSectionSize() == 30

    button = QPushButton("확인")
    set_button_variant(button, "primary")
    assert button.property("variant") == "primary"

    card = QFrame()
    style_surface_card(card, "kpiCard")
    assert card.property("role") == "kpiCard"
    table.close()
    card.close()
    header.close()
    button.close()
    _ = qapp


def test_hud_views_contain_no_neon_colors_or_raw_sql() -> None:
    views_dir = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"
    neon = re.compile(r"#(?:db2777|9333ea|ec4899)", re.IGNORECASE)
    raw_sql_markers = ("read_connection(", "write_transaction(", ".execute(")
    for source_path in views_dir.rglob("*.py"):
        source = source_path.read_text(encoding="utf-8")
        assert neon.search(source) is None, source_path.name
        for marker in raw_sql_markers:
            assert marker not in source, f"{source_path.name}: {marker}"


def test_main_window_mounts_all_sessions_without_errors(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        assert window.stack.count() >= 6
        assert window.dashboard is not None
        assert window.inventory_matrix is not None
        assert window.bunjang_workspace is not None
        assert window.band_workspace is not None
    finally:
        window.close()
    _ = qapp

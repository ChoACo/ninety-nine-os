from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.hud.app import MissionControlWindow
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.ledger.connection import LedgerDatabase
from nnos.services.cashflow_service import CashflowPolicy


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-6c-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr-30-6c.sqlite3")
    yield db
    db.close()


def test_studio_hides_fruits_readiness_and_limits_copy_preview_height(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        studio = window.studio
        assert studio.fruits_readiness_label.isHidden() is True
        assert studio.platform_copy_preview.maximumHeight() <= 72
        assert studio.reconcile_channel_input.placeholderText() == "미등록 대상 없음"
    finally:
        window.close()
    _ = qapp


def test_cashflow_hides_sourcing_cost_and_uses_compact_korean_headers_and_tiers(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    view = CashflowLiquidationView(ledger_db)
    try:
        assert view.table.isColumnHidden(6)
        assert view.table.horizontalHeaderItem(7).text() == "예상원가"
        assert view.table.horizontalHeaderItem(10).text() == "최저방어가"

        tiers = {
            "MAINSTREAM": "주류",
            "HIGH_END": "고가",
            "NON_MAINSTREAM": "비주류",
        }
        view.table.setRowCount(len(tiers))
        for row, (tier, label) in enumerate(tiers.items()):
            candidate = SimpleNamespace(
                sku_id=f"sku-{row}",
                title="상품명",
                brand="브랜드",
                size="M",
                market_tier=tier,
                sourcing_cost_krw=10_000,
                estimated_weight_kg=0.5,
                effective_cost_krw=10_000,
                current_price_krw=30_000,
                recommended_bunjang_price_krw=25_000,
                recommended_band_price_krw=15_000,
                bunjang_eligible=True,
                bunjang_floor_krw=15_000,
                liquidity_score=5,
                ai_price_rationale="가격 근거",
                thumbnail_path="",
                cost_known=True,
            )
            view._render_row(row, candidate, policy=CashflowPolicy())  # noqa: SLF001
            assert view.table.item(row, 5).text() == label
    finally:
        view.close()
    _ = qapp


def test_sold_reconcile_table_stretches_last_section(
    qapp: QApplication, ledger_db: LedgerDatabase
) -> None:
    window = MissionControlWindow(ledger_db)
    try:
        header = window.inventory_matrix.sold_reconcile_table.horizontalHeader()
        assert header.stretchLastSection() is True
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


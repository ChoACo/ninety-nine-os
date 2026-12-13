"""Tests for PR-32.2: UX deduplication, sorting/pagination, studio handoff, and Band SKU link."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QPushButton

from nnos.bootstrap import build_runtime
from nnos.config.paths import StorageConfig
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.widgets.accordion_sidebar import AccordionNavGroup
from nnos.ledger.inventory_matrix_repo import (
    InventoryMatrixFilters,
    InventoryMatrixRepository,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    existing = QApplication.instance()
    if isinstance(existing, QApplication):
        return existing
    return QApplication(["test-pr-32-2"])


def test_migration_019_adds_band_market_posts_sku_id(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    try:
        with runtime.db.read_connection() as conn:
            cols = {
                str(row["name"])
                for row in conn.execute("PRAGMA table_info(band_market_posts);").fetchall()
            }
        assert "sku_id" in cols
    finally:
        runtime.shutdown(close_transports=False)


def test_inventory_matrix_active_only_excludes_sold(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    try:
        skus = SkuRepository(runtime.db)
        active = skus.create_sku(
            sku_code="ACT-1",
            content_uid="uid-act-1",
            title="활성 자켓",
            brand="NIKE",
            base_list_price_krw=35_000,
        )
        sold = skus.create_sku(
            sku_code="SLD-1",
            content_uid="uid-sld-1",
            title="판매완료 자켓",
            brand="ADIDAS",
            base_list_price_krw=28_000,
        )
        listings = ListingRepository(runtime.db)
        listings.create_listing(
            sku_id=active.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=35_000,
            listing_status=ListingStatus.ACTIVE,
            remote_listing_id="100001",
        )
        listings.create_listing(
            sku_id=sold.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=28_000,
            listing_status=ListingStatus.SOLD_HERE,
            remote_listing_id="100002",
        )
        with runtime.db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET state = ? WHERE sku_id = ?;",
                (SkuState.LISTED.value, active.sku_id),
            )
            conn.execute(
                (
                    "UPDATE skus SET state = ?, final_sold_price = ?, "
                    "sold_channel = ? WHERE sku_id = ?;"
                ),
                (SkuState.SOLD.value, 28_000, "bunjang", sold.sku_id),
            )

        repo = InventoryMatrixRepository(runtime.db)
        rows_active, total_active = repo.list_page(
            InventoryMatrixFilters(operating_status="ACTIVE_ONLY"), page=1, page_size=50
        )
        rows_all, total_all = repo.list_page(
            InventoryMatrixFilters(operating_status="ALL"), page=1, page_size=50
        )
        assert total_active == 1
        assert [r.sku_id for r in rows_active] == [active.sku_id]
        assert total_all == 2
        assert {r.sku_id for r in rows_all} == {active.sku_id, sold.sku_id}
    finally:
        runtime.shutdown(close_transports=False)


def test_accordion_starts_hidden_and_hides_on_collapse(qapp: QApplication) -> None:
    group = AccordionNavGroup("테스트", expandable=True)
    group.add_subcategory("하위 1", lambda: None)
    assert group.sub_container.isHidden()
    group.set_expanded(True, animate=False)
    assert not group.sub_container.isHidden()
    group.set_expanded(False, animate=False)
    assert group.sub_container.isHidden()
    assert group.sub_container.maximumHeight() == 0


def test_hud_deduplication_sorting_channel_dots_and_studio_handoff(
    qapp: QApplication, tmp_path: Path
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)
    window = MissionControlWindow(
        runtime.db, runtime=runtime, storage=storage, store_profile_id="ninety_nine"
    )
    try:
        # 1. Top CH bar has 2 active channels (bunjang + band), no deferred fruits dot
        assert len(window.health_signals) == 2

        # 2. 통합 관리 > 전체 재고 defaults to ACTIVE_ONLY and has no duplicated Bunjang buttons
        op_combo = window.inventory_matrix._filter_widgets["operating_status"]
        assert op_combo.currentData() == "ACTIVE_ONLY"
        all_tab = window.inventory_matrix.session_tabs.widget(0)
        all_tab_buttons = {b.text() for b in all_tab.findChildren(QPushButton)}
        assert "🔄 번개 리스트 동기화" not in all_tab_buttons
        assert "📤 선택 번개 수정 반영" not in all_tab_buttons
        assert "👁 선택 숨김" not in all_tab_buttons
        assert "💰 판매 확정" in all_tab_buttons

        # 3. 번장 상품 · 동기화 has pagination + no bottom duplicate sync button
        bj_tab_buttons = [
            b.text() for b in window.inventory_matrix.bunjang_session_tab.findChildren(QPushButton)
        ]
        assert "🔄 번개 리스트 동기화" not in bj_tab_buttons
        assert "⏮ 처음" in bj_tab_buttons
        assert "다음 ▶" in bj_tab_buttons

        # 4. 가격 · 노출 최적화 has no stale Band tab
        assert window.optimization.subtabs.count() == 1

        # 5. Reconcile / Band / Liquidation tables have sorting enabled and StretchLastSection
        assert window.inventory_matrix.sold_reconcile_table.isSortingEnabled()
        assert window.inventory_matrix.band_daily_table.isSortingEnabled()
        assert window.inventory_matrix.band_sold_table.isSortingEnabled()
        assert window.inventory_matrix.band_daily_table.horizontalHeader().stretchLastSection()
        assert window.inventory_matrix.band_sold_table.horizontalHeader().stretchLastSection()
        assert window.cashflow.table.isSortingEnabled()
        assert window.cashflow.band_table.isSortingEnabled()
        assert window.cashflow.band_table.horizontalHeader().stretchLastSection()

        # 6. Studio workspace hides empty reconcile_widget & has channel studio handoff + thumbnails
        assert not window.studio.reconcile_widget.isVisible()
        assert window.studio.open_bunjang_studio_button.text() == "⚡ 번장 작업실로"
        assert window.studio.open_band_studio_button.text() == "🟢 밴드 작업실로"
        assert hasattr(window.bunjang_studio, "preview_thumb_label")
        assert hasattr(window.band_studio, "preview_thumb_label")
    finally:
        window.close()
        runtime.shutdown(close_transports=False)

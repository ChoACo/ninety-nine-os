"""Tests for PR-32.5: Bunjang push buttons on unified inventory, standalone 1st-class Band ledger,
strict 1:1 cross-channel linker, and QTableWidget sorting-without-blank-cells fix."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QPushButton

from nnos.bootstrap import build_runtime
from nnos.config import StorageConfig
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.intelligence.channel_cross_linker import ChannelCrossLinker, score_band_to_sku
from nnos.ledger.band_learning_repo import BandLearningRepository, BandMarketPost
from nnos.ledger.band_ledger_repo import (
    BandLedgerPost,
    BandLedgerRepository,
    extract_band_pid,
)
from nnos.ledger.inventory_matrix_repo import (
    InventoryMatrixFilters,
    InventoryMatrixRepository,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_standalone_band_ledger_backfill_dedup_and_strict_1to1_crosslink(
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)

    sku_repo = SkuRepository(runtime.db)
    listing_repo = ListingRepository(runtime.db)
    learning_repo = BandLearningRepository(runtime.db)
    band_repo = BandLedgerRepository(runtime.db)

    # 1. Create two Daks 130 SKUs: one PANTS (must NOT match shirt!) and one SHIRT (must match!)
    sku_pants = sku_repo.create_sku(
        sku_code="5001",
        content_uid="uid-daks-pants",
        state=SkuState.LISTED,
        title="[당일발송] [130] 닥스 키즈 체크 팬츠 바지",
        brand="닥스",
        category="팬츠/바지",
        gender_target=GenderTarget.KIDS,
        size="130",
        base_list_price_krw=12_000,
    )
    listing_repo.create_listing(
        sku_id=sku_pants.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="5001",
        listed_price_krw=12_000,
        listing_status=ListingStatus.ACTIVE,
    )

    sku_shirt = sku_repo.create_sku(
        sku_code="5002",
        content_uid="uid-daks-shirt",
        state=SkuState.LISTED,
        title="[당일발송] [130] 닥스 아동 세일러 칼라 셔츠",
        brand="닥스",
        category="셔츠",
        gender_target=GenderTarget.KIDS,
        size="130",
        base_list_price_krw=15_000,
    )
    listing_repo.create_listing(
        sku_id=sku_shirt.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="5002",
        listed_price_krw=15_000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 2. Insert legacy band_market_posts (including duplicate URL with different post_uid!)
    now_iso = kst_now_iso()
    learning_repo.upsert_posts(
        [
            BandMarketPost(
                post_uid="dup-uid-1",
                post_url="https://www.band.us/band/72376285/post/88001",
                posted_at=now_iso,
                account_id="slot2",
                is_own_post=1,
                body_text="[130] 닥스 아동 세일러 칼라 셔츠\n상태 좋음",
                brand="닥스",
                size="130",
                list_price_krw=10_000,
                comment_count=2,
                comments_summary="@구매자 10",
            ),
            BandMarketPost(
                post_uid="dup-uid-2",
                post_url="https://www.band.us/band/72376285/post/88001#fragment",
                posted_at=now_iso,
                account_id="slot2",
                is_own_post=1,
                body_text="[130] 닥스 아동 세일러 칼라 셔츠",
                brand="닥스",
                size="130",
                list_price_krw=10_000,
                comment_count=0,
            ),
            BandMarketPost(
                post_uid="solo-uid-3",
                post_url="https://www.band.us/band/72376285/post/88002",
                posted_at=now_iso,
                account_id="default",
                is_own_post=1,
                body_text="[130] 닥스 아동 니트 가디건",
                brand="닥스",
                size="130",
                list_price_krw=9_000,
                comment_count=0,
            ),
        ]
    )

    # 3. Backfill standalone Band ledger -> deduplicated to 2 posts with clean band_pids
    backfilled = band_repo.backfill_from_band_market_posts(days=90)
    assert backfilled == 2

    # 4. Run strict 1:1 cross-linker
    result = ChannelCrossLinker(runtime.db).reconcile_band_to_skus(days=30)
    assert result["total_band_posts"] == 2
    assert result["linked_1to1"] == 1
    assert result["band_only"] == 1

    posts = {p.band_pid: p for p in band_repo.list_posts(days=30)}
    shirt_pid = extract_band_pid("https://www.band.us/band/72376285/post/88001")
    cardigan_pid = extract_band_pid("https://www.band.us/band/72376285/post/88002")

    # Shirt matched ONLY sku_shirt (NOT sku_pants!)
    assert posts[shirt_pid].linked_sku_id == sku_shirt.sku_id
    assert posts[shirt_pid].linked_bunjang_pid == "5002"
    # Cardigan has same brand+size (닥스 130) as sku_pants, but MUST NOT falsely match!
    assert posts[cardigan_pid].linked_sku_id == ""
    assert score_band_to_sku(posts[cardigan_pid], sku_pants) is None

    # 5. Unified inventory BAND filter picks up the 1:1 cross-linked SKU
    matrix_repo = InventoryMatrixRepository(runtime.db)
    band_rows, _ = matrix_repo.list_page(InventoryMatrixFilters(channel="BAND"))
    assert [r.sku_id for r in band_rows] == [sku_shirt.sku_id]
    assert band_rows[0].bunjang_linked is True
    assert band_rows[0].band_linked is True


def test_unified_push_buttons_and_band_table_zero_blank_cells_with_sorting(
    qapp: QApplication, tmp_path: Path
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "store")
    runtime = build_runtime(storage)

    band_repo = BandLedgerRepository(runtime.db)
    now_iso = kst_now_iso()
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_91001",
                post_uid="u-1",
                post_url="https://www.band.us/band/72376285/post/91001",
                account_id="slot2",
                title="[100] 닥스 스트라이프 셔츠 남성 여름",
                brand="닥스",
                category="셔츠",
                gender_target="MEN",
                size="100",
                list_price_krw=10_000,
                comment_count=3,
                winning_comment="@자몽 10",
                posted_at=now_iso,
            ),
            BandLedgerPost(
                band_pid="72376285_91002",
                post_uid="u-2",
                post_url="https://www.band.us/band/72376285/post/91002",
                account_id="default",
                title="[105] 코오롱스포츠 맨투맨",
                brand="코오롱스포츠",
                category="맨투맨/후드",
                gender_target="MEN",
                size="105",
                list_price_krw=12_000,
                comment_count=0,
                posted_at=now_iso,
            ),
        ]
    )

    window = MissionControlWindow(
        runtime.db, runtime=runtime, storage=storage, store_profile_id="ninety_nine"
    )
    try:
        # 1. 통합 관리 > 전체 재고 has 📤 선택 번개 수정 반영 + 숨김/해제
        all_tab = window.inventory_matrix.session_tabs.widget(0)
        all_buttons = {b.text() for b in all_tab.findChildren(QPushButton)}
        assert "📤 선택 번개 수정 반영" in all_buttons
        assert "👁 선택 숨김" in all_buttons
        assert "👁‍🗨 선택 숨김 해제" in all_buttons
        assert "🧹 메타 일괄 보정" in all_buttons
        assert "✨ 선택 AI 재분석" in all_buttons

        # 2. 네이버밴드 > 30일 게시·판매확정 renders 12 columns with ZERO blank cells
        window.inventory_matrix._refresh_band_sold_table()
        table = window.inventory_matrix.band_sold_table
        assert table.isSortingEnabled() is True
        assert table.columnCount() == 12
        assert table.rowCount() == 2
        for r in range(table.rowCount()):
            for c in range(1, table.columnCount()):
                item = table.item(r, c)
                assert item is not None, f"Blank item at row={r}, col={c}"
                assert item.text().strip() != "", f"Empty text at row={r}, col={c}"
        assert window.inventory_matrix.band_date_combo.minimumWidth() >= 165
        assert "1:1 교차검증" in window.inventory_matrix.band_crosslink_button.text()
    finally:
        window.close()

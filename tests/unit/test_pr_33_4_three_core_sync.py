"""End-to-end integration tests for PR-33.4 (3-Core Unified Sync & Same-Action Propagation)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.widgets.band_product_dialog import BandProductDialog
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_bidirectional_os_band_same_action_propagation_and_drift_resolution(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band = BandLedgerRepository(db)

    # Case A: OS SKU has empty brand / generic category, Band post has rich metadata
    sku_a = skus.create_sku(
        sku_code="SYNC-A",
        content_uid="uid-sync-a",
        title="[L] 스톤아일랜드 와펜 맨투맨",
        brand="",
        category="기타",
        size="Free",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=95_000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku_a.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="460000001",
        remote_url="https://m.bunjang.co.kr/products/460000001",
        listed_price_krw=95_000,
        listing_status=ListingStatus.ACTIVE,
    )
    band.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_9001",
                post_uid="own:7237_9001",
                post_url="https://band.us/band/7237/post/9001",
                account_id="default",
                title="[L] 스톤아일랜드 와펜 맨투맨",
                brand="스톤아일랜드",
                category="맨투맨",
                gender_target="MEN",
                size="L",
                list_price_krw=35_000,
                post_status="ACTIVE",
                posted_at=now_iso,
            )
        ]
    )
    band.upsert_cross_link(
        sku_id=sku_a.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_9001",
        remote_url="https://band.us/band/7237/post/9001",
        match_status="MANUAL",
        confidence=1.0,
    )

    # Case B: Band is SOLD while Bunjang is still ACTIVE (not hidden) -> drift detected!
    sku_b = skus.create_sku(
        sku_code="SYNC-B",
        content_uid="uid-sync-b",
        title="[M] 나이키 윈드러너 자켓",
        brand="나이키",
        category="자켓",
        size="M",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=32_000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku_b.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="460000002",
        remote_url="https://m.bunjang.co.kr/products/460000002",
        listed_price_krw=32_000,
        listing_status=ListingStatus.ACTIVE,
    )
    band.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_9002",
                post_uid="own:7237_9002",
                post_url="https://band.us/band/7237/post/9002",
                account_id="default",
                title="[M] 나이키 윈드러너 자켓",
                brand="",
                category="기타",
                size="M",
                list_price_krw=12_000,
                sold_price_krw=12_000,
                post_status="SOLD",
                posted_at=now_iso,
            )
        ]
    )
    band.upsert_cross_link(
        sku_id=sku_b.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_9002",
        remote_url="https://band.us/band/7237/post/9002",
        match_status="CONFIRMED",
        confidence=1.0,
    )

    orch = CoreSyncOrchestrator(db)
    before = orch.compute_three_core_consistency(days=30)
    assert before.drift_band_sold_bunjang_active == 1
    assert before.drift_metadata_mismatch == 1

    # Run one-click 3-core reconcile
    result = orch.run_three_core_reconcile(days=30)
    assert result["band_to_os_synced"] == 1
    assert result["os_to_band_synced"] >= 1

    # Verify Case A: Band -> OS enriched blank brand/category/size/gender & flagged Bunjang dirty
    sku_a_after = skus.get_sku(sku_a.sku_id)
    assert sku_a_after is not None
    assert sku_a_after.brand == "스톤아일랜드"
    assert sku_a_after.category == "맨투맨"
    assert sku_a_after.size == "L"
    assert sku_a_after.gender_target == GenderTarget.MEN
    assert sku_a_after.attributes.get("bunjang_sync_dirty") is True

    # Verify Case B: OS -> Band synced brand/category to Band ledger post
    post_b_after = band.get_post("7237_9002")
    assert post_b_after is not None
    assert post_b_after.brand == "나이키"
    assert post_b_after.category == "자켓"

    # Metadata drift is now 0
    assert result["consistency"]["drift_metadata_mismatch"] == 0
    db.close()


def test_three_core_ui_sync_button_and_band_dialog_propagation(
    qapp: QApplication, tmp_path: Path
) -> None:
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    skus = SkuRepository(db)
    band = BandLedgerRepository(db)
    sku = skus.create_sku(
        sku_code="UI-SYNC-1",
        content_uid="uid-ui-sync-1",
        title="[XL] 폴로 니트",
        brand="",
        category="기타",
        size="Free",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=42_000,
        state=SkuState.LISTED,
    )
    band.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_9010",
                post_uid="own:7237_9010",
                post_url="https://band.us/band/7237/post/9010",
                account_id="default",
                title="[XL] 폴로 니트",
                brand="폴로랄프로렌",
                category="니트/스웨터",
                gender_target="MEN",
                size="XL",
                list_price_krw=15_000,
                post_status="ACTIVE",
                posted_at=now_iso,
            )
        ]
    )
    band.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_9010",
        remote_url="https://band.us/band/7237/post/9010",
        match_status="MANUAL",
        confidence=1.0,
    )

    # Saving BandProductDialog propagates metadata back to linked OS SKU
    dlg = BandProductDialog(db, "7237_9010")
    dlg._save_metadata()
    assert "자동 보강" in dlg.feedback_label.text()
    dlg.close()

    enriched = skus.get_sku(sku.sku_id)
    assert enriched is not None
    assert enriched.brand == "폴로랄프로렌"
    assert enriched.category == "니트/스웨터"

    # InventoryMatrixView has one-click 3-core sync button and executes cleanly
    view = InventoryMatrixView(db)
    assert hasattr(view, "three_core_sync_button")
    res = view._run_three_core_reconcile()
    assert res["consistency"]["drift_metadata_mismatch"] == 0
    view.close()
    db.close()


def test_pr_33_5_season_and_tier_propagation_no_crash_and_ui_error_guard(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression test for PR-33.5: SKUs with garment_season/market_tier must sync cleanly."""
    assert qapp is not None
    db = LedgerDatabase(tmp_path / "ledger_33_5.sqlite3")
    db.migrate()
    now_iso = kst_now_iso()

    skus = SkuRepository(db)
    band = BandLedgerRepository(db)
    sku = skus.create_sku(
        sku_code="SEASON-TIER-1",
        content_uid="uid-season-tier-1",
        title="[XL] 스톤아일랜드 패딩 점퍼",
        brand="스톤아일랜드",
        category="패딩",
        size="XL",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=315_000,
        state=SkuState.LISTED,
        attributes={
            "garment_season": "WINTER",
            "market_tier": "HIGH_END",
        },
    )
    band.upsert_posts(
        [
            BandLedgerPost(
                band_pid="7237_9901",
                post_uid="own:7237_9901",
                post_url="https://band.us/band/7237/post/9901",
                account_id="default",
                title="[XL] 스톤아일랜드 패딩 점퍼",
                brand="",
                category="기타",
                gender_target="UNISEX",
                size="Free",
                garment_season="SPRING_FALL",
                market_tier="MAINSTREAM",
                list_price_krw=90_000,
                post_status="ACTIVE",
                posted_at=now_iso,
            )
        ]
    )
    band.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND.value,
        remote_pid="7237_9901",
        remote_url="https://band.us/band/7237/post/9901",
        match_status="MANUAL",
        confidence=1.0,
    )

    orch = CoreSyncOrchestrator(db)
    result = orch.run_three_core_reconcile(days=30)
    assert result["sync_errors"] == 0
    assert result["os_to_band_synced"] == 1

    post_after = band.get_post("7237_9901")
    assert post_after is not None
    assert post_after.brand == "스톤아일랜드"
    assert post_after.category == "패딩"
    assert post_after.size == "XL"
    assert post_after.gender_target == "MEN"
    assert post_after.garment_season == "WINTER"
    assert post_after.market_tier == "HIGH_END"

    # UI slot must gracefully catch unexpected exceptions instead of aborting Qt
    view = InventoryMatrixView(db)
    for _ in range(50):
        qapp.processEvents()
        if view._task is None:
            break
    captured_status: list[str] = []
    view.status_message.connect(captured_status.append)

    def _boom(self: CoreSyncOrchestrator, *, days: int = 30) -> dict[str, object]:
        raise RuntimeError("simulated DB failure")

    monkeypatch.setattr(CoreSyncOrchestrator, "run_three_core_reconcile", _boom)
    err_res = view._run_three_core_reconcile()
    assert "error" in err_res
    assert err_res["sync_errors"] == 1
    assert any("simulated DB failure" in msg for msg in captured_status)
    assert view.three_core_sync_button.isEnabled()
    view.close()
    db.close()

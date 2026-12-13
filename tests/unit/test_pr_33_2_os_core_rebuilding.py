"""Comprehensive tests for PR-33.2 (Track 2: OS Core Precision Rebuilding)."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import GenderTarget, SkuState
from nnos.domain.inventory_auditor import AuditSkuInput, audit_inventory_skus
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.views.settings_view import SettingsView
from nnos.hud.widgets.inventory_audit_dialog import InventoryAuditDialog
from nnos.ledger.band_ledger_repo import BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.inventory_audit_service import (
    apply_suggested_audit_prices,
    audit_active_inventory,
    collect_suggested_price_map,
)
from nnos.services.sales_service import SalesServiceMixin


@pytest.fixture(scope="module")
def qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_inventory_auditor_detects_all_price_meta_and_damine_anomalies() -> None:
    items = (
        # Healthy item
        AuditSkuInput(
            sku_id="ok-1",
            sku_code="OK01",
            title="[L] 나이키 윈드러너 자켓",
            brand="나이키",
            category="자켓",
            size="L",
            gender_target="MEN",
            base_list_price_krw=32_000,
            market_tier="MAINSTREAM",
            ai_recommended_price_krw=30_000,
            media_count=4,
        ),
        # Fire-sale suspect (HIGH_END priced at 10,000 KRW vs AI 85,000 KRW)
        AuditSkuInput(
            sku_id="low-1",
            sku_code="LOW01",
            title="[XL] 스톤아일랜드 와펜 맨투맨",
            brand="스톤아일랜드",
            category="맨투맨",
            size="XL",
            gender_target="MEN",
            base_list_price_krw=10_000,
            market_tier="HIGH_END",
            ai_recommended_price_krw=85_000,
            media_count=3,
        ),
        # Overpriced drift + placeholder title + missing media + Damine brand leak
        AuditSkuInput(
            sku_id="bad-1",
            sku_code="BAD01",
            title="[당일발송] 상의",
            brand="",
            category="기타",
            size="",
            gender_target="MEN",
            base_list_price_krw=60_000,
            description="[ NINETY-NINE VINTAGE ] 나인티나인 안내문",
            market_tier="MAINSTREAM",
            ai_recommended_price_krw=20_000,
            media_count=0,
        ),
        # Non-100 step price
        AuditSkuInput(
            sku_id="step-1",
            sku_code="STEP01",
            title="[M] 아디다스 트랙팬츠",
            brand="아디다스",
            category="팬츠/바지",
            size="M",
            gender_target="MEN",
            base_list_price_krw=15_050,
            market_tier="MAINSTREAM",
            media_count=2,
        ),
    )

    report = audit_inventory_skus(items, store_profile_id="damine")
    assert report.total_scanned == 4
    assert report.healthy_count == 1
    assert report.flagged_sku_count == 3
    cats = report.counts_by_category
    assert cats["PRICE_FIRE_SALE_SUSPECT"] == 1
    assert cats["PRICE_OVERPRICED_DRIFT"] == 1
    assert cats["PRICE_INVALID"] == 1
    assert cats["METADATA_ANOMALY"] == 1
    assert cats["STORE_BRAND_LEAK"] == 1
    assert cats["MEDIA_MISSING"] == 1

    suggested = collect_suggested_price_map(report, ["low-1", "bad-1", "step-1"])
    assert suggested["low-1"] == 85_000
    assert suggested["bad-1"] == 20_000
    assert suggested["step-1"] == 15_100


def test_audit_service_applies_suggested_prices_safely_with_backup(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_code="AU01",
        content_uid="uid-au-01",
        title="[L] 몽클레르 다운 패딩",
        brand="몽클레르",
        category="패딩",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=10_000,
        state=SkuState.LISTED,
        attributes={
            "market_tier": "HIGH_END",
            "ai_recommended_price_krw": 180_000,
        },
    )

    report = audit_active_inventory(db)
    assert report.flagged_sku_count == 1
    price_map = collect_suggested_price_map(report, [sku.sku_id])
    assert price_map == {sku.sku_id: 180_000}

    applied = apply_suggested_audit_prices(db, price_map, mark_bunjang_dirty=True)
    assert applied == {"updated": 1, "skipped": 0}

    updated_sku = skus.get_sku(sku.sku_id)
    assert updated_sku is not None
    assert updated_sku.base_list_price_krw == 180_000
    assert updated_sku.attributes["audit_previous_price_krw"] == 10_000
    assert updated_sku.attributes["bunjang_sync_dirty"] is True


def test_db_health_indexes_fk_safe_delete_and_wal_pre_reset_backup(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger" / "nnos.sqlite3")
    db.migrate()

    # Verify migration 021 indexes exist
    with db.read_connection() as conn:
        indexes = {
            str(r["name"])
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index';"
            ).fetchall()
        }
    assert "idx_skus_state_sold_at" in indexes
    assert "idx_skus_state_price" in indexes
    assert "idx_channel_listings_sku_channel_status" in indexes
    assert "idx_sale_outcomes_sold_at" in indexes

    # Create SKU linked to cross_channel_links and sale_outcomes
    skus = SkuRepository(db)
    band_repo = BandLedgerRepository(db)
    outcomes = SaleOutcomeRepository(db)
    now_iso = kst_now_iso()

    sku_purge = skus.create_sku(
        sku_code="FK01",
        content_uid="uid-fk-01",
        title="[M] 폴로 셔츠",
        brand="폴로",
        category="셔츠",
        size="M",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=25_000,
        state=SkuState.ANALYZED,
    )
    band_repo.upsert_cross_link(
        sku_id=sku_purge.sku_id,
        channel_code="BAND",
        remote_pid="7237_1001",
        remote_url="https://band.us/band/7237/post/1001",
        match_status="MANUAL",
        confidence=1.0,
    )
    outcomes.upsert_sale_outcome(
        sku_id=sku_purge.sku_id,
        channel_code="BUNJANG",
        initial_list_price_krw=25_000,
        final_sold_price_krw=22_000,
        sold_at=now_iso,
        source="MANUAL_CONFIRM",
    )

    # 1. purge_unlisted_sku must NOT crash with FOREIGN KEY constraint failed
    assert skus.purge_unlisted_sku(sku_purge.sku_id) is True

    # 2. reset_inventory_ledger must clean cross_channel_links & create WAL-safe backup
    sku_reset = skus.create_sku(
        sku_code="FK02",
        content_uid="uid-fk-02",
        title="[L] 나이키 후드",
        brand="나이키",
        category="후드",
        size="L",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=28_000,
        state=SkuState.LISTED,
    )
    band_repo.upsert_cross_link(
        sku_id=sku_reset.sku_id,
        channel_code="BAND",
        remote_pid="7237_1002",
        remote_url="https://band.us/band/7237/post/1002",
        match_status="AUTO_HIGH",
        confidence=0.95,
    )

    class _HarnessSales(SalesServiceMixin):
        def __init__(self, database: LedgerDatabase) -> None:
            self.db = database

        def _managed_media_roots(self) -> tuple[Path, ...]:
            return ()

    counts = _HarnessSales(db).reset_inventory_ledger()
    assert counts["skus"] == 1
    assert counts["cross_channel_links"] == 1
    backups = list((tmp_path / "ledger").glob("nnos.pre_reset_*.sqlite3"))
    assert len(backups) == 1

    # 3. diagnose_health must report healthy=True and 0 FK violations
    health = db.diagnose_health()
    assert health["healthy"] is True
    assert health["quick_check_ok"] is True
    assert health["foreign_key_violations"] == 0
    assert health["journal_mode"] == "wal"
    db.close()


def test_audit_dialog_inventory_button_and_settings_db_health_ui(
    qapp: QApplication, tmp_path: Path
) -> None:
    assert qapp is not None
    storage = StorageConfig.load(app_root=tmp_path / "app")
    storage.ensure_directories()
    db = LedgerDatabase(storage.ledger_db_path)
    db.migrate()
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_code="UI01",
        content_uid="uid-ui-01",
        title="[당일발송] 상의",
        brand="",
        category="기타",
        size="",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=10_000,
        state=SkuState.LISTED,
        attributes={
            "market_tier": "HIGH_END",
            "ai_recommended_price_krw": 70_000,
        },
    )

    # InventoryMatrixView has audit button
    inv_view = InventoryMatrixView(db)
    assert hasattr(inv_view, "audit_inventory_button")
    assert "전체 가격" in inv_view.audit_inventory_button.text()
    inv_view.close()

    # InventoryAuditDialog lists findings and supports checking SKUs
    dialog = InventoryAuditDialog(db, store_profile_id="ninety_nine")
    assert dialog.report is not None
    assert dialog.report.flagged_sku_count == 1
    assert dialog.table.rowCount() >= 2
    item = dialog.table.item(0, 0)
    assert item is not None
    item.setCheckState(Qt.CheckState.Checked)
    assert dialog.checked_sku_ids() == [sku.sku_id]
    dialog.close()

    # SettingsView DB health diagnostic button works cleanly
    secure_store = SecureStore(storage.app_root / "security" / "secrets.json")
    settings = SettingsView(storage, secure_store, defer_login_status=True)
    report = settings._run_db_health_check()
    assert report["healthy"] is True
    assert "✅ 정상" in settings.db_health_status_label.text()
    settings.close()
    db.close()

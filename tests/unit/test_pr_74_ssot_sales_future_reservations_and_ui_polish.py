"""PR-74 tests: Future-only Band reservations, SSOT 30d sales, newest-first sort & UI polish."""

from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    SkuState,
)
from nnos.hud.viewmodels.dashboard_telemetry import read_platform_status_snapshots
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr74.sqlite3")
    db.migrate()
    return db


def test_expired_band_reserved_listings_are_excluded_and_purged(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    rot_repo = BandRotationRepository(db)
    now = datetime(2026, 12, 14, 23, 50, tzinfo=KST)

    # 1) Past scheduled_for_kst -> NOT a live reservation!
    sku_past = sku_repo.create_sku(
        sku_code="SKU-PAST",
        content_uid="uid-past",
        title="과거 예약 상품",
        base_list_price_krw=10_000,
    )
    listing_repo.create_listing(
        sku_id=sku_past.sku_id,
        channel_code=ChannelCode.BAND,
        remote_listing_id="bd-past-1",
        listed_price_krw=10_000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={"scheduled_for_kst": "2026-12-13T10:00:00+09:00"},
    )
    rot_repo.create_rotation(
        sku_id=sku_past.sku_id,
        rotation_status=BandRotationStatus.SCHEDULED,
    )

    # 2) Future scheduled_for_kst -> real live reservation!
    sku_future = sku_repo.create_sku(
        sku_code="SKU-FUTURE",
        content_uid="uid-future",
        title="내일 예약 상품",
        base_list_price_krw=12_000,
    )
    listing_repo.create_listing(
        sku_id=sku_future.sku_id,
        channel_code=ChannelCode.BAND,
        remote_listing_id="",
        listed_price_krw=12_000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={"scheduled_for_kst": "2026-12-15T10:00:00+09:00"},
    )
    rot_repo.create_rotation(
        sku_id=sku_future.sku_id,
        rotation_status=BandRotationStatus.SCHEDULED,
    )

    with db.read_connection() as conn:
        _, bd = read_platform_status_snapshots(conn, now)
    assert bd.hidden_or_reserved_count == 1

    purged = rot_repo.purge_stale_scheduled_rotations(now_kst=now)
    assert purged == 1
    assert len(rot_repo.list_scheduled_rotations()) == 1


def test_bunjang_hub_and_dashboard_share_exact_30d_sales_ssot(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    now = datetime.now(KST)
    today_iso = now.date().isoformat()

    sku = sku_repo.create_sku(
        sku_code="SKU-BJ-SSOT",
        content_uid="uid-bj-ssot",
        title="나이키 점퍼",
        base_list_price_krw=40_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=40_000,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code, initial_list_price_krw,
                final_sold_price_krw, sold_at, source
            ) VALUES (?, ?, 'BUNJANG', 40000, 40000, ?, 'BUNJANG_SYNC');
            """,
            ("o1", sku.sku_id, f"{today_iso}T10:00:00+09:00"),
        )
        conn.execute(
            """
            INSERT INTO historical_sale_records (
                record_id, external_order_id, channel_code, raw_title,
                sold_price_krw, sold_at, sold_month, imported_at
            ) VALUES ('h1', 'ext-1', 'BUNJANG', '과거 주문', 55000, ?, ?, ?);
            """,
            (f"{today_iso}T09:00:00+09:00", now.month, f"{today_iso}T09:00:00+09:00"),
        )

    hub = InventoryMatrixRepository(db).summarize_bunjang_hub()
    with db.read_connection() as conn:
        bj, _ = read_platform_status_snapshots(conn, now)

    assert hub["sold_30d"] == bj.sold_30d_count == 2
    assert hub["sold_30d_revenue_krw"] == bj.sold_30d_revenue_krw == 95_000


def test_pr74_ui_polish_and_newest_first_sort_ast() -> None:
    dv = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(encoding="utf-8")
    sv = (REPO_ROOT / "src/nnos/hud/views/settings_view.py").read_text(encoding="utf-8")
    imv = (REPO_ROOT / "src/nnos/hud/views/inventory_matrix_view.py").read_text(encoding="utf-8")
    bt = (REPO_ROOT / "src/nnos/hud/views/inventory_matrix_band_tab.py").read_text(encoding="utf-8")
    cf = (REPO_ROOT / "src/nnos/hud/views/cashflow_liquidation_view.py").read_text(encoding="utf-8")

    for src in (dv, sv, imv, bt, cf):
        ast.parse(src)

    # Dashboard v3: combined 30d revenue + visible running gauge text + no duplicate inventory card
    assert ("이번 달 통합 실매출" in dv or "최근 30일 통합 실매출" in dv)
    assert (
        "combined_month_rev = bj.sold_30d_revenue_krw + bd.sold_30d_revenue_krw" in dv
        or "combined_30d_rev = bj.sold_30d_revenue_krw + bd.sold_30d_revenue_krw" in dv
    )
    assert 'self.autonomous_progress_bar.setFormat(f"⚡ 실행 중 · {active_label} (%p%)")' in dv

    # Settings: auto-refresh Chrome login statuses on showEvent
    assert "def showEvent(self, event: object) -> None:" in sv
    assert "self.apply_login_statuses(self.collect_login_statuses())" in sv

    # Bunjang hub: legacy manual buttons hidden, autonomous notice shown
    assert "self.bunjang_hub_sync_button.setVisible(False)" in imv
    assert "self.bunjang_hub_import_sold_button.setVisible(False)" in imv
    assert "self.bunjang_hub_push_dirty_button.setVisible(False)" in imv

    # Band 30d tab: newest-first descending sort & manual sync button hidden
    assert "reverse=True," in bt
    assert "self.band_scan_button.setVisible(False)" in bt

    # Cashflow & Band rotation: retired tags/refresh hidden & internal SKU UUID column hidden
    assert "self.same_day_tag.setVisible(False)" in cf
    assert "self.bundle_notice.setVisible(False)" in cf
    assert "self.refresh_button.setVisible(False)" in cf
    assert "self.band_refresh_button.setVisible(False)" in cf
    assert "self.table.setColumnHidden(_COL_SKU, True)" in cf
    assert "self.band_table.setColumnHidden(1, True)" in cf

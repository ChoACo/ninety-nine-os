"""PR-43 tests: Dashboard KPI accuracy, Band sold -> OS SOLD channeling,
3-day Bunjang grace cleanup, and Band-native inventory panel."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.domain.entities import kst_now
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    SkuState,
)
from nnos.hud.viewmodels.mission_control_vm import MissionControlViewModel
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.bunjang_service import BunjangServiceMixin
from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "nnos_pr43.sqlite3")
    db.migrate()
    return db


def test_dashboard_kpi_excludes_sold_and_unlisted_drafts(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    # 1) Active visible Bunjang SKU: 20,000 KRW
    sku_visible = skus.create_sku(
        sku_code="SKU-VIS-1",
        content_uid="uid-vis-1",
        title="나이키 후드티",
        brand="나이키",
        base_list_price_krw=20000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku_visible.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448600001",
        listed_price_krw=20000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 2) Active hidden Bunjang SKU: 15,000 KRW
    sku_hidden = skus.create_sku(
        sku_code="SKU-HID-1",
        content_uid="uid-hid-1",
        title="아디다스 트랙팬츠",
        brand="아디다스",
        base_list_price_krw=15000,
        state=SkuState.LISTED,
        attributes={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=sku_hidden.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448600002",
        listed_price_krw=15000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 3) SOLD SKU with hidden Bunjang listing (must NOT inflate 운영 count or active value)
    sku_sold = skus.create_sku(
        sku_code="SKU-SOLD-1",
        content_uid="uid-sold-1",
        title="코닥 벨트 팬츠",
        brand="코닥",
        base_list_price_krw=13000,
        state=SkuState.SOLD,
        final_sold_price=5000,
        sold_channel=ChannelCode.BAND,
        attributes={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=sku_sold.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448622697",
        listed_price_krw=13000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 4) Unlisted studio draft: 50,000 KRW (must NOT inflate active platform inventory value)
    skus.create_sku(
        sku_code="SKU-DRAFT-1",
        content_uid="uid-draft-1",
        title="스튜디오 미등록 초안",
        brand="폴로",
        base_list_price_krw=50000,
        state=SkuState.ANALYZED,
    )

    vm = MissionControlViewModel(db)
    snap = vm.read_snapshot()
    assert snap.business.platform_count == 2  # visible (1) + hidden (1), excluding SOLD
    assert snap.business.visible_count == 1
    assert snap.business.hidden_count == 1
    assert snap.business.unlisted_count == 1
    assert snap.business.inventory_value_krw == 35000  # 20,000 + 15,000 only


def test_band_sold_propagates_to_os_sold_and_3day_grace_schedule(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band_repo = BandLedgerRepository(db)

    sku = skus.create_sku(
        sku_code="SKU-KODAK-1",
        content_uid="uid-kodak-1",
        title="[XL(95)] Kodak 코닥 XL(95) 면 혼방 벨트 팬츠 바지",
        brand="코닥",
        base_list_price_krw=13000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448622697",
        listed_price_krw=13000,
        listing_status=ListingStatus.ACTIVE,
    )

    sold_date = (kst_now() - timedelta(days=2)).isoformat(timespec="seconds")
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_104551",
                post_uid="post-104551",
                post_url="https://band.us/band/72376285/post/104551",
                account_id="slot2",
                title="[XL(95)] Kodak 코닥 XL(95) 면 혼방 벨트 팬츠 바지",
                brand="코닥",
                size="XL",
                list_price_krw=5000,
                sold_price_krw=5000,
                post_status="SOLD",
                buyer_name="송창용",
                posted_at=sold_date,
            )
        ]
    )
    band_repo.set_manual_cross_link("72376285_104551", sku.sku_id)

    orch = CoreSyncOrchestrator(db)
    result = orch.run_three_core_reconcile(days=30)
    assert result["band_sold_synced_to_os"] == 1

    refreshed = skus.get_sku(sku.sku_id)
    assert refreshed is not None
    assert refreshed.state == SkuState.SOLD
    assert refreshed.sold_channel == ChannelCode.BAND
    assert refreshed.attributes.get("band_sold_at")
    assert refreshed.attributes.get("bunjang_delete_eligible_at")


class _FakeBunjangAdapter(BunjangAdapter):
    def __init__(self) -> None:
        self.deleted_pids: list[str] = []

    def delete_listings_remote_batch(self, listings):  # type: ignore[override]
        out = {}
        for listing in listings:
            self.deleted_pids.append(str(listing.remote_listing_id))
            out[listing.listing_id] = SimpleNamespace(
                succeeded=True, verified=True, error=""
            )
        return out


class _DummyBunjangService(BunjangServiceMixin):
    def __init__(self, db: LedgerDatabase, adapter: _FakeBunjangAdapter) -> None:
        self.db = db
        self.channel_registry = SimpleNamespace(find=lambda _ch, _acc: adapter)


def test_3day_grace_cleanup_keeps_recent_and_deletes_expired_bunjang_listings(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    now = kst_now()

    # Recent Band sale (1 day ago -> still inside 3-day grace period)
    sku_recent = skus.create_sku(
        sku_code="SKU-RECENT",
        content_uid="uid-recent",
        title="1일 전 밴드 판매 상품",
        brand="빈폴",
        base_list_price_krw=10000,
        state=SkuState.SOLD,
        final_sold_price=5000,
        sold_channel=ChannelCode.BAND,
        attributes={
            "sold_channel": "BAND",
            "band_sold_at": (now - timedelta(days=1)).isoformat(timespec="seconds"),
            "bunjang_delete_eligible_at": (now + timedelta(days=2)).isoformat(
                timespec="seconds"
            ),
        },
    )
    listing_recent = listings.create_listing(
        sku_id=sku_recent.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448600111",
        listed_price_krw=10000,
        listing_status=ListingStatus.ACTIVE,
    )

    # Expired Band sale (4 days ago -> past 3-day grace period, eligible for Bunjang delete)
    sku_expired = skus.create_sku(
        sku_code="SKU-EXPIRED",
        content_uid="uid-expired",
        title="4일 전 밴드 판매 상품",
        brand="코닥",
        base_list_price_krw=13000,
        state=SkuState.SOLD,
        final_sold_price=5000,
        sold_channel=ChannelCode.BAND,
        attributes={
            "sold_channel": "BAND",
            "band_sold_at": (now - timedelta(days=4)).isoformat(timespec="seconds"),
            "bunjang_delete_eligible_at": (now - timedelta(days=1)).isoformat(
                timespec="seconds"
            ),
        },
    )
    listing_expired = listings.create_listing(
        sku_id=sku_expired.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448600222",
        listed_price_krw=13000,
        listing_status=ListingStatus.ACTIVE,
    )

    adapter = _FakeBunjangAdapter()
    service = _DummyBunjangService(db, adapter)

    preview = service.list_band_sold_bunjang_cleanup_targets(grace_days=3)
    assert sum(1 for item in preview if item["eligible"]) == 1
    assert sum(1 for item in preview if not item["eligible"]) == 1

    outcome = service.cleanup_band_sold_bunjang_after_grace(grace_days=3)
    assert outcome["deleted_count"] == 1
    assert outcome["waiting_grace_count"] == 1
    assert outcome["failed_count"] == 0
    assert adapter.deleted_pids == ["448600222"]

    # Expired listing is now DELISTED, while OS SKU stays SOLD
    refreshed_expired_listing = listings.get_listing(listing_expired.listing_id)
    assert refreshed_expired_listing is not None
    assert refreshed_expired_listing.listing_status == ListingStatus.DELISTED
    refreshed_expired_sku = skus.get_sku(sku_expired.sku_id)
    assert refreshed_expired_sku is not None
    assert refreshed_expired_sku.state == SkuState.SOLD
    assert refreshed_expired_sku.attributes.get("bunjang_deleted_after_3d") is True

    # Recent listing remains HIDDEN inside the 3-day grace window
    refreshed_recent_listing = listings.get_listing(listing_recent.listing_id)
    assert refreshed_recent_listing is not None
    assert refreshed_recent_listing.listing_status == ListingStatus.ACTIVE


def test_inventory_matrix_band_chip_switches_to_band_native_panel(
    tmp_path: Path, qt_app: QApplication
) -> None:
    del qt_app
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band_repo = BandLedgerRepository(db)
    rot_repo = BandRotationRepository(db)
    now = kst_now()

    # 1) Reserved Band item (예약)
    sku_res = skus.create_sku(
        sku_code="SKU-RES-1",
        content_uid="uid-res-1",
        title="밴드 예약 대기 폴로 셔츠",
        brand="폴로",
        size="L",
        base_list_price_krw=18000,
        state=SkuState.LISTED,
    )
    rot_repo.create_rotation(
        sku_res.sku_id,
        rotation_status=BandRotationStatus.SCHEDULED,
        next_account_slot="default",
    )

    # 2) Registered Band post (등록)
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_200001",
                post_uid="post-200001",
                post_url="https://band.us/band/72376285/post/200001",
                account_id="default",
                title="밴드 등록 중 자켓",
                brand="노스페이스",
                size="XL",
                list_price_krw=12000,
                post_status="ACTIVE",
                posted_at=now.isoformat(timespec="seconds"),
            )
        ]
    )

    # 3) Sold Band post past 3-day grace linked to Bunjang (판매 + 3일 경과 정리 대상)
    sku_sold = skus.create_sku(
        sku_code="SKU-BSOLD-1",
        content_uid="uid-bsold-1",
        title="밴드 4일 전 판매완료 코닥 팬츠",
        brand="코닥",
        size="XL",
        base_list_price_krw=13000,
        state=SkuState.SOLD,
        final_sold_price=5000,
        sold_channel=ChannelCode.BAND,
        attributes={
            "sold_channel": "BAND",
            "band_sold_at": (now - timedelta(days=4)).isoformat(timespec="seconds"),
            "bunjang_delete_eligible_at": (now - timedelta(days=1)).isoformat(
                timespec="seconds"
            ),
        },
    )
    listings.create_listing(
        sku_id=sku_sold.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="448699999",
        listed_price_krw=13000,
        listing_status=ListingStatus.ACTIVE,
    )
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_200002",
                post_uid="post-200002",
                post_url="https://band.us/band/72376285/post/200002",
                account_id="slot2",
                title="밴드 4일 전 판매완료 코닥 팬츠",
                brand="코닥",
                size="XL",
                list_price_krw=5000,
                sold_price_krw=5000,
                post_status="SOLD",
                buyer_name="송창용",
                posted_at=(now - timedelta(days=4)).isoformat(timespec="seconds"),
            )
        ]
    )
    band_repo.set_manual_cross_link("72376285_200002", sku_sold.sku_id)

    view = InventoryMatrixView(db, defer_initial_load=True)
    view.set_channel_filter("BAND")

    # Stacked widget switched to Band-native panel, Bunjang status filter hidden
    assert view._inventory_stack.currentWidget() is view.band_native_panel
    assert view._filter_widgets["operating_status"].isHidden()
    assert view.band_native_panel.table.rowCount() == 3
    assert "(1건)" in view.band_native_panel.cleanup_3d_button.text()

    # Filter by each of Band's 3 native states: 예약 / 등록 / 판매
    view.band_native_panel.set_status_filter("RESERVED")
    assert view.band_native_panel.table.rowCount() == 1
    view.band_native_panel.set_status_filter("REGISTERED")
    assert view.band_native_panel.table.rowCount() == 1
    view.band_native_panel.set_status_filter("SOLD")
    assert view.band_native_panel.table.rowCount() == 1

    # Switch back to ALL -> restores unified table and Bunjang status filter
    view.set_channel_filter("ALL")
    assert view._inventory_stack.currentWidget() is view._unified_inventory_page
    assert not view._filter_widgets["operating_status"].isHidden()
    view.prepare_shutdown()
    view.close()

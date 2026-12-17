"""Phase 1 Ledger Write & Read SSOT integration tests."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang.common import BunjangCommonMixin
from nnos.services.bunjang.sync_mixin import BunjangSyncMixin
from nnos.transports.chrome_guard import block_heavy_resources, unblock_heavy_resources


class _StubBunjangAdapter(BunjangAdapter):
    def __init__(self, listings_payload: list[dict[str, object]]) -> None:
        self._payload = listings_payload

    @property
    def account_id(self) -> str:
        return "default"

    def sync_proshop_listings(self) -> dict[str, object]:
        return {
            "scanned_pages": 1,
            "scanned_rows": len(self._payload),
            "listings": self._payload,
        }

    def fetch_recent_sold_pids(self, *, days: int = 7) -> set[str]:
        return set()


class _StubRegistry:
    def __init__(self, adapter: BunjangAdapter) -> None:
        self._adapter = adapter

    def list_by_channel(self, channel: ChannelCode):
        if channel == ChannelCode.BUNJANG:
            return [self._adapter]
        return []


class _StubRuntime(BunjangSyncMixin, BunjangCommonMixin):
    def __init__(self, db: LedgerDatabase, adapter: BunjangAdapter, tmp_dir: Path) -> None:
        self.db = db
        self.unit_of_work = LedgerUnitOfWork(db)
        self.channel_registry = _StubRegistry(adapter)
        self.storage = type("Storage", (), {"media_vault_dir": tmp_dir / "vault"})()

    def _mark_bunjang_session_verified(self) -> None:
        pass


def test_analyzed_bunjang_draft_updates_in_place_and_ssot_matches_all_tabs(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "phase1_ssot.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    # 1. ANALYZED + bunjang/DRAFT (exposed on Bunjang)
    sku_vis = skus.create_sku(
        sku_id="sku-an-vis",
        content_uid="cnt-an-vis",
        sku_code="NN-B0BB026E61FA63F7",
        title="[85] 미샤 라운드넥 니트 스웨터",
        brand="MICHAA",
        category="KNIT",
        size="85",
        base_list_price_krw=42000,
        state=SkuState.ANALYZED,
    )
    draft_vis = listings.create_listing(
        sku_id=sku_vis.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=None,
        listed_price_krw=42000,
        listing_status=ListingStatus.DRAFT,
    )

    # 2. ANALYZED + bunjang/DRAFT + band/ACTIVE (hidden on Bunjang)
    sku_hid = skus.create_sku(
        sku_id="sku-an-hid",
        content_uid="cnt-an-hid",
        sku_code="NN-AB272D30C92C72F4",
        title="[M] COS 스트라이프 반팔 티셔츠 상의",
        brand="COS",
        category="TOP",
        size="M",
        base_list_price_krw=13000,
        state=SkuState.ANALYZED,
    )
    draft_hid = listings.create_listing(
        sku_id=sku_hid.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="",
        listed_price_krw=13000,
        listing_status=ListingStatus.DRAFT,
    )
    listings.create_listing(
        sku_id=sku_hid.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="band-1",
        listed_price_krw=13000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 3. ANALYZED unlisted SKU (neither bunjang nor band)
    skus.create_sku(
        sku_id="sku-unlisted",
        content_uid="cnt-unlisted",
        sku_code="NN-UNLISTED01",
        title="미발행 대기 상품",
        brand="POLO",
        category="SHIRT",
        size="L",
        base_list_price_krw=35000,
        state=SkuState.ANALYZED,
    )

    adapter = _StubBunjangAdapter(
        [
            {
                "remote_listing_id": "388001",
                "bunjang_remote_title": "[85] 미샤 라운드넥 니트 스웨터",
                "bunjang_remote_price_krw": 42000,
                "bunjang_hidden": False,
            },
            {
                "remote_listing_id": "388002",
                "bunjang_remote_title": "[M] COS 스트라이프 반팔 티셔츠 상의",
                "bunjang_remote_price_krw": 13000,
                "bunjang_hidden": True,
            },
        ]
    )
    runtime = _StubRuntime(db, adapter, tmp_path)
    sync_res = runtime.sync_bunjang_live_listings()

    assert sync_res["auto_linked_count"] == 2
    assert sync_res["visible_count"] == 1
    assert sync_res["hidden_count"] == 1
    assert sync_res["unregistered_count"] == 0

    # Existing DRAFT rows updated in-place (no duplicate bunjang rows) and promoted to LISTED
    vis_bj_rows = [
        lst
        for lst in listings.list_for_sku(sku_vis.sku_id)
        if lst.channel_code == ChannelCode.BUNJANG
    ]
    assert len(vis_bj_rows) == 1
    assert vis_bj_rows[0].listing_id == draft_vis.listing_id
    assert vis_bj_rows[0].remote_listing_id == "388001"
    assert vis_bj_rows[0].listing_status == ListingStatus.ACTIVE
    assert "+09:00" in str(vis_bj_rows[0].last_synced_at)
    assert skus.get_sku(sku_vis.sku_id).state == SkuState.LISTED

    hid_bj_rows = [
        lst
        for lst in listings.list_for_sku(sku_hid.sku_id)
        if lst.channel_code == ChannelCode.BUNJANG
    ]
    assert len(hid_bj_rows) == 1
    assert hid_bj_rows[0].listing_id == draft_hid.listing_id
    assert hid_bj_rows[0].remote_listing_id == "388002"
    assert hid_bj_rows[0].listing_status == ListingStatus.DELISTED
    assert "+09:00" in str(hid_bj_rows[0].last_synced_at)
    assert skus.get_sku(sku_hid.sku_id).state == SkuState.LISTED

    # Single Read SSOT verification across mission-control, live-ops, inventory, and band overview
    engine = MagicMock()
    engine.telemetry_status.return_value = {"running": True}
    engine.recent_activity.return_value = []
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": engine},
        tick_interval_sec=60.0,
    )

    mc = daemon.get_mission_control("ninety_nine")
    live = daemon.get_live_ops_status("ninety_nine")
    inv = daemon.get_inventory_catalog("ninety_nine", state="ACTIVE")
    band_ov = daemon.get_band_overview("ninety_nine")

    # Bunjang active/hidden/sync time must match 100% across all endpoints
    assert mc["bunjang"]["active_count"] == 1
    assert mc["bunjang"]["hidden_or_reserved_count"] == 1
    assert "+09:00" in mc["bunjang"]["last_synced_at"]

    assert live["channels"]["bunjang"]["active_count"] == mc["bunjang"]["active_count"]
    assert live["channels"]["bunjang"]["hidden_count"] == mc["bunjang"]["hidden_or_reserved_count"]
    assert live["channels"]["bunjang"]["last_synced_at"] == mc["bunjang"]["last_synced_at"]

    assert inv["counts"]["bunjang_active"] == mc["bunjang"]["active_count"]
    assert inv["counts"]["bunjang_hidden"] == mc["bunjang"]["hidden_or_reserved_count"]
    assert inv["counts"]["bunjang_last_synced_at"] == mc["bunjang"]["last_synced_at"]

    # Channel counts must match 100% across mission-control, inventory, and band overview
    assert inv["counts"]["bunjang_only"] == mc["inventory"]["counts"]["bunjang_only"] == 1
    assert inv["counts"]["band_only"] == mc["inventory"]["counts"]["band_only"] == 1
    assert inv["counts"]["unlisted"] == mc["inventory"]["counts"]["unlisted"] == 1
    assert band_ov["store_snapshot"]["band_only"] == inv["counts"]["band_only"]


def test_chrome_guard_unblock_heavy_resources_detaches_routes() -> None:
    class FakePage:
        def __init__(self) -> None:
            self.unrouted = []

        def route(self, pattern: str, handler) -> None:
            pass

        def unroute_all(self, *, behavior: str = "default") -> None:
            self.unrouted.append(behavior)

    page = FakePage()
    block_heavy_resources(page)
    assert page._nnos_heavy_resources_blocked is True
    unblock_heavy_resources(page)
    assert page.unrouted == ["ignoreErrors"]
    assert page._nnos_heavy_resources_blocked is False


def test_sold_sku_unpublished_bunjang_draft_is_idempotently_delisted(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "phase1_sold_draft_cleanup.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    sku = skus.create_sku(
        sku_id="sku-sold-draft",
        content_uid="cnt-sold-draft",
        sku_code="SOLD-DRAFT-01",
        title="판매 완료 상품",
        brand="POLO",
        category="SHIRT",
        size="L",
        base_list_price_krw=30000,
        state=SkuState.ANALYZED,
    )
    skus.update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=30000,
        sold_at="2026-12-17T13:00:00+09:00",
    )
    draft = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="",
        listed_price_krw=30000,
        listing_status=ListingStatus.DRAFT,
    )
    runtime = _StubRuntime(db, _StubBunjangAdapter([]), tmp_path)

    first_sync = runtime.sync_bunjang_live_listings()
    assert first_sync["sold_draft_cleanup_count"] == 1
    assert listings.get_listing(draft.listing_id).listing_status == ListingStatus.DELISTED

    second_sync = runtime.sync_bunjang_live_listings()
    assert second_sync["sold_draft_cleanup_count"] == 0
    assert listings.get_listing(draft.listing_id).listing_status == ListingStatus.DELISTED

"""Phase 2-A mutation -> cache invalidation -> SSE -> read consistency tests."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang.common import BunjangCommonMixin
from nnos.services.bunjang.sync_mixin import BunjangSyncMixin
from nnos.v3_server.cache import get_hub_cache


class _FakeBunjangAdapter(BunjangAdapter):
    def __init__(self, payload: list[dict[str, object]]) -> None:
        self._payload = payload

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


class _FakeRegistry:
    def __init__(self, adapter: BunjangAdapter) -> None:
        self._adapter = adapter

    def list_by_channel(self, channel: ChannelCode):
        if channel == ChannelCode.BUNJANG:
            return [self._adapter]
        return []


class _Runtime(BunjangSyncMixin, BunjangCommonMixin):
    def __init__(self, db: LedgerDatabase, adapter: BunjangAdapter, tmp_path: Path) -> None:
        self.db = db
        self.unit_of_work = LedgerUnitOfWork(db)
        self.channel_registry = _FakeRegistry(adapter)
        self.storage = SimpleNamespace(media_vault_dir=tmp_path / "vault")

    def _mark_bunjang_session_verified(self) -> None:
        pass

    def record_manual_sale_outcome(
        self,
        sku_id: str,
        *,
        channel_code: str,
        final_sold_price_krw: int,
    ) -> dict[str, object]:
        skus = SkuRepository(self.db)
        sku = skus.get_sku(sku_id)
        assert sku is not None
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            state=SkuState.SOLD,
            sold_channel=ChannelCode(channel_code.lower()),
            final_sold_price=final_sold_price_krw,
            sold_at="2026-12-17T13:00:00+09:00",
        )
        return {"sku_id": sku_id, "final_sold_price_krw": final_sold_price_krw}


def _seed_store_caches(store_id: str) -> None:
    cache = get_hub_cache()
    cache.invalidate("")
    for key in (
        f"mc:{store_id}",
        f"live:{store_id}",
        f"band:{store_id}:40",
        f"inventory:{store_id}:all",
        f"pickup:{store_id}:band",
        "consolidated:pickup",
        "diag:all",
    ):
        cache.get_or_set(key, 60.0, lambda k=key: {"stale": k})


def _assert_store_caches_cleared(store_id: str) -> None:
    cache = get_hub_cache()
    for key in (
        f"mc:{store_id}",
        f"live:{store_id}",
        f"band:{store_id}:40",
        f"inventory:{store_id}:all",
        f"pickup:{store_id}:band",
        "consolidated:pickup",
        "diag:all",
    ):
        assert cache.get_or_set(key, 60.0, lambda: {"fresh": True}) == {"fresh": True}


def test_phase2a_sale_confirm_pickup_cancel_and_bunjang_sync_pipeline(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "phase2a.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    sku = skus.create_sku(
        sku_id="sku-p2a-1",
        content_uid="cnt-p2a-1",
        sku_code="P2A001",
        title="[L] 폴로 옥스포드 셔츠",
        brand="POLO",
        category="SHIRT",
        size="L",
        base_list_price_krw=45000,
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="",
        listed_price_krw=45000,
        listing_status=ListingStatus.DRAFT,
    )

    adapter = _FakeBunjangAdapter(
        [
            {
                "remote_listing_id": "770011",
                "bunjang_remote_title": "[L] 폴로 옥스포드 셔츠",
                "bunjang_remote_price_krw": 45000,
                "bunjang_hidden": False,
            }
        ]
    )
    runtime = _Runtime(db, adapter, tmp_path)
    bus = HubEventBus()
    engine = MagicMock()
    engine.telemetry_status.return_value = {"running": True}
    engine.recent_activity.return_value = []
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": engine},
        event_bus=bus,
        tick_interval_sec=60.0,
    )

    with bus.subscribe() as queue:
        # 1. Bunjang live sync -> cache clear + ledger_changed SSE + all views updated
        _seed_store_caches("ninety_nine")
        daemon.start_bunjang_full_sync("ninety_nine", mode="live")
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if daemon.get_bunjang_sync_status("ninety_nine")["status"] == "COMPLETED":
                break
            time.sleep(0.02)
        assert daemon.get_bunjang_sync_status("ninety_nine")["status"] == "COMPLETED"
        _assert_store_caches_cleared("ninety_nine")

        events = []
        while not queue.empty():
            events.append(queue.get_nowait())
        assert any(
            e.event_type == "ledger_changed"
            and e.store_id == "ninety_nine"
            and e.payload.get("action") == "bunjang_sync_live"
            and "+09:00" in str(e.payload.get("ts_kst") or "")
            for e in events
        )
        assert daemon.get_mission_control("ninety_nine")["bunjang"]["active_count"] == 1
        inv_active = daemon.get_inventory_catalog("ninety_nine", state="ACTIVE")
        assert inv_active["counts"]["bunjang_only"] == 1

        # 2. Confirm remote sale -> cache clear + ledger_changed SSE + all views reflect SOLD
        _seed_store_caches("ninety_nine")
        daemon.confirm_remote_sale(
            "ninety_nine",
            sku_id=sku.sku_id,
            sold_price_krw=42000,
            channel_code="karrot",
            hide_bunjang=False,
        )
        _assert_store_caches_cleared("ninety_nine")
        events.clear()
        while not queue.empty():
            events.append(queue.get_nowait())
        assert any(
            e.event_type == "ledger_changed"
            and e.payload.get("action") == "sale_confirmed"
            and e.payload.get("sku_id") == sku.sku_id
            for e in events
        )
        mc_sold = daemon.get_mission_control("ninety_nine")
        inv_sold = daemon.get_inventory_catalog("ninety_nine", state="ALL")
        band_ov = daemon.get_band_overview("ninety_nine")
        pickup_sold = daemon.get_pickup_sold("ninety_nine", channel="karrot", period="7d")
        assert mc_sold["inventory"]["counts"]["sold"] == 1
        assert inv_sold["counts"]["sold"] == 1
        assert band_ov["store_snapshot"]["both"] == 0
        assert isinstance(pickup_sold["items"], list)

        # 3. Cancel pickup sale -> cache clear + ledger_changed SSE + all views revert SOLD
        _seed_store_caches("ninety_nine")
        daemon.cancel_pickup_sale(
            "ninety_nine",
            channel_code="karrot",
            item_key=sku.sku_id,
            sku_id=sku.sku_id,
            reason="테스트 취소",
        )
        _assert_store_caches_cleared("ninety_nine")
        events.clear()
        while not queue.empty():
            events.append(queue.get_nowait())
        assert any(
            e.event_type == "ledger_changed"
            and e.payload.get("action") == "pickup_cancel_sale"
            and e.payload.get("sku_id") == sku.sku_id
            for e in events
        )
        assert daemon.get_mission_control("ninety_nine")["inventory"]["counts"]["sold"] == 0
        assert daemon.get_inventory_catalog("ninety_nine", state="ALL")["counts"]["sold"] == 0

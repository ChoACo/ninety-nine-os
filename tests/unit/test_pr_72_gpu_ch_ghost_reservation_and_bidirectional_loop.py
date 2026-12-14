"""PR-72 regressions: GPU yield, CH Band light, ghost reservation purge, 7d & 2-way loop."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.domain.entities import KST
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    SkuState,
)
from nnos.gpu.telemetry import SystemGpuMetrics, is_external_gpu_busy
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine


def test_gpu_yield_ignores_idle_desktop_chrome_vram_and_triggers_on_real_game() -> None:
    """2,501 MB VRAM at 0% GPU (desktop + Chrome) must NOT trigger game yield."""
    desktop_chrome = SystemGpuMetrics(
        gpu_name="NVIDIA GeForce RTX 5060 Ti",
        util_pct=0,
        vram_used_mb=2_501,
        vram_total_mb=16_311,
        vram_free_mb=13_810,
        source="test",
    )
    assert is_external_gpu_busy(desktop_chrome, os_allocated_mb=0) is False

    real_game = SystemGpuMetrics(
        gpu_name="NVIDIA GeForce RTX 5060 Ti",
        util_pct=42,
        vram_used_mb=5_400,
        vram_total_mb=16_311,
        vram_free_mb=10_911,
        source="test",
    )
    assert is_external_gpu_busy(real_game, os_allocated_mb=0) is True


def test_channel_health_lights_up_band_from_band_ledger_posts() -> None:
    """_read_channel_health inspects band_ledger_posts so CH Band light turns green."""
    vm_src = Path("src/nnos/hud/viewmodels/mission_control_vm.py").read_text(encoding="utf-8")
    ast.parse(vm_src)
    assert "SELECT COUNT(*) AS cnt FROM band_ledger_posts;" in vm_src
    assert 'if code == "band" and band_ledger_count > 0:' in vm_src


def test_ghost_scheduled_rotations_are_excluded_and_purged(tmp_path: Path) -> None:
    """SCHEDULED rotation rows without an actual RESERVED Band listing are purged."""
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    rot_repo = BandRotationRepository(db)

    with db.write_transaction():
        ghost_sku = sku_repo.create_sku(
            sku_id="sku-ghost-rot",
            sku_code="NN-G1",
            content_uid="uid-g1",
            state=SkuState.LISTED,
            title="[140] 베네통 아동 패딩",
            brand="베네통",
            category="아우터",
            gender_target=GenderTarget.KIDS,
            size="140",
            base_list_price_krw=36000,
            band_list_price_krw=5000,
        )
        live_sku = sku_repo.create_sku(
            sku_id="sku-live-rot",
            sku_code="NN-L1",
            content_uid="uid-l1",
            state=SkuState.ROTATING,
            title="[150] 지프 아동 바람막이",
            brand="지프",
            category="아우터",
            gender_target=GenderTarget.KIDS,
            size="150",
            base_list_price_krw=12000,
            band_list_price_krw=5000,
        )
        listing_repo.create_listing(
            sku_id=live_sku.sku_id,
            channel_code=ChannelCode.BAND,
            account_id="default",
            remote_listing_id="reserved://sku-live-rot",
            listed_price_krw=5000,
            listing_status=ListingStatus.RESERVED,
        )
        rot_repo.create_rotation(
            sku_id=ghost_sku.sku_id,
            rotation_status=BandRotationStatus.SCHEDULED,
            next_account_slot="default",
        )
        rot_repo.create_rotation(
            sku_id=live_sku.sku_id,
            rotation_status=BandRotationStatus.SCHEDULED,
            next_account_slot="default",
        )

    scheduled = rot_repo.list_scheduled_rotations()
    assert [row.sku_id for row in scheduled] == ["sku-live-rot"]

    purged = rot_repo.purge_stale_scheduled_rotations()
    assert purged == 1
    assert rot_repo.get_rotation("sku-ghost-rot").rotation_status == BandRotationStatus.ELIGIBLE  # type: ignore[union-attr]


def test_clockwork_bidirectional_bunjang_sold_to_band_and_7d_grace(tmp_path: Path) -> None:
    """bunjang_sold_sync cascades Band cleanup and grace gear uses 7-day deletion threshold."""
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()

    class _BidirectionalRuntime:
        def __init__(self) -> None:
            self.sold_called = 0
            self.reconcile_band_called = 0
            self.grace_days_seen: list[int] = []

        def run_bunjang_sync_sold(self) -> dict[str, Any]:
            self.sold_called += 1
            return {"synced": 1}

        def reconcile_bunjang_sold_against_band(self) -> dict[str, Any]:
            self.reconcile_band_called += 1
            return {
                "deleted_zero_comment_post_count": 2,
                "cancelled_queue_count": 1,
                "flagged_double_sale_warning_count": 0,
            }

        def list_band_sold_bunjang_cleanup_targets(
            self, *, grace_days: int = 3
        ) -> list[dict[str, Any]]:
            self.grace_days_seen.append(grace_days)
            return [{"sku_id": "sku-old", "eligible": True}]

        def cleanup_band_sold_bunjang_after_grace(
            self, *, grace_days: int = 3
        ) -> dict[str, Any]:
            self.grace_days_seen.append(grace_days)
            return {"deleted_count": 1}

    rt = _BidirectionalRuntime()
    t0 = datetime(2026, 12, 14, 18, 0, tzinfo=KST)
    engine = AutonomousClockworkEngine(
        db,
        rt,
        store_profile_id="ninety_nine",
        startup_grace_sec=0,
        now_provider=lambda: t0 + timedelta(seconds=10),
    )

    sold_gear = next(g for g in engine._gears if g.gear_id == "bunjang_sold_sync")
    r_sold = engine.run_gear(sold_gear)
    assert r_sold.status == "OK"
    assert rt.sold_called == 1
    assert rt.reconcile_band_called == 1
    assert "삭제 2" in r_sold.summary

    grace_gear = next(g for g in engine._gears if g.gear_id == "band_7d_grace_cleanup")
    r_grace = engine.run_gear(grace_gear)
    assert r_grace.status == "OK"
    assert rt.grace_days_seen == [7, 7]
    assert "7일 경과" in r_grace.summary

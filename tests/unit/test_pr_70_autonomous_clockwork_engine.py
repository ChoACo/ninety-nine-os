"""PR-70 tests: AutonomousClockworkEngine priority, lockout, auto-hide/push, and HUD wiring."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import (
    AutonomousClockworkEngine,
    is_in_damine_band_lockout,
)


class _StubRuntime:
    def __init__(self) -> None:
        self.hidden_calls: list[list[str]] = []
        self.push_calls: list[list[str]] = []
        self.band_sync_calls: int = 0
        self.bunjang_sold_calls: int = 0
        self.cleanup_calls: int = 0
        self.fail_next_bunjang_sold: bool = False

    def hide_bunjang_skus(self, sku_ids: list[str]) -> dict[str, Any]:
        self.hidden_calls.append(list(sku_ids))
        return {"hidden": len(sku_ids)}

    def push_bunjang_updates(self, sku_ids: list[str]) -> dict[str, Any]:
        self.push_calls.append(list(sku_ids))
        return {"pushed": len(sku_ids)}

    def import_band_incremental_ledger(
        self, *, days: int = 3, background: bool = True
    ) -> dict[str, Any]:
        _ = (days, background)
        self.band_sync_calls += 1
        return {"total_posts": 12, "matched_skus": 4, "band_sold_synced": 1, "linked_listings": 1}

    def run_bunjang_sync_sold(self) -> dict[str, Any]:
        if self.fail_next_bunjang_sold:
            self.fail_next_bunjang_sold = False
            raise RuntimeError("transient cdp timeout")
        self.bunjang_sold_calls += 1
        return {"synced": 2}

    def list_band_sold_bunjang_cleanup_targets(
        self, *, grace_days: int = 3
    ) -> list[dict[str, Any]]:
        _ = grace_days
        return []

    def cleanup_band_sold_bunjang_after_grace(self, *, grace_days: int = 3) -> dict[str, Any]:
        _ = grace_days
        self.cleanup_calls += 1
        return {"deleted_count": 0}


def test_damine_lockout_blocks_band_gear_only_for_damine() -> None:
    """Damine 20:57:30~21:01:30 & 21:27:30~21:31:30 lock out Band gear without affecting 99."""
    lockout_dt = datetime(2026, 12, 14, 20, 59, 0, tzinfo=KST)
    reopen_dt = datetime(2026, 12, 14, 21, 29, 0, tzinfo=KST)
    normal_dt = datetime(2026, 12, 14, 20, 30, 0, tzinfo=KST)

    assert is_in_damine_band_lockout("damine", lockout_dt) is True
    assert is_in_damine_band_lockout("damine", reopen_dt) is True
    assert is_in_damine_band_lockout("damine", normal_dt) is False
    assert is_in_damine_band_lockout("ninety_nine", lockout_dt) is False


def test_clockwork_auto_hides_band_sold_pushes_dirty_and_handles_backoff(
    tmp_path: Path,
) -> None:
    """Engine runs priority gears serially, re-arms hide after Band sold, backs off on error."""
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)

    with db.write_transaction():
        sold_sku = sku_repo.create_sku(
            sku_id="sku-band-sold-1",
            sku_code="NN-1001",
            content_uid="uid-1001",
            state=SkuState.SOLD,
            title="[L] 나이키 바람막이",
            brand="나이키",
            category="아우터",
            gender_target=GenderTarget.MEN,
            size="L",
            base_list_price_krw=30000,
            band_list_price_krw=5000,
            sold_channel=ChannelCode.BAND,
            final_sold_price=7000,
        )
        listing_repo.create_listing(
            sku_id=sold_sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id="500001",
            remote_url="https://m.bunjang.co.kr/products/500001",
            listed_price_krw=30000,
            listing_status=ListingStatus.ACTIVE,
        )
        dirty_sku = sku_repo.create_sku(
            sku_id="sku-dirty-1",
            sku_code="NN-1002",
            content_uid="uid-1002",
            state=SkuState.LISTED,
            title="[M] 아디다스 후드",
            brand="아디다스",
            category="상의",
            gender_target=GenderTarget.UNISEX,
            size="M",
            base_list_price_krw=25000,
            band_list_price_krw=5000,
            attributes={"bunjang_dirty_fields": ["price"]},
        )
        listing_repo.create_listing(
            sku_id=dirty_sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id="500002",
            remote_url="https://m.bunjang.co.kr/products/500002",
            listed_price_krw=25000,
            listing_status=ListingStatus.ACTIVE,
        )

    t0 = datetime(2026, 12, 14, 18, 0, 0, tzinfo=KST)
    clock = [t0]
    runtime = _StubRuntime()
    engine = AutonomousClockworkEngine(
        db,
        runtime,
        store_profile_id="ninety_nine",
        startup_grace_sec=90,
        now_provider=lambda: clock[0],
    )

    # During startup grace window, no gear runs
    assert engine.pick_next_due_gear() is None

    # Advance past startup grace: Gear 1 (band_sold_bunjang_hide) runs first
    clock[0] = t0 + timedelta(seconds=95)
    g1 = engine.pick_next_due_gear()
    assert g1 is not None and g1.gear_id == "band_sold_bunjang_hide"
    r1 = engine.run_gear(g1)
    assert r1.status == "OK" and r1.mutated is True
    assert runtime.hidden_calls == [["sku-band-sold-1"]]

    # Gear 2 (bunjang_dirty_push) runs next
    g2 = engine.pick_next_due_gear()
    assert g2 is not None and g2.gear_id == "bunjang_dirty_push"
    r2 = engine.run_gear(g2)
    assert r2.status == "OK" and r2.mutated is True
    assert runtime.push_calls == [["sku-dirty-1"]]

    # Gear 3 (band_incremental_sync) promotes 1 SOLD -> immediately re-arms band_sold_bunjang_hide
    g3 = engine.pick_next_due_gear()
    assert g3 is not None and g3.gear_id == "band_incremental_sync"
    r3 = engine.run_gear(g3)
    assert r3.status == "OK" and r3.mutated is True
    g_next = engine.pick_next_due_gear()
    assert g_next is not None and g_next.gear_id == "band_sold_bunjang_hide"
    engine.run_gear(g_next)

    # Gear 4 (bunjang_sold_sync) transient error triggers backoff without crashing
    runtime.fail_next_bunjang_sold = True
    g4 = engine.pick_next_due_gear()
    assert g4 is not None and g4.gear_id == "bunjang_sold_sync"
    r4 = engine.run_gear(g4)
    assert r4.status == "ERROR" and r4.mutated is False


def test_app_wires_clockwork_engine_staggered_for_dual_stores() -> None:
    """MissionControlWindow mounts AutonomousClockworkEngine with staggered startup grace."""
    app_src = (
        Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
        + "\n"
        + Path("src/nnos/hud/app_workers.py").read_text(encoding="utf-8")
    )
    ast.parse(app_src)
    assert "class _ClockworkWorker(QThread):" in app_src
    assert "grace_sec = 135 if self.store_profile_id == \"damine\" else 90" in app_src
    assert "def _tick_clockwork_engine(self) -> None:" in app_src
    assert "def _on_clockwork_finished(self, payload: object) -> None:" in app_src

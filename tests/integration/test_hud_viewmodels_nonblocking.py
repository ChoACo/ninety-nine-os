from __future__ import annotations

from datetime import datetime

from conftest import create_sku

from nnos.domain.entities import KST, kst_week_key
from nnos.domain.enums import (
    BudgetBucket,
    ChannelCode,
    ListingStatus,
    SchedulerTaskStatus,
    SkuState,
)
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    MissionControlViewModel,
)
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.listing_repo import ListingRepository


def test_viewmodel_reads_inventory_margin_budget_and_catchup_checkpoints(
    ledger_db: object,
) -> None:
    db = ledger_db
    now = datetime(2026, 12, 1, 18, 0, tzinfo=KST)
    create_sku(db, "SRC", target_state=SkuState.SOURCED)
    create_sku(db, "PHOTO", target_state=SkuState.PHOTOGRAPHED)
    create_sku(db, "ANALYZED", target_state=SkuState.ANALYZED)
    create_sku(db, "LISTED", target_state=SkuState.LISTED)
    create_sku(db, "ROTATING", target_state=SkuState.ROTATING)
    create_sku(db, "SOLD", target_state=SkuState.SOLD)
    create_sku(db, "LIQUIDATED", target_state=SkuState.LIQUIDATED)
    week = kst_week_key(now)
    with db.write_transaction() as conn:
        for bucket, amount in (
            (BudgetBucket.INTAKE.value, 4_000_000),
            (BudgetBucket.OPS.value, 5_000_000),
        ):
            conn.execute(
                """
                INSERT INTO api_usage_log (
                    usage_id, week_key_kst, bucket, role, requested_model,
                    budget_mode, settlement_status, actual_micro_usd, created_at
                ) VALUES (?, ?, ?, 'vision', 'test/model', 'NORMAL', 'SETTLED', ?, ?);
                """,
                (f"usage-{bucket}", week, bucket, amount, now.isoformat()),
            )
    checkpoints = CheckpointRepository(db)
    for key in CHECKPOINT_KEYS:
        checkpoints.upsert_checkpoint(
            key,
            status=(
                SchedulerTaskStatus.SUCCEEDED
                if key == "BAND_NEXT_DAY_10AM_RESERVE"
                else SchedulerTaskStatus.IDLE
            ),
            last_planned_for_date=("2026-12-02" if key == "BAND_NEXT_DAY_10AM_RESERVE" else None),
        )

    vm = MissionControlViewModel(db, clock=lambda: now)
    try:
        # The Future runs the database read on the dedicated HUD reader thread.
        snapshot = vm.refresh().result(timeout=3)
        assert snapshot.inventory.count("SOURCED") == 1
        assert snapshot.inventory.count("PHOTOGRAPHED") == 1
        assert snapshot.inventory.count("ANALYZED") == 1
        assert snapshot.inventory.count("LISTED") == 1
        assert snapshot.inventory.count("ROTATING") == 1
        assert snapshot.inventory.count("SOLD") == 1
        assert snapshot.inventory.count("LIQUIDATED") == 1
        assert snapshot.inventory.revenue_krw == 12_000
        assert snapshot.inventory.cost_krw == 5_000
        assert snapshot.inventory.net_margin_krw == 7_000
        assert snapshot.business.inventory_count == 5
        assert snapshot.business.inventory_value_krw == 150_000
        assert snapshot.business.dirty_count == 5
        assert snapshot.budget(BudgetBucket.INTAKE).mode == "DEGRADED_80"
        assert snapshot.budget(BudgetBucket.OPS).mode == "BLOCKED_100"
        assert snapshot.next_day_10am_reserved is True
        assert tuple(item.task_key for item in snapshot.checkpoints) == CHECKPOINT_KEYS
    finally:
        vm.close()


def test_viewmodel_reports_per_channel_sync_health_and_pending_errors(
    ledger_db: object,
) -> None:
    bunjang_sku = create_sku(ledger_db, "CH-BUNJANG")
    band_sku = create_sku(ledger_db, "CH-BAND")
    listings = ListingRepository(ledger_db)  # type: ignore[arg-type]
    listings.create_listing(
        sku_id=bunjang_sku,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900001",
        last_synced_at="2026-12-01T10:00:00+09:00",
    )
    listings.create_listing(
        sku_id=band_sku,
        channel_code=ChannelCode.BAND,
        listed_price_krw=12_000,
        listing_status=ListingStatus.RECONCILE_REQUIRED,
        error_detail="예약 결과 확인 필요",
    )

    vm = MissionControlViewModel(ledger_db)
    try:
        snapshot = vm.read_snapshot()
    finally:
        vm.close()
    health = {item.channel_code: item for item in snapshot.channel_health}

    assert health["bunjang"].status == "success"
    assert health["bunjang"].synced_count == 1
    assert health["fruits"].status == "idle"
    assert health["band"].status == "error"
    assert health["band"].error_count == 1

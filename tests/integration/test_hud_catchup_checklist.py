from __future__ import annotations

from datetime import datetime

from conftest import create_sku
from PyQt6.QtGui import QColor

from nnos.domain.entities import KST, kst_week_key
from nnos.domain.enums import BudgetBucket, ChannelCode, ListingStatus, SchedulerTaskStatus
from nnos.hud.app import MissionControlWindow
from nnos.hud.theme import ERROR, MUTED, SUCCESS
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    MissionControlViewModel,
)
from nnos.hud.views.dashboard_view import DashboardView
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.listing_repo import ListingRepository


def test_dashboard_checklist_and_budget_gauges_bind_from_snapshot(
    qapp: object, ledger_db: object
) -> None:
    now = datetime(2026, 12, 1, 18, 0, tzinfo=KST)
    week = kst_week_key(now)
    with ledger_db.write_transaction() as conn:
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
                (f"gauge-{bucket}", week, bucket, amount, now.isoformat()),
            )
    checkpoints = CheckpointRepository(ledger_db)
    for key in CHECKPOINT_KEYS:
        checkpoints.upsert_checkpoint(
            key,
            status=SchedulerTaskStatus.SUCCEEDED,
            last_planned_for_date="2026-12-02" if key.endswith("RESERVE") else None,
        )
    bunjang_sku = create_sku(ledger_db, "CH-HEALTH-BUNJANG")
    band_sku = create_sku(ledger_db, "CH-HEALTH-BAND")
    listings = ListingRepository(ledger_db)
    listings.create_listing(
        sku_id=bunjang_sku,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000101",
        last_synced_at="2026-12-01T10:00:00+09:00",
    )
    listings.create_listing(
        sku_id=band_sku,
        channel_code=ChannelCode.BAND,
        listed_price_krw=12_000,
        listing_status=ListingStatus.RECONCILE_REQUIRED,
        error_detail="예약 확인 대기",
    )

    vm = MissionControlViewModel(ledger_db, clock=lambda: now)
    window = MissionControlWindow(ledger_db, view_model=vm)
    try:
        snapshot = vm.read_snapshot()
        window._bind_snapshot(snapshot)
        assert len(window.dashboard.checkpoint_rows) == 5
        assert all(
            badge.text() == "SUCCEEDED"
            for _label, badge in window.dashboard.checkpoint_rows.values()
        )
        assert window.dashboard.checkpoint_rows[
            "BAND_NEXT_DAY_10AM_RESERVE"
        ][0].text() == "익일 10:00 밴드 예약 · 2026-12-02"
        assert window.dashboard.catchup_button.isEnabled()
        assert window.budget_bars["intake"].value() == 80
        assert window.budget_bars["ops"].value() == 100
        assert window.budget_labels["intake"].text() == "IN $4.00/$5"
        assert window.budget_labels["ops"].text() == "OPS $5.00/$5"
        assert window.health_signals[0]._color == QColor(SUCCESS)
        assert window.health_signals[1]._color == QColor(MUTED)
        assert window.health_signals[2]._color == QColor(ERROR)
        assert "번개장터 · 정상 동기화" in window.health_signals[0].toolTip()
        assert "후루츠 · 미설정 또는 대기" in window.health_signals[1].toolTip()
        assert "밴드 · 오류 확인 필요" in window.health_signals[2].toolTip()
    finally:
        window.close()
        vm.close()


def test_failed_catchup_checkpoint_shows_actual_error(
    qapp: object, ledger_db: object
) -> None:
    now = datetime(2026, 12, 1, 18, 0, tzinfo=KST)
    error = "TimeoutError: 번개장터 관리 행을 10초 안에 불러오지 못했습니다."
    CheckpointRepository(ledger_db).upsert_checkpoint(
        "SYNC_SOLD_ALL",
        status=SchedulerTaskStatus.FAILED,
        detail={"error": error},
    )
    view = DashboardView()
    vm = MissionControlViewModel(ledger_db, clock=lambda: now)

    view.bind(vm.read_snapshot())

    label, badge = view.checkpoint_rows["SYNC_SOLD_ALL"]
    assert error in label.text()
    assert label.toolTip() == error
    assert badge.toolTip() == error
    view.close()
    vm.close()
    _ = qapp

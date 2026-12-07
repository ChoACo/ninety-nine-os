"""PR-3.2 unit tests for the two-account, 14-day BAND rotation planner."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from nnos.channels.band.planner import (
    PendingBandJob,
    RotationPlan,
    next_weekdays,
    select_rotation_batch,
)
from nnos.domain.entities import KST, BandRotation
from nnos.domain.enums import BandRotationStatus

MONDAY = date(2026, 12, 7)
TUESDAY = date(2026, 12, 8)
WEDNESDAY = date(2026, 12, 9)
THURSDAY = date(2026, 12, 10)
FRIDAY = date(2026, 12, 11)
START = datetime(2026, 12, 7, 10, 0, tzinfo=KST)
FRIDAY_START = datetime(2026, 12, 11, 10, 0, tzinfo=KST)
UTC_START = datetime(2026, 12, 7, 1, 0, tzinfo=UTC)


def _rotation(
    sku_id: str,
    *,
    exposure_count: int = 0,
    first_posted_at: datetime | None = None,
    last_posted_at: datetime | None = None,
    expires_at_kst: datetime | None = None,
    rotation_status: BandRotationStatus = BandRotationStatus.ELIGIBLE,
) -> BandRotation:
    return BandRotation(
        sku_id=sku_id,
        rotation_status=rotation_status,
        exposure_count=exposure_count,
        first_posted_at=first_posted_at.isoformat() if first_posted_at else None,
        last_posted_at=last_posted_at.isoformat() if last_posted_at else None,
        expires_at_kst=expires_at_kst.isoformat() if expires_at_kst else None,
        band_body_text=f"{sku_id} 상품 설명",
    )


def _assigned_dates(plan: RotationPlan) -> list[date]:
    return sorted(
        day for day, slots in plan.assignments.items() if slots
    )


def _assigned_sku_ids(plan: RotationPlan) -> list[str]:
    return [
        slot.item.sku_id
        for day in sorted(plan.assignments)
        for slot in plan.assignments[day]
    ]


def test_next_weekdays_skips_weekend() -> None:
    assert next_weekdays(date(2026, 12, 11), 4) == [
        FRIDAY,
        date(2026, 12, 14),
        date(2026, 12, 15),
        date(2026, 12, 16),
    ]


def test_saturday_start_rolls_to_monday() -> None:
    assert next_weekdays(date(2026, 12, 12), 2) == [
        date(2026, 12, 14),
        date(2026, 12, 15),
    ]


def test_friday_to_monday_weekend_boundary() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=FRIDAY_START,
        days_count=3,
        daily_target=1,
        cooldown_days=14,
    )
    assert list(plan.assignments) == [
        FRIDAY,
        date(2026, 12, 14),
        date(2026, 12, 15),
    ]
    assert all(day.weekday() < 5 for day in plan.assignments)


def test_weekdays_only_false_includes_weekend() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=FRIDAY_START,
        days_count=3,
        daily_target=1,
        weekdays_only=False,
    )
    assert list(plan.assignments) == [
        FRIDAY,
        date(2026, 12, 12),
        date(2026, 12, 13),
    ]


def test_fourteen_day_cooldown_blocks_recent_and_consecutive_dates() -> None:
    plan = select_rotation_batch(
        [
            _rotation(
                "sku-a",
                last_posted_at=datetime(2026, 11, 20, 10, 0, tzinfo=KST),
            )
        ],
        start_dt=START,
        days_count=5,
        daily_target=1,
        cooldown_days=14,
    )
    assert _assigned_dates(plan) == [MONDAY]


def test_planned_slots_also_respect_cooldown() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=START,
        days_count=5,
        daily_target=1,
        cooldown_days=14,
    )
    assert _assigned_dates(plan) == [MONDAY]


def test_cooldown_below_fourteen_days_rejected() -> None:
    with pytest.raises(ValueError, match="14일"):
        select_rotation_batch([_rotation("sku-a")], start_dt=START, cooldown_days=13)


def test_item_expiring_during_window_is_excluded_for_entire_window() -> None:
    expiring_thursday = _rotation(
        "sku-expiring-thursday",
        first_posted_at=datetime(2026, 11, 26, 10, 0, tzinfo=KST),
    )
    expiring_friday = _rotation(
        "sku-expiring-friday",
        first_posted_at=datetime(2026, 11, 27, 10, 0, tzinfo=KST),
    )
    expired_before_window = _rotation(
        "sku-expired-before",
        first_posted_at=datetime(2026, 11, 22, 10, 0, tzinfo=KST),
    )
    healthy = _rotation(
        "sku-healthy",
        first_posted_at=datetime(2026, 12, 1, 10, 0, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [expiring_thursday, expiring_friday, expired_before_window, healthy],
        start_dt=START,
        days_count=5,
        daily_target=1,
        cooldown_days=14,
    )
    assigned = set(_assigned_sku_ids(plan))
    assert "sku-expiring-thursday" not in assigned
    assert "sku-expiring-friday" not in assigned
    assert "sku-expired-before" not in assigned
    assert "sku-healthy" in assigned


def test_item_expiring_after_window_is_allowed() -> None:
    healthy = _rotation(
        "sku-healthy",
        first_posted_at=datetime(2026, 11, 28, 10, 0, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [healthy],
        start_dt=START,
        days_count=5,
        daily_target=1,
        cooldown_days=14,
    )
    assert "sku-healthy" in _assigned_sku_ids(plan)


def test_explicit_expiry_midweek_is_excluded() -> None:
    item = _rotation(
        "sku-explicit-expiry",
        expires_at_kst=datetime(2026, 12, 9, 23, 59, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [item],
        start_dt=START,
        days_count=5,
        daily_target=1,
    )
    assert plan.total == 0
    assert plan.warnings


def test_priority_prefers_lower_exposure_then_older_last_post() -> None:
    high_exposure = _rotation(
        "sku-high-exposure",
        exposure_count=2,
        last_posted_at=datetime(2026, 11, 15, 10, 0, tzinfo=KST),
    )
    recent_post = _rotation(
        "sku-recent",
        exposure_count=0,
        last_posted_at=datetime(2026, 11, 21, 10, 0, tzinfo=KST),
    )
    older_post = _rotation(
        "sku-older",
        exposure_count=0,
        last_posted_at=datetime(2026, 11, 20, 10, 0, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [high_exposure, recent_post, older_post],
        start_dt=START,
        days_count=1,
        daily_target=1,
    )
    assert [slot.item.sku_id for slot in plan.assignments[MONDAY]] == ["sku-older"]


def test_priority_breaks_expiry_tie_before_sku_id() -> None:
    later_expiry = _rotation(
        "sku-a-late-expiry",
        first_posted_at=datetime(2026, 12, 3, 10, 0, tzinfo=KST),
        last_posted_at=datetime(2026, 11, 1, 10, 0, tzinfo=KST),
    )
    earlier_expiry = _rotation(
        "sku-z-early-expiry",
        first_posted_at=datetime(2026, 12, 1, 10, 0, tzinfo=KST),
        last_posted_at=datetime(2026, 11, 1, 10, 0, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [later_expiry, earlier_expiry],
        start_dt=START,
        days_count=1,
        daily_target=1,
    )
    assert [slot.item.sku_id for slot in plan.assignments[MONDAY]] == [
        "sku-z-early-expiry"
    ]


def test_priority_uses_sku_id_as_final_tiebreaker() -> None:
    first = _rotation(
        "sku-a",
        first_posted_at=datetime(2026, 12, 1, 10, 0, tzinfo=KST),
        last_posted_at=datetime(2026, 11, 1, 10, 0, tzinfo=KST),
    )
    second = _rotation(
        "sku-b",
        first_posted_at=datetime(2026, 12, 1, 10, 0, tzinfo=KST),
        last_posted_at=datetime(2026, 11, 1, 10, 0, tzinfo=KST),
    )
    plan = select_rotation_batch(
        [second, first],
        start_dt=START,
        days_count=1,
        daily_target=1,
    )
    assert [slot.item.sku_id for slot in plan.assignments[MONDAY]] == ["sku-a"]


def test_stock_shortage_warning() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a"), _rotation("sku-b")],
        start_dt=START,
        days_count=1,
        daily_target=5,
    )
    assert plan.total == 2
    assert any("가용 상품 부족 2/5" in warning for warning in plan.warnings)


def test_no_shortage_warning_when_target_met() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a"), _rotation("sku-b")],
        start_dt=START,
        days_count=1,
        daily_target=2,
    )
    assert plan.total == 2
    assert plan.warnings == []


def test_two_account_cross_assignment_and_ten_minute_slots() -> None:
    items = [_rotation(f"sku-{index}") for index in range(4)]
    plan = select_rotation_batch(
        items,
        start_dt=START,
        days_count=1,
        daily_target=4,
        slot_interval_minutes=10,
    )
    slots = plan.assignments[MONDAY]
    assert [slot.account_id for slot in slots] == [
        "default",
        "slot2",
        "default",
        "slot2",
    ]
    assert [slot.scheduled_at for slot in slots] == [
        "2026-12-07T10:00:00+09:00",
        "2026-12-07T10:10:00+09:00",
        "2026-12-07T10:20:00+09:00",
        "2026-12-07T10:30:00+09:00",
    ]
    assert plan.account_counts == {"default": 2, "slot2": 2}


def test_two_account_balance_across_multiple_days() -> None:
    items = [_rotation(f"sku-{index}") for index in range(6)]
    plan = select_rotation_batch(
        items,
        start_dt=START,
        days_count=2,
        daily_target=3,
    )
    assert plan.total == 6
    assert plan.account_counts == {"default": 3, "slot2": 3}
    assert [slot.account_id for slot in plan.assignments[MONDAY]] == [
        "default",
        "slot2",
        "default",
    ]
    assert [slot.account_id for slot in plan.assignments[TUESDAY]] == [
        "slot2",
        "default",
        "slot2",
    ]


def test_default_slot_interval_places_posts_two_minutes_apart() -> None:
    items = [_rotation(f"sku-{index}") for index in range(3)]
    plan = select_rotation_batch(
        items,
        start_dt=START,
        days_count=1,
        daily_target=3,
    )
    assert [slot.scheduled_at for slot in plan.assignments[MONDAY]] == [
        "2026-12-07T10:00:00+09:00",
        "2026-12-07T10:02:00+09:00",
        "2026-12-07T10:04:00+09:00",
    ]


def test_unsupported_slot_interval_rejected() -> None:
    with pytest.raises(ValueError, match="0분, 2분 또는 10분"):
        select_rotation_batch(
            [_rotation("sku-a")],
            start_dt=START,
            slot_interval_minutes=5,
        )


def test_non_aligned_start_time_rejected() -> None:
    with pytest.raises(ValueError, match="2분 단위"):
        select_rotation_batch(
            [_rotation("sku-a")],
            start_dt=datetime(2026, 12, 7, 10, 5, tzinfo=KST),
        )
    with pytest.raises(ValueError, match="2분 단위"):
        select_rotation_batch(
            [_rotation("sku-a")],
            start_dt=datetime(2026, 12, 7, 10, 0, 30, tzinfo=KST),
        )


def test_non_eligible_status_is_filtered() -> None:
    sold = _rotation("sku-sold", rotation_status=BandRotationStatus.SOLD)
    paused = _rotation("sku-paused", rotation_status=BandRotationStatus.PAUSED)
    eligible = _rotation("sku-eligible")
    plan = select_rotation_batch(
        [sold, paused, eligible],
        start_dt=START,
        days_count=1,
        daily_target=5,
    )
    assert _assigned_sku_ids(plan) == ["sku-eligible"]


def test_pending_job_reserves_cooldown_around_its_date() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=START,
        days_count=4,
        daily_target=1,
        cooldown_days=14,
        pending_jobs=[
            PendingBandJob(
                sku_id="sku-a",
                scheduled_at=datetime(2026, 12, 8, 10, 0, tzinfo=KST),
            )
        ],
    )
    assert _assigned_dates(plan) == []


def test_planned_slot_exposes_account_slot_alias() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=START,
        days_count=1,
        daily_target=1,
    )
    slot = plan.assignments[MONDAY][0]
    assert slot.account_slot == slot.account_id == "default"
    assert slot.scheduled_at.startswith("2026-12-07T10:00:00")


def test_start_time_naive_is_treated_as_kst() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=datetime(2026, 12, 7, 10, 0),
        days_count=1,
        daily_target=1,
    )
    assert plan.assignments[MONDAY][0].scheduled_at == "2026-12-07T10:00:00+09:00"


def test_start_time_must_be_timezone_consistent() -> None:
    plan = select_rotation_batch(
        [_rotation("sku-a")],
        start_dt=UTC_START,
        days_count=1,
        daily_target=1,
    )
    assert plan.assignments[MONDAY][0].scheduled_at == "2026-12-07T10:00:00+09:00"

"""Deterministic two-account, 14-day BAND rotation planner (Layer 3).

Ported from the production ``../ninety-nine-shell/core/band_inventory.py``
``next_weekdays``/``select_rotation_batch`` algorithm with three v2.1 changes:

1. Inputs are the immutable :class:`~nnos.domain.entities.BandRotation` rows from
   the SQLite SSOT instead of JSON inventory records.
2. Expiry is fail-closed for the whole planning window: an item whose 14-day
   deadline lands on any weekday in the window is not scheduled for that window.
3. Slots are assigned round-robin to the two BAND accounts (``default`` and
   ``slot2``) while keeping the original fair priority ordering.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from functools import partial

from nnos.domain.entities import KST, BandRotation, kst_now
from nnos.domain.enums import BandRotationStatus

DEFAULT_ACCOUNT_SLOTS: tuple[str, ...] = ("default", "slot2")
ALLOWED_SLOT_INTERVALS_MINUTES: frozenset[int] = frozenset({0, 2, 10})


@dataclass(frozen=True, slots=True)
class PendingBandJob:
    """An already-queued BAND post that fairness calculations must respect."""

    sku_id: str
    scheduled_at: datetime | str
    account_id: str = "default"

    def __post_init__(self) -> None:
        if not self.sku_id.strip():
            raise ValueError("PendingBandJob.sku_id must be non-empty")
        if not self.account_id.strip():
            raise ValueError("PendingBandJob.account_id must be non-empty")


@dataclass(frozen=True, slots=True)
class PlannedSlot:
    """One deterministic posting slot in a rotation plan."""

    item: BandRotation
    scheduled_at: str
    account_id: str = "default"

    @property
    def account_slot(self) -> str:
        """Alias matching the ``BandRotation.next_account_slot`` vocabulary."""

        return self.account_id


@dataclass(slots=True)
class RotationPlan:
    """Assignments keyed by weekday plus operator-facing shortage warnings."""

    assignments: dict[date, list[PlannedSlot]]
    warnings: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(len(slots) for slots in self.assignments.values())

    @property
    def account_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for slots in self.assignments.values():
            for slot in slots:
                counts[slot.account_id] = counts.get(slot.account_id, 0) + 1
        return counts


def next_weekdays(start: date, count: int) -> list[date]:
    """Return ``count`` Monday-Friday dates starting at/after ``start``."""

    if count < 0:
        raise ValueError("count must be >= 0")
    result: list[date] = []
    cursor = start
    while len(result) < count:
        if cursor.weekday() < 5:
            result.append(cursor)
        cursor += timedelta(days=1)
    return result


def next_band_schedule(now: datetime | None = None) -> str:
    """Return the next reservable 10:00 KST slot (30-minute minimum lead time)."""
    candidate = _default_start(now)
    return candidate.isoformat(timespec="seconds")


def next_band_reservation_datetime(now: datetime | None = None) -> datetime:
    """Choose today when 10:00 is at least 30 minutes away, otherwise tomorrow."""
    current = _as_kst(now) if now is not None else kst_now()
    if current is None:
        current = kst_now()
    today_slot = datetime.combine(current.date(), time(hour=10), tzinfo=KST)
    if current + timedelta(minutes=30) <= today_slot:
        return today_slot
    return today_slot + timedelta(days=1)


def select_rotation_batch(
    items: Iterable[BandRotation],
    *,
    start_dt: datetime | None = None,
    days_count: int = 5,
    daily_target: int = 10,
    cooldown_days: int = 14,
    expire_days: int = 14,
    slot_interval_minutes: int = 2,
    weekdays_only: bool = True,
    account_slots: Sequence[str] = DEFAULT_ACCOUNT_SLOTS,
    pending_jobs: Sequence[PendingBandJob] = (),
) -> RotationPlan:
    """Build a fair, cooldown-safe rotation plan for the requested window.

    Priority is ``(exposure_count, last_posted_ts, days_until_expiry, sku_id)``
    ascending. The 14-day expiry is checked against the *end* of the planning
    window, so an item that will expire during the week is excluded from the
    entire window rather than collecting a few low-value exposures.
    """

    if days_count < 1 or daily_target < 1:
        raise ValueError("배정 일수와 일일 목표 수량은 1 이상이어야 합니다.")
    if cooldown_days < 14:
        raise ValueError("연속 예약 및 최근 게시 중복 방지를 위해 쿨다운은 최소 14일이어야 합니다.")
    if expire_days < 1:
        raise ValueError("만료 일수는 1 이상이어야 합니다.")
    if slot_interval_minutes not in ALLOWED_SLOT_INTERVALS_MINUTES:
        raise ValueError("같은 날 시간 간격은 0분, 2분 또는 10분만 지원합니다.")

    slots = tuple(
        dict.fromkeys(value.strip() for value in account_slots if value and value.strip())
    )
    if not slots:
        raise ValueError("하나 이상의 밴드 계정 슬롯이 필요합니다.")

    start = _as_kst(start_dt) if start_dt is not None else _default_start()
    if start is None:
        start = _default_start()
    if start.minute % 2 or start.second or start.microsecond:
        raise ValueError("첫 예약 시각은 초 없이 2분 단위여야 합니다.")

    target_dates = (
        next_weekdays(start.date(), days_count)
        if weekdays_only
        else [start.date() + timedelta(days=offset) for offset in range(days_count)]
    )
    last_target_day = target_dates[-1]

    catalog: dict[str, BandRotation] = {}
    expiry_dates: dict[str, date | None] = {}
    for item in items:
        if item.rotation_status != BandRotationStatus.ELIGIBLE:
            continue
        if not item.sku_id.strip():
            continue
        expiry = _expiry_date(item, expire_days)
        if expiry is not None and expiry <= last_target_day:
            continue
        catalog[item.sku_id] = item
        expiry_dates[item.sku_id] = expiry

    sim_exposure = {sku: max(0, item.exposure_count) for sku, item in catalog.items()}
    sim_first: dict[str, date | None] = {
        sku: _date_of(item.first_posted_at) for sku, item in catalog.items()
    }
    sim_last_date: dict[str, date | None] = {
        sku: _date_of(item.last_posted_at) for sku, item in catalog.items()
    }
    sim_last_ts: dict[str, float] = {}
    cooldown_until: dict[str, date | None] = {
        sku: _date_of(item.cooldown_until_kst) for sku, item in catalog.items()
    }
    for sku, item in catalog.items():
        posted = _as_kst(item.last_posted_at)
        sim_last_ts[sku] = posted.timestamp() if posted is not None else -1.0

    reserved: dict[str, list[date]] = {sku: [] for sku in catalog}
    queued_events: dict[date, list[str]] = {}
    account_usage: dict[str, int] = dict.fromkeys(slots, 0)
    for job in pending_jobs:
        if job.sku_id not in catalog:
            continue
        scheduled = _as_kst(job.scheduled_at)
        if scheduled is None:
            continue
        queued_day = scheduled.date()
        reserved[job.sku_id].append(queued_day)
        queued_events.setdefault(queued_day, []).append(job.sku_id)
        if job.account_id in account_usage and queued_day <= last_target_day:
            account_usage[job.account_id] += 1

    applied_queue_dates: set[date] = set()
    for queued_day in sorted(day for day in queued_events if day < target_dates[0]):
        _apply_queued_day(
            queued_day,
            queued_events[queued_day],
            start=start,
            sim_exposure=sim_exposure,
            sim_first=sim_first,
            sim_last_date=sim_last_date,
            sim_last_ts=sim_last_ts,
        )
        applied_queue_dates.add(queued_day)

    assignments: dict[date, list[PlannedSlot]] = {day: [] for day in target_dates}
    warnings: list[str] = []
    for day in target_dates:
        for queued_day in sorted(
            value for value in queued_events if value <= day and value not in applied_queue_dates
        ):
            _apply_queued_day(
                queued_day,
                queued_events[queued_day],
                start=start,
                sim_exposure=sim_exposure,
                sim_first=sim_first,
                sim_last_date=sim_last_date,
                sim_last_ts=sim_last_ts,
            )
            applied_queue_dates.add(queued_day)

        eligible: list[BandRotation] = []
        for sku, item in catalog.items():
            expiry = expiry_dates[sku]
            if expiry is not None and day >= expiry:
                continue
            cooled_until = cooldown_until[sku]
            if cooled_until is not None and day < cooled_until:
                continue
            if any(
                abs((day - reserved_day).days) < cooldown_days
                for reserved_day in reserved[sku]
            ):
                continue
            last = sim_last_date[sku]
            if last is not None and (day - last).days < cooldown_days:
                continue
            eligible.append(item)

        chosen = sorted(
            eligible,
            key=partial(
                _priority_key,
                day=day,
                expiry_dates=expiry_dates,
                sim_exposure=sim_exposure,
                sim_last_ts=sim_last_ts,
            ),
        )[:daily_target]
        if len(chosen) < daily_target:
            warnings.append(
                f"{day.isoformat()}: 가용 상품 부족 {len(chosen)}/{daily_target}벌 · "
                f"쿨다운 {cooldown_days}일 유지"
            )

        for index, item in enumerate(chosen):
            scheduled = datetime.combine(day, start.timetz()) + timedelta(
                minutes=index * slot_interval_minutes
            )
            if scheduled.date() != day:
                warnings.append(
                    f"{day.isoformat()}: 예약 가능 시간 초과로 나머지 슬롯을 생략했습니다."
                )
                break
            account_id = _next_account(account_usage, slots)
            assignments[day].append(
                PlannedSlot(
                    item=item,
                    scheduled_at=scheduled.isoformat(),
                    account_id=account_id,
                )
            )
            sim_exposure[item.sku_id] += 1
            sim_first[item.sku_id] = sim_first[item.sku_id] or day
            sim_last_date[item.sku_id] = day
            sim_last_ts[item.sku_id] = scheduled.timestamp()
            reserved[item.sku_id].append(day)

    return RotationPlan(assignments=assignments, warnings=warnings)


def _as_kst(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def _date_of(value: datetime | str | None) -> date | None:
    parsed = _as_kst(value)
    return parsed.date() if parsed is not None else None


def _default_start(now: datetime | None = None) -> datetime:
    return next_band_reservation_datetime(now)


def _expiry_date(item: BandRotation, expire_days: int) -> date | None:
    explicit = _date_of(item.expires_at_kst)
    if explicit is not None:
        return explicit
    first = _date_of(item.first_posted_at)
    return first + timedelta(days=expire_days) if first is not None else None


def _priority_key(
    item: BandRotation,
    *,
    day: date,
    expiry_dates: dict[str, date | None],
    sim_exposure: dict[str, int],
    sim_last_ts: dict[str, float],
) -> tuple[int, float, int, str]:
    expiry = expiry_dates[item.sku_id]
    days_until_expiry = (expiry - day).days if expiry is not None else 999
    return (
        sim_exposure[item.sku_id],
        sim_last_ts[item.sku_id],
        days_until_expiry,
        item.sku_id,
    )


def _apply_queued_day(
    day: date,
    sku_ids: Sequence[str],
    *,
    start: datetime,
    sim_exposure: dict[str, int],
    sim_first: dict[str, date | None],
    sim_last_date: dict[str, date | None],
    sim_last_ts: dict[str, float],
) -> None:
    queued_ts = datetime.combine(day, start.timetz()).timestamp()
    for sku_id in sku_ids:
        sim_exposure[sku_id] += 1
        sim_first[sku_id] = sim_first[sku_id] or day
        previous = sim_last_date[sku_id]
        sim_last_date[sku_id] = day if previous is None else max(previous, day)
        sim_last_ts[sku_id] = max(sim_last_ts[sku_id], queued_ts)


def _next_account(account_usage: dict[str, int], slots: Sequence[str]) -> str:
    minimum = min(account_usage[slot] for slot in slots)
    for slot in slots:
        if account_usage[slot] == minimum:
            account_usage[slot] += 1
            return slot
    raise AssertionError("account slots must be non-empty")


__all__ = [
    "ALLOWED_SLOT_INTERVALS_MINUTES",
    "DEFAULT_ACCOUNT_SLOTS",
    "PendingBandJob",
    "PlannedSlot",
    "RotationPlan",
    "next_weekdays",
    "next_band_schedule",
    "next_band_reservation_datetime",
    "select_rotation_batch",
]

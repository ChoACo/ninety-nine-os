"""Autonomous daily 60-item Naver Band rotation planner and sold-state guards.

Single source of truth for:
1. Distinguishing active *future* Band reservations from completed past exposures
   so previously posted items never stay permanently locked as "예약중".
2. Multi-tier daily 60-item auto-fill prioritization (new -> cooled-down ->
   short-interval fill) so daily Band work fills up to 60 items (30 + 30 across
   default & slot2) without manual curation.
3. Brand/category/gender interleaving and two-account slot alternation.
4. Attribute-level sold/unavailable guards to prevent sold items from leaking
   into Band queues.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.entities import KST, ChannelListing
from nnos.domain.enums import ChannelCode, ListingStatus

_SOLD_STATUS_TOKENS: frozenset[str] = frozenset(
    {
        "sold",
        "판매완료",
        "거래완료",
        "배송완료",
        "정산완료",
        "낙찰완료",
        "판매확정",
        "liquidated",
        "폐기",
    }
)


@dataclass(frozen=True, slots=True)
class BandListingRotationInfo:
    """Aggregated reservation & past-exposure facts for one SKU's Band listings."""

    has_active_future_reservation: bool
    active_reservation_scheduled_at: str
    past_post_count: int
    latest_posted_at: datetime | None


@dataclass(frozen=True, slots=True)
class BandRotationSlotInfo:
    """Computed rotation tier, display status, and selectability for one SKU."""

    tier: int
    status_label: str
    days_since_post: int | None
    selectable: bool


def parse_kst_datetime(value: object) -> datetime | None:
    """Parse an ISO timestamp or YYYY-MM-DD date string into timezone-aware KST."""
    if isinstance(value, datetime):
        return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = datetime.strptime(text[:10], "%Y-%m-%d")
        except ValueError:
            return None
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def is_sku_marked_sold_in_attributes(attributes: Mapping[str, Any] | None) -> bool:
    """Return True if any attribute marker indicates the SKU is already sold."""
    if not isinstance(attributes, Mapping):
        return False
    for key in ("sale_status", "bunjang_status", "bunjang_sale_status", "status", "order_status"):
        raw = str(attributes.get(key) or "").strip().casefold()
        if raw in _SOLD_STATUS_TOKENS:
            return True
    for flag_key in ("is_sold", "sold", "sold_out", "band_sold", "band_sold_confirmed"):
        if attributes.get(flag_key) is True:
            return True
    for key in ("sold_at", "band_sold_at", "bunjang_sold_at", "sold_channel"):
        raw = str(attributes.get(key) or "").strip()
        if raw:
            return True
    hidden_reason = str(
        attributes.get("bunjang_hidden_reason") or attributes.get("hidden_reason") or ""
    ).strip().casefold()
    if hidden_reason and any(
        token in hidden_reason for token in ("sold", "판매", "낙찰")
    ):
        return True
    return False


def inspect_band_listings_for_rotation(
    listings: Sequence[ChannelListing],
    *,
    now_kst: datetime,
) -> BandListingRotationInfo:
    """Classify Band listings into active future reservations vs past exposures.

    Key invariant:
    - ``ListingStatus.ACTIVE`` is a *past/published* Band post, NEVER "예약중".
    - ``ListingStatus.RESERVED`` is only "예약중" while its ``scheduled_for_kst``
      is still in the future (``scheduled > now_kst``). Once ``scheduled <= now_kst``,
      the reservation has already gone live on Band and becomes a past exposure
      eligible for future rotation.
    """
    now = parse_kst_datetime(now_kst) or datetime.now(KST)
    has_future = False
    future_at = ""
    past_count = 0
    latest_posted: datetime | None = None

    for listing in listings:
        if listing.channel_code is not ChannelCode.BAND:
            continue
        if listing.listing_status in {ListingStatus.DELISTED, ListingStatus.DRAFT}:
            continue
        payload = listing.channel_payload if isinstance(listing.channel_payload, Mapping) else {}
        scheduled_dt = parse_kst_datetime(payload.get("scheduled_for_kst"))
        published_dt = parse_kst_datetime(listing.published_at)
        updated_dt = parse_kst_datetime(listing.updated_at)
        has_remote_id = bool(str(listing.remote_listing_id or "").strip())

        if listing.listing_status is ListingStatus.RESERVED:
            if scheduled_dt is not None:
                if scheduled_dt > now:
                    has_future = True
                    formatted = scheduled_dt.strftime("%m-%d %H:%M")
                    if not future_at or formatted < future_at:
                        future_at = formatted
                    continue
                # Scheduled time already passed -> treat as published past exposure.
                past_count += 1
                anchor = published_dt or scheduled_dt
                if anchor is not None and (latest_posted is None or anchor > latest_posted):
                    latest_posted = anchor
                continue
            # No scheduled_for_kst: only treat as pending if recently updated (<18h)
            # and confirmed with a remote listing id.
            if (
                has_remote_id
                and updated_dt is not None
                and (now - updated_dt) < timedelta(hours=18)
            ):
                has_future = True
                continue
            if has_remote_id or published_dt is not None:
                past_count += 1
                anchor = published_dt or updated_dt
                if anchor is not None and (latest_posted is None or anchor > latest_posted):
                    latest_posted = anchor
            continue

        if listing.listing_status is ListingStatus.ACTIVE:
            past_count += 1
            anchor = published_dt or scheduled_dt or updated_dt
            if anchor is not None and (latest_posted is None or anchor > latest_posted):
                latest_posted = anchor

    return BandListingRotationInfo(
        has_active_future_reservation=has_future,
        active_reservation_scheduled_at=future_at,
        past_post_count=past_count,
        latest_posted_at=latest_posted,
    )


def classify_rotation_slot(
    *,
    exposure_count: int,
    last_posted_at: datetime | None,
    has_active_future_reservation: bool,
    active_reservation_at: str = "",
    now_kst: datetime,
    cooldown_days: int = 7,
) -> BandRotationSlotInfo:
    """Compute rotation priority tier and human-readable status label."""
    now = parse_kst_datetime(now_kst) or datetime.now(KST)
    if has_active_future_reservation:
        label = f"예약중 ({active_reservation_at})" if active_reservation_at else "예약중"
        return BandRotationSlotInfo(
            tier=9,
            status_label=label,
            days_since_post=0,
            selectable=False,
        )

    days_since: int | None = None
    if last_posted_at is not None:
        days_since = max(0, (now.date() - last_posted_at.date()).days)

    if exposure_count > 0 and days_since == 0:
        return BandRotationSlotInfo(
            tier=8,
            status_label=f"{exposure_count}회 · 금일 게시",
            days_since_post=0,
            selectable=False,
        )

    if exposure_count <= 0:
        return BandRotationSlotInfo(
            tier=0,
            status_label="신규 대기",
            days_since_post=None,
            selectable=True,
        )

    if days_since is None or days_since >= cooldown_days:
        day_text = f"{days_since}일 경과" if days_since is not None else "재순환 가능"
        return BandRotationSlotInfo(
            tier=1,
            status_label=f"{exposure_count}회 노출 · {day_text} (재순환)",
            days_since_post=days_since,
            selectable=True,
        )

    if days_since >= 3:
        return BandRotationSlotInfo(
            tier=2,
            status_label=f"{exposure_count}회 노출 · {days_since}일 경과 (보충)",
            days_since_post=days_since,
            selectable=True,
        )

    return BandRotationSlotInfo(
        tier=3,
        status_label=f"{exposure_count}회 노출 · {days_since}일 경과 (60벌 채움)",
        days_since_post=days_since,
        selectable=True,
    )


def interleave_rotation_batch[T](
    items: Sequence[T],
    *,
    key_fn: Callable[[T], tuple[str, str, str]],
    max_count: int = 60,
) -> list[T]:
    """Interleave up to ``max_count`` items to avoid repeating brand/category/gender.

    Takes the already priority-ranked slice ``items[:max_count]`` so higher-tier
    items always stay inside the daily batch, then orders them smoothly so
    consecutive Band posts are visually diverse.
    """
    pool = list(items[: max(0, int(max_count))])
    if len(pool) <= 2:
        return pool

    remaining = list(pool)
    result: list[T] = []
    usage: tuple[dict[str, int], dict[str, int], dict[str, int]] = ({}, {}, {})

    while remaining:
        prev = key_fn(result[-1]) if result else ("", "", "")
        best_idx = 0
        best_score: tuple[int, int, int, int, int] | None = None
        for idx, item in enumerate(remaining):
            dims = key_fn(item)
            repeats = sum(
                1 for d_idx, val in enumerate(dims) if val and val == prev[d_idx]
            )
            counts = [usage[d_idx].get(val, 0) for d_idx, val in enumerate(dims)]
            score = (repeats, max(counts), sum(counts), counts[0], idx)
            if best_score is None or score < best_score:
                best_score = score
                best_idx = idx
        chosen = remaining.pop(best_idx)
        result.append(chosen)
        for d_idx, val in enumerate(key_fn(chosen)):
            usage[d_idx][val] = usage[d_idx].get(val, 0) + 1
    return result


def assign_two_account_slots[T](
    items: Sequence[T],
    *,
    preferred_slot_fn: Callable[[T], str],
    per_account: int = 30,
) -> list[tuple[T, str]]:
    """Assign up to ``per_account * 2`` items across ``default`` and ``slot2``.

    Respects each item's preferred alternating account slot when capacity remains,
    spilling over to the other account so a 60-item batch always packs 30 + 30.
    """
    cap = max(1, int(per_account))
    counts = {"default": 0, "slot2": 0}
    assigned: list[tuple[T, str]] = []
    for item in items[: cap * 2]:
        preferred = str(preferred_slot_fn(item) or "default").strip()
        if preferred not in counts:
            preferred = "default"
        other = "slot2" if preferred == "default" else "default"
        if counts[preferred] < cap:
            slot = preferred
        elif counts[other] < cap:
            slot = other
        else:
            break
        counts[slot] += 1
        assigned.append((item, slot))
    return assigned


__all__ = [
    "BandListingRotationInfo",
    "BandRotationSlotInfo",
    "assign_two_account_slots",
    "classify_rotation_slot",
    "inspect_band_listings_for_rotation",
    "interleave_rotation_batch",
    "is_sku_marked_sold_in_attributes",
    "parse_kst_datetime",
]

"""Low-price, stale-stock recommendations for the Naver BAND disposal channel."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from nnos.channels.band.planner import next_band_reservation_datetime
from nnos.domain.entities import KST, Sku, kst_now
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    OutboxJobType,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository

_RECOMMENDATION_STATES = (SkuState.LISTED, SkuState.ROTATING)
_TERMINAL_STATES = {SkuState.SOLD, SkuState.LIQUIDATED}


@dataclass(frozen=True, slots=True)
class BandDisposalCandidate:
    """One eligible SKU, ready for operator review."""

    sku: Sku
    age_days: int
    views: int | None
    market_tier: str
    starting_price_krw: int
    reason: str
    scheduled_for_kst: str = ""

    @property
    def sku_id(self) -> str:
        return self.sku.sku_id


@dataclass(frozen=True, slots=True)
class BandDisposalRecommendation:
    """Recommended daily subset plus the size of the complete eligible pool."""

    eligible_pool_count: int
    candidates: tuple[BandDisposalCandidate, ...]


class BandDisposalSelector:
    """Select low-value and long-held stock without exposing protected tiers."""

    def __init__(self, db: LedgerDatabase, *, clock: datetime | None = None) -> None:
        self._db = db
        self._skus = SkuRepository(db)
        self._now = _as_kst(clock or kst_now())

    def recommend(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> BandDisposalRecommendation:
        """Return the prioritized daily recommendations and eligible pool count."""
        excluded = self._already_reserved_skus()
        targets = [
            sku
            for state in _RECOMMENDATION_STATES
            for sku in self._skus.list_by_state(state)
        ]
        eligible: list[BandDisposalCandidate] = []
        for index, sku in enumerate(targets, start=1):
            if progress_callback is not None:
                progress_callback(index, len(targets), "밴드 추천 분석 중...")
            if sku.sku_id in excluded:
                continue
            candidate = self._candidate(sku)
            if candidate is not None:
                eligible.append(candidate)
        if progress_callback is not None and not targets:
            progress_callback(0, 0, "밴드 추천 분석 중...")
        eligible.sort(
            key=lambda item: (
                -item.age_days,
                item.market_tier != "NON_MAINSTREAM",
                item.views if item.views is not None else 2**31,
                item.sku.sku_code,
            )
        )
        pool_count = len(eligible)
        recommendation_count = (
            pool_count
            if pool_count < 15
            else min(60, max(15, pool_count // 5))
        )
        selected = _interleave_candidates(eligible)[:recommendation_count]
        first_slot = next_band_reservation_datetime(self._now)
        # The transferred shell publisher validates 10-minute reservation slots.
        scheduled = tuple(
            replace(
                candidate,
                scheduled_for_kst=(first_slot + timedelta(minutes=index * 10)).isoformat(
                    timespec="seconds"
                ),
            )
            for index, candidate in enumerate(selected)
        )
        return BandDisposalRecommendation(pool_count, scheduled)

    def select(self) -> tuple[BandDisposalCandidate, ...]:
        """Convenience API returning only the recommended subset."""
        return self.recommend().candidates

    def _candidate(self, sku: Sku) -> BandDisposalCandidate | None:
        if sku.state in _TERMINAL_STATES:
            return None
        attributes: dict[str, Any] = sku.attributes
        tier = str(attributes.get("market_tier") or "MAINSTREAM").strip().upper()
        if tier == "HIGH_END":
            return None

        age = _registration_age_days(sku, self._now.date())
        price = sku.base_list_price_krw
        if tier == "MAINSTREAM" and (price > 35_000 or age < 14):
            return None

        gender = sku.gender_target
        if tier != "NON_MAINSTREAM" and gender not in {
            GenderTarget.WOMEN,
            GenderTarget.KIDS,
        } and tier != "MAINSTREAM":
            return None
        if gender in {GenderTarget.WOMEN, GenderTarget.KIDS} and price > 40_000:
            return None
        if tier == "MAINSTREAM" and price > 35_000:
            return None

        if tier == "NON_MAINSTREAM":
            reason = f"저가 비주류 · 등록 {age}일"
        elif gender in {GenderTarget.WOMEN, GenderTarget.KIDS}:
            reason = f"여성·아동 처분 대상 · 등록 {age}일"
        else:
            reason = f"저가 주류 회전 필요 · 등록 {age}일"
        if attributes.get("bunjang_views") == 0:
            reason += " · 조회 없음"
        elif isinstance(attributes.get("bunjang_views"), int):
            reason += f" · 조회 {attributes['bunjang_views']}회"

        return BandDisposalCandidate(
            sku=sku,
            age_days=age,
            views=_non_negative_int(attributes.get("bunjang_views")),
            market_tier=tier,
            starting_price_krw=_starting_price(sku, tier),
            reason=reason,
        )

    def _already_reserved_skus(self) -> set[str]:
        """Fail closed for any BAND listing, reservation, or queued publication."""
        excluded: set[str] = set()
        with self._db.read_connection() as conn:
            listing_rows = conn.execute(
                """
                SELECT sku_id, listing_status, remote_listing_id, published_at,
                       updated_at, channel_payload_json
                FROM channel_listings WHERE channel_code = ?;
                """,
                (ChannelCode.BAND.value,),
            ).fetchall()
            for row in listing_rows:
                status = str(row["listing_status"])
                payload = _json_object(row["channel_payload_json"])
                scheduled = _date_time(payload.get("scheduled_for_kst"))
                published = _date_time(row["published_at"] or row["updated_at"])
                anchor = scheduled or published
                is_recent = anchor is not None and (
                    anchor >= self._now or self._now - anchor < timedelta(days=14)
                )
                if status == "RECONCILE_REQUIRED" or (
                    status != "DRAFT" and (is_recent or anchor is None)
                ):
                    excluded.add(str(row["sku_id"]))

            job_rows = conn.execute(
                """
                SELECT sku_id, status, created_at, payload_json FROM outbox_jobs
                WHERE channel_code = ? AND job_type = ?;
                """,
                (ChannelCode.BAND.value, OutboxJobType.PUBLISH.value),
            ).fetchall()
            for row in job_rows:
                created = _date_time(row["created_at"])
                if (
                    str(row["status"]) in {"PENDING", "IN_FLIGHT", "RECONCILE_REQUIRED"}
                    or created is None
                    or self._now - created < timedelta(days=14)
                ):
                    excluded.add(str(row["sku_id"]))

            rotation_rows = conn.execute(
                "SELECT sku_id, rotation_status, exposure_count, last_posted_at "
                "FROM band_rotation_state;"
            ).fetchall()
            for row in rotation_rows:
                status = str(row["rotation_status"])
                last_posted = _date_time(row["last_posted_at"])
                recent = last_posted is not None and (
                    last_posted >= self._now or self._now - last_posted < timedelta(days=14)
                )
                if (
                    status in {BandRotationStatus.SOLD.value, BandRotationStatus.EXPIRED_14D.value}
                    or status == BandRotationStatus.PAUSED.value
                    or recent
                    or (int(row["exposure_count"]) > 0 and last_posted is None)
                    or (status == BandRotationStatus.SCHEDULED.value and last_posted is None)
                ):
                    excluded.add(str(row["sku_id"]))
        return excluded


def _registration_age_days(sku: Sku, today: date) -> int:
    value = sku.attributes.get("bunjang_registered_at") or sku.first_listed_at
    if not isinstance(value, str) or not value.strip():
        value = sku.sourced_at
    try:
        parsed = datetime.fromisoformat(value[:10])
    except (TypeError, ValueError):
        return 0
    return max(0, (today - parsed.date()).days)


def _starting_price(sku: Sku, tier: str) -> int:
    grade = sku.condition_grade.casefold()
    excellent = any(term in grade for term in ("미사용", "새상품", "최상", "상태 좋음"))
    if sku.gender_target in {GenderTarget.WOMEN, GenderTarget.KIDS}:
        return 7_000 if excellent else 5_000 if tier == "MAINSTREAM" else 3_000
    return 10_000 if tier == "MAINSTREAM" else 7_000


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _as_kst(value: datetime) -> datetime:
    return value.replace(tzinfo=KST) if value.tzinfo is None else value.astimezone(KST)


def _date_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return {}
    try:
        import json

        parsed = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _interleave_candidates(
    candidates: list[BandDisposalCandidate],
) -> list[BandDisposalCandidate]:
    """Round-robin priority-ranked stock while avoiding repeated brand/category/gender."""
    remaining = list(candidates)
    result: list[BandDisposalCandidate] = []
    usage: dict[str, dict[str, int]] = {key: {} for key in ("brand", "category", "gender")}

    def dimensions(candidate: BandDisposalCandidate) -> dict[str, str]:
        return {
            "brand": candidate.sku.brand.strip().casefold() or "(브랜드 미상)",
            "category": candidate.sku.category.strip().casefold() or "(종류 미상)",
            "gender": candidate.sku.gender_target.value,
        }

    while remaining:
        previous = dimensions(result[-1]) if result else {}
        scored: list[tuple[tuple[int, int, int, int, int], int]] = []
        for index, candidate in enumerate(remaining):
            values = dimensions(candidate)
            repeats = sum(values[key] == previous.get(key) for key in values)
            counts = [usage[key].get(values[key], 0) for key in values]
            # Prefer full interleaving first, then balance each dimension, preserving
            # selector priority as the deterministic final tie-breaker.
            scored.append(((repeats, max(counts), sum(counts), counts[0], index), index))
        _, selected_index = min(scored)
        selected = remaining.pop(selected_index)
        result.append(selected)
        for key, value in dimensions(selected).items():
            usage[key][value] = usage[key].get(value, 0) + 1
    return result


__all__ = [
    "BandDisposalCandidate",
    "BandDisposalRecommendation",
    "BandDisposalSelector",
]

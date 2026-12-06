"""Low-price, stale-stock recommendations for the Naver BAND disposal channel."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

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

    def recommend(self) -> BandDisposalRecommendation:
        """Return the prioritized daily recommendations and eligible pool count."""
        excluded = self._already_reserved_skus()
        eligible = [
            candidate
            for state in _RECOMMENDATION_STATES
            for sku in self._skus.list_by_state(state)
            if sku.sku_id not in excluded
            if (candidate := self._candidate(sku)) is not None
        ]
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
        return BandDisposalRecommendation(pool_count, tuple(eligible[:recommendation_count]))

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
                SELECT sku_id, listing_status, remote_listing_id
                FROM channel_listings WHERE channel_code = ?;
                """,
                (ChannelCode.BAND.value,),
            ).fetchall()
            for row in listing_rows:
                if str(row["listing_status"]) != "DRAFT" or row["remote_listing_id"]:
                    excluded.add(str(row["sku_id"]))

            job_rows = conn.execute(
                """
                SELECT sku_id FROM outbox_jobs
                WHERE channel_code = ? AND job_type = ?;
                """,
                (ChannelCode.BAND.value, OutboxJobType.PUBLISH.value),
            ).fetchall()
            excluded.update(str(row["sku_id"]) for row in job_rows)

            rotation_rows = conn.execute(
                "SELECT sku_id, rotation_status, exposure_count FROM band_rotation_state;"
            ).fetchall()
            excluded.update(
                str(row["sku_id"])
                for row in rotation_rows
                if str(row["rotation_status"]) != BandRotationStatus.ELIGIBLE.value
                or int(row["exposure_count"]) > 0
            )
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


__all__ = [
    "BandDisposalCandidate",
    "BandDisposalRecommendation",
    "BandDisposalSelector",
]

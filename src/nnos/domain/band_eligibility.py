"""Pure domain rules for protecting selected inventory from BAND liquidation."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nnos.domain.entities import KST, Sku
from nnos.domain.normalization import is_luxury_brand

_SEASON_TERMS: dict[str, tuple[str, ...]] = {
    "winter": ("패딩", "코트", "니트", "기모", "겨울"),
    "spring": ("자켓", "재킷", "트렌치", "가디건", "셔츠", "봄"),
    "summer": ("반팔", "린넨", "민소매", "수영복", "여름"),
    "autumn": ("점퍼", "바람막이", "가을", "플리스", "후리스"),
}
_SEASONS_BY_MONTH = {
    12: ("winter", "spring"),
    1: ("winter", "spring"),
    2: ("winter", "spring"),
    3: ("spring", "summer"),
    4: ("spring", "summer"),
    5: ("spring", "summer"),
    6: ("summer", "autumn"),
    7: ("summer", "autumn"),
    8: ("summer", "autumn"),
    9: ("autumn", "winter"),
    10: ("autumn", "winter"),
    11: ("autumn", "winter"),
}


@dataclass(frozen=True, slots=True)
class BandEligibilityDecision:
    """Whether one SKU may be automatically transferred to the BAND pool."""

    eligible: bool
    reason: str
    protected: bool = False
    matched_seasons: tuple[str, ...] = ()

    @property
    def should_transfer(self) -> bool:
        return self.eligible

    @property
    def allowed(self) -> bool:
        return self.eligible


def _as_kst(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else value
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=KST) if parsed.tzinfo is None else parsed.astimezone(KST)


def evaluate_band_transfer_eligibility(
    sku: Sku,
    *,
    now_kst: datetime,
    max_price_krw: int = 40_000,
    stale_days: int = 21,
) -> BandEligibilityDecision:
    """Decide if a SKU is safe to place in the automatic BAND liquidation pool."""
    if max_price_krw < 0 or stale_days < 0:
        raise ValueError("max_price_krw and stale_days must be >= 0")
    attributes: dict[str, Any] = sku.attributes
    if attributes.get("band_protected") is True:
        return BandEligibilityDecision(False, "user_protected", protected=True)

    price = sku.band_list_price_krw or sku.base_list_price_krw
    if price > max_price_krw and is_luxury_brand(sku.brand):
        return BandEligibilityDecision(False, "luxury_brand_price_guard", protected=True)

    # Cheap items are deliberately liquidated regardless of the calendar season.
    if price <= max_price_krw:
        return BandEligibilityDecision(True, "low_price")

    now = _as_kst(now_kst)
    if now is None:
        raise ValueError("now_kst must be a valid datetime")
    listed = _as_kst(sku.first_listed_at or sku.sourced_at)
    if listed is not None and (now.date() - listed.date()).days >= stale_days:
        return BandEligibilityDecision(True, "stale_inventory")

    searchable = " ".join(
        part for part in (sku.title, sku.category, sku.description, sku.material) if part
    ).casefold()
    matched = tuple(
        season
        for season, terms in _SEASON_TERMS.items()
        if any(re.search(re.escape(term), searchable) for term in terms)
    )
    relevant = tuple(season for season in _SEASONS_BY_MONTH[now.month] if season in matched)
    if relevant:
        return BandEligibilityDecision(
            False,
            "current_or_next_season",
            protected=True,
            matched_seasons=relevant,
        )
    return BandEligibilityDecision(True, "off_season_or_nonseasonal", matched_seasons=matched)


__all__ = ["BandEligibilityDecision", "evaluate_band_transfer_eligibility"]

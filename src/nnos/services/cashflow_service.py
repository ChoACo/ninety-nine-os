"""Cashflow liquidation: AI-priced urgent sale and multi-channel channeling.

This service is the deterministic policy engine behind the HUD's
``🔥 급매 현금화`` tab. It only reads existing inventory, never touches source
photo folders, and writes every mutation through the ledger repositories.
"""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import json
import os
import shutil
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from nnos.channels.band.post_content import band_post_body, clean_band_title
from nnos.domain.entities import KST, Sku, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, OutboxJobType, SkuState
from nnos.domain.media_order import effective_media
from nnos.domain.normalization import normalize_exact_match_title
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mappers import row_to_sku
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository

from . import RuntimeServiceMixin

URGENT_SALE_NOTICE = (
    "⚡ [신상 입고 전 72시간 창고 급매] 오후 4시 전 결제 시 당일 발송 / "
    "2벌 이상 합배송 5,000원 추가 할인\n\n"
)
SAME_DAY_TAG = "[당일발송]"
_BUNJANG_TITLE_LIMIT = 40
_BAND_DAILY_CHECKPOINT = "band_daily_sync_2130"


def pending_band_daily_sync_slot(
    now_kst: datetime, last_completed_date: str | None
) -> str | None:
    """Return today's 21:30 KST slot, or yesterday's one-shot catch-up slot."""
    now = now_kst.replace(tzinfo=KST) if now_kst.tzinfo is None else now_kst.astimezone(KST)
    target = now.date() if now.time() >= time(21, 30) else now.date() - timedelta(days=1)
    slot = target.isoformat()
    return None if str(last_completed_date or "") == slot else slot

_ACTIVE_CHANNEL_STATUSES: tuple[ListingStatus, ...] = (
    ListingStatus.DRAFT,
    ListingStatus.RESERVED,
    ListingStatus.ACTIVE,
)
_BAND_CHANNELED_STATUSES: tuple[ListingStatus, ...] = (
    ListingStatus.RESERVED,
    ListingStatus.ACTIVE,
)
_CHANNEL_ORDER = {ChannelCode.BUNJANG.value: 0, ChannelCode.BAND.value: 1}
_NON_TERMINAL_STATES: tuple[SkuState, ...] = (
    SkuState.SOURCED,
    SkuState.PHOTOGRAPHED,
    SkuState.ANALYZED,
    SkuState.LISTED,
    SkuState.ROTATING,
)
_WINTER_TOKENS = (
    "겨울",
    "패딩",
    "다운",
    "구스",
    "코트",
    "자켓",
    "재킷",
    "점퍼",
    "니트",
    "스웨터",
    "후드",
    "아우터",
    "무스탕",
    "가죽자켓",
    "플리스",
    "기모",
)
_TIER_LABELS = {
    "HIGH_END": "고가",
    "MAINSTREAM": "주류",
    "NON_MAINSTREAM": "비주류",
}
_PADDING_TOKENS = (
    "패딩",
    "경량패딩",
    "다운",
    "구스",
    "덕다운",
    "웰론",
    "파카",
    "푸퍼",
    "롱패딩",
    "숏패딩",
)
_COAT_TOKENS = ("코트", "트렌치", "더플", "coat", "trench", "duffle")
_LIGHT_OUTERWEAR_TOKENS = (
    "자켓",
    "재킷",
    "점퍼",
    "바람막이",
    "블레이저",
    "플리스",
    "집업",
)
_HEAVY_OUTERWEAR_TOKENS = (
    "패딩",
    "다운",
    "구스",
    "코트",
    "무스탕",
    "가죽자켓",
    "가죽 자켓",
    "롱패딩",
    "야상",
    *_PADDING_TOKENS,
)
_BOTTOM_TOKENS = (
    "청바지",
    "데님",
    "바지",
    "팬츠",
    "슬랙스",
    "카고",
    "조거",
)
_MID_TOP_TOKENS = (
    "후드",
    "맨투맨",
    "니트",
    "스웨터",
    "가디건",
    "원피스",
    "트레이닝",
)
_LIGHT_TOP_TOKENS = (
    "반팔",
    "티셔츠",
    "셔츠",
    "블라우스",
    "나시",
    "폴로",
    "카라티",
)
BAND_ALLOWED_PRICES = (
    3_000,
    5_000,
    7_000,
    8_000,
    10_000,
    12_000,
    15_000,
    18_000,
    20_000,
)


def _round_1000(amount: int, *, min_krw: int = 3_000) -> int:
    """Round KRW to the nearest 1,000 with an operator-safe lower bound."""
    return max(int(min_krw), ((int(amount) + 500) // 1_000) * 1_000)


def _ceil_1000(amount: int, *, min_krw: int = 0) -> int:
    """Round KRW up to the next 1,000 without ever selling below ``min_krw``."""
    return max(int(min_krw), ((int(amount) + 999) // 1_000) * 1_000)


def _estimate_garment_weight_kg(category: str, title: str) -> float:
    """Estimate shipping weight from garment category/title keywords.

    The Bunjang loss floor prices clothing at 1kg=5,000 KRW, so a heavy padded
    coat (1.2kg) must defend 6,000 KRW before margin and fees while a t-shirt
    (0.3kg) only needs 1,500 KRW.
    """
    text = f"{category} {title}".casefold()
    if any(token in text for token in _HEAVY_OUTERWEAR_TOKENS):
        return 1.2
    if any(token in text for token in _LIGHT_OUTERWEAR_TOKENS):
        return 0.7
    if any(token in text for token in _BOTTOM_TOKENS):
        return 0.6
    if any(token in text for token in _MID_TOP_TOKENS):
        return 0.55
    if any(token in text for token in _LIGHT_TOP_TOKENS):
        return 0.3
    return 0.5


def _round_ratio_krw(amount: int, numerator: int, denominator: int) -> int:
    if denominator <= 0:
        return 0
    return max(0, (int(amount) * int(numerator) + denominator // 2) // denominator)


def _fee_basis_points(rate: float) -> int:
    return max(0, min(10_000, int(round(float(rate) * 10_000))))


def _normalize_tier(value: object) -> str:
    key = str(value or "").strip().upper().replace("-", "_").replace(" ", "_")
    if key in {"HIGH_END", "HIGHEND", "HIGH", "PREMIUM", "고가", "프리미엄"}:
        return "HIGH_END"
    if key in {"MAINSTREAM", "MAIN", "주류", "대중"}:
        return "MAINSTREAM"
    return "NON_MAINSTREAM"


def _snap_band_trade_price(
    amount: int, *, min_krw: int, max_krw: int
) -> int:
    """Snap a Band amount to the nearest supported real-trade price unit."""
    minimum = int(min_krw)
    maximum = int(max_krw)
    in_range = [
        price
        for price in BAND_ALLOWED_PRICES
        if minimum <= price <= maximum
    ]
    if in_range:
        return min(in_range, key=lambda price: (abs(price - int(amount)), price))
    above_minimum = [price for price in BAND_ALLOWED_PRICES if price >= minimum]
    return min(above_minimum) if above_minimum else minimum


def _resolve_band_gender(sku: Sku) -> str:
    gender = str(getattr(sku.gender_target, "value", sku.gender_target) or "")
    gender = gender.strip().upper()
    text = f"{sku.title} {sku.category}".casefold()
    if gender == "KIDS" or any(
        token in text for token in ("아동", "키즈", "주니어", "유아", "여아", "남아")
    ):
        return "KIDS"
    if gender == "WOMEN":
        return "WOMEN"
    if gender == "MEN":
        return "MEN"
    size = str(sku.size or "").strip().upper()
    if any(token in sku.title for token in ("남성", "남자")) or size in {
        "95",
        "100",
        "105",
        "110",
        "115",
        "L",
        "XL",
        "2XL",
        "XXL",
        "32",
        "34",
        "36",
    }:
        return "MEN"
    return "WOMEN"


def _is_band_padding(sku: Sku) -> bool:
    text = f"{sku.category} {sku.title}".casefold()
    return any(token in text for token in _PADDING_TOKENS)


def _is_band_padding_or_coat(sku: Sku) -> bool:
    text = f"{sku.category} {sku.title}".casefold()
    return _is_band_padding(sku) or any(token in text for token in _COAT_TOKENS)


def _band_price_bounds(gender: str, is_padding: bool) -> tuple[int, int, int]:
    bounds = {
        ("KIDS", False): (3_000, 3_000, 7_000),
        ("KIDS", True): (5_000, 7_000, 10_000),
        ("WOMEN", False): (5_000, 5_000, 12_000),
        ("WOMEN", True): (10_000, 12_000, 20_000),
        ("MEN", False): (8_000, 8_000, 15_000),
        ("MEN", True): (15_000, 15_000, 20_000),
    }
    return bounds.get((str(gender).upper(), bool(is_padding)), bounds[("WOMEN", False)])


def _compute_band_price_krw(
    sku: Sku,
    tier: str,
    current_price: int,
    band_floor: int,
    policy: CashflowPolicy,
    *,
    age_days: int = 0,
    views: int = 0,
    likes: int = 0,
    learned_pricer: Any | None = None,
) -> int:
    """Return the fixed Band price for padding/coats or all other clothing."""
    del tier, current_price, band_floor, policy, age_days, views, likes, learned_pricer
    return 10_000 if _is_band_padding_or_coat(sku) else 5_000


def _band_eligibility(
    tier: str,
    current_price: int,
    age_days: int,
    is_padding: bool,
) -> tuple[bool, str]:
    if tier == "HIGH_END":
        return False, "고가 상품 밴드 제외"
    if tier == "MAINSTREAM":
        if current_price >= 45_000:
            return False, "고가 주류 밴드 제외"
        if current_price >= 35_000 and age_days < 30:
            return False, "주류 브랜드 번개 보호 (3.5만원+ · 30일 미만)"
    elif tier == "NON_MAINSTREAM" and current_price >= 45_000:
        return False, "고가 비주류 밴드 제외"
    if is_padding and current_price >= 60_000:
        return False, "고가 패딩 밴드 제외"
    return True, ""


def _attribute_anchor_int(attributes: Mapping[str, Any], key: str) -> int:
    value = _attribute_int(attributes, key)
    if value > 0:
        return value
    for nested_key in (
        "ai_analysis",
        "market_analysis",
        "pricing",
        "price_analysis",
        "analysis",
    ):
        nested = attributes.get(nested_key)
        if isinstance(nested, Mapping):
            value = _attribute_int(nested, key)
            if value > 0:
                return value
    return 0


def _ai_price_anchor(attributes: Mapping[str, Any]) -> int:
    # P25 is the primary fast-sale market anchor, followed by the available
    # recommendation and median when no lower-quartile estimate exists.
    for key in (
        "market_p25_krw",
        "market_recommended_price_krw",
        "ai_recommended_price_krw",
        "market_median_krw",
    ):
        value = _attribute_anchor_int(attributes, key)
        if value > 0:
            return value
    return 0


def _compute_ai_optimal_price_krw(
    *,
    attributes: Mapping[str, Any],
    current_price: int,
    tier: str,
    age_days: int,
    views: int,
    likes: int,
    season_status: str,
    bunjang_floor: int,
    effective_cost_krw: int,
    estimated_weight_kg: float,
    policy: CashflowPolicy,
    unsold_urgent_days: int = 0,
    today_kst: str | None = None,
    last_applied_date: str | None = None,
    last_applied_price_krw: int | None = None,
) -> tuple[int, str]:
    """Compute a product-specific urgent price from market and sell-through signals."""
    anchor = _ai_price_anchor(attributes)
    p25 = _attribute_anchor_int(attributes, "market_p25_krw")
    tier_discount_cap = {
        "HIGH_END": 18,
        "MAINSTREAM": 32,
        "NON_MAINSTREAM": 45,
    }.get(tier, 45)

    # Pick a point inside each requested age-pressure band. The age progression
    # is continuous within a band so similarly-aged items can still differ.
    days = max(0, int(age_days))
    if days < 14:
        discount_pct = 5 + min(5, days * 5 / 13)
    elif days < 30:
        discount_pct = 12 + min(6, (days - 14) * 6 / 15)
    elif days < 60:
        discount_pct = 20 + min(8, (days - 30) * 8 / 29)
    else:
        discount_pct = 28 + min(12, (days - 60) * 12 / 60)

    price_resistance = views >= 50 or likes >= 3
    low_exposure = views < 10
    if price_resistance:
        discount_pct += 5 + min(3, max(0, likes - 3) / 3)
    if season_status == "OFF_SEASON":
        discount_pct += 8 + (4 if days >= 30 else 0)
    elif season_status == "PEAK":
        discount_pct -= 4
    if low_exposure:
        # Lack of exposure should not trigger a deep markdown. Keep the target
        # close to market, while still positioning it 12-15% below the anchor.
        discount_pct = 12 + min(3, max(0, days // 30))

    discount_pct = max(0, min(float(tier_discount_cap), discount_pct))
    market_base = anchor or max(0, int(current_price))
    discount_target = int(round(max(0, current_price) * (100 - discount_pct) / 100))
    # P25 is an initial market target ceiling, not another percentage discount.
    # Other market anchors are advisory and never raise the current asking price.
    market_target = min(market_base, current_price) if market_base > 0 else current_price
    target = min(discount_target, market_target)
    if p25 > 0:
        target = min(target, p25)
    tier_minimum = (
        max(0, int(current_price)) * (100 - tier_discount_cap) + 99
    ) // 100
    tier_floor = _ceil_1000(tier_minimum)
    target = max(tier_floor, target)
    recommended = max(
        int(bunjang_floor),
        min(int(current_price), _round_1000(target, min_krw=1_000)),
    )
    applied_discount = (
        max(0, int(round((current_price - recommended) * 100 / current_price)))
        if current_price > 0
        else 0
    )
    rationale_parts = [f"AI -{applied_discount}%", f"{days}일 정체"]
    if price_resistance:
        rationale_parts.append("찜저항" if likes >= 3 else "조회저항")
    elif low_exposure:
        rationale_parts.append("노출부족 시세-12~15%")
    if season_status == "PEAK":
        rationale_parts.append("성수기 +4%p 방어")
    elif season_status == "OFF_SEASON":
        rationale_parts.append("역시즌 급매")
    if anchor:
        rationale_parts.append(f"시세앵커 {anchor:,}원")
    rationale_parts.append(f"{float(estimated_weight_kg):g}kg방어")

    if today_kst and last_applied_date == today_kst:
        if last_applied_price_krw and last_applied_price_krw > 0:
            recommended = max(int(bunjang_floor), last_applied_price_krw)
        rationale_parts.append("오늘 반영됨")
    elif (
        today_kst
        and last_applied_date
        and last_applied_date < today_kst
        and unsold_urgent_days >= 1
    ):
        maximum_discount = {
            "HIGH_END": 22.0,
            "MAINSTREAM": 40.0,
            "NON_MAINSTREAM": 55.0,
        }.get(tier, 55.0)
        daily_rate = {
            "HIGH_END": 1.5,
            "MAINSTREAM": 3.0,
            "NON_MAINSTREAM": 4.0,
        }.get(tier, 4.0)
        planned_markdown = daily_rate * int(unsold_urgent_days)
        if price_resistance:
            planned_markdown += 2.0
        if season_status == "PEAK" and views < 10:
            planned_markdown *= 0.5
        initial_discount = (
            max(0.0, (current_price - recommended) * 100 / current_price)
            if current_price > 0
            else 0.0
        )
        re_markdown_pct = min(
            max(0.0, maximum_discount - initial_discount), planned_markdown
        )
        total_discount = min(maximum_discount, initial_discount + re_markdown_pct)
        remarkdown_target = int(
            round(max(0, current_price) * (100 - total_discount) / 100)
        )
        previous_price = (
            int(last_applied_price_krw)
            if isinstance(last_applied_price_krw, int)
            and not isinstance(last_applied_price_krw, bool)
            and last_applied_price_krw > 0
            else recommended
        )
        recommended = max(
            int(bunjang_floor),
            min(
                previous_price,
                recommended,
                _round_1000(remarkdown_target, min_krw=1_000),
            ),
        )
        rationale_parts.append(
            f"재급매 {int(unsold_urgent_days)}일차(추가 -{re_markdown_pct:.0f}%p)"
        )
        if previous_price <= bunjang_floor or recommended <= bunjang_floor:
            rationale_parts.append("최저방어 도달")

    applied_discount = (
        max(0, int(round((current_price - recommended) * 100 / current_price)))
        if current_price > 0
        else 0
    )
    rationale_parts[0] = f"AI -{applied_discount}%"
    return recommended, " · ".join(rationale_parts)


def _date_prefix(value: object) -> str | None:
    text = str(value or "").strip()
    if len(text) < 10:
        return None
    candidate = text[:10]
    try:
        datetime.strptime(candidate, "%Y-%m-%d")
    except ValueError:
        return None
    return candidate


def _sku_reference_date(sku: Sku) -> str | None:
    """Use the earliest valid source, first-listing, or Bunjang registration date."""
    attributes = sku.attributes
    candidates = [
        item
        for item in (
            _date_prefix(sku.sourced_at),
            _date_prefix(sku.first_listed_at),
            _date_prefix(attributes.get("bunjang_registered_at")),
        )
        if item
    ]
    return min(candidates) if candidates else None


def _candidate_reference_date(candidate: CashflowCandidate) -> str | None:
    candidates = [
        item
        for item in (
            _date_prefix(candidate.sourced_at),
            _date_prefix(candidate.registered_at),
        )
        if item
    ]
    return min(candidates) if candidates else None


def _attribute_int(
    attributes: Mapping[str, Any], key: str, default: int = 0
) -> int:
    value = attributes.get(key)
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        try:
            return max(0, int(float(value.strip())))
        except ValueError:
            return default
    return default


def _attribute_float(
    attributes: Mapping[str, Any], key: str, default: float = 0.0
) -> float:
    value = attributes.get(key)
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, (int, float)):
        return max(0.0, float(value))
    if isinstance(value, str):
        try:
            return max(0.0, float(value.strip()))
        except ValueError:
            return default
    return default


def _is_excluded_attribute(value: object) -> bool:
    if value is True:
        return True
    return isinstance(value, str) and value.strip().casefold() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _band_post_title(body_text: object) -> str:
    """Return the first non-empty body line without collapsing the whole post."""
    for line in str(body_text or "").splitlines():
        title = " ".join(line.split()).strip()
        if title:
            return title
    return ""


_BAND_SALE_STATUSES = {"낙찰 확정", "입찰 후보"}
_BAND_UNKNOWN_DATE = "날짜 미상"


def _band_row_is_sale(row: Mapping[str, Any]) -> bool:
    """Return whether a Band row counts as a sale for daily settlement."""
    if str(row.get("status_label") or "") in _BAND_SALE_STATUSES:
        return True
    sold = row.get("is_sold")
    if isinstance(sold, str):
        return sold.strip().casefold() in {"1", "true", "yes", "on"}
    return sold is True or sold == 1


def _band_row_date(row: Mapping[str, Any]) -> str:
    posted_at = str(row.get("posted_at") or "").strip()
    return posted_at[:10] if posted_at else _BAND_UNKNOWN_DATE


def _safe_krw(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def summarize_band_sales_by_date(
    rows: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Aggregate sold Bid/Band rows by posting date, newest first.

    Only ``낙찰 확정``/``입찰 후보`` (or explicitly sold) rows participate.
    Running posts stay out of every count and amount.  The daily amount uses
    the detected sale price first and falls back to the post list price.
    """
    groups: dict[str, dict[str, Any]] = {}
    for row in rows:
        if not isinstance(row, Mapping) or not _band_row_is_sale(row):
            continue
        date_key = _band_row_date(row)
        group = groups.setdefault(
            date_key,
            {
                "date": date_key,
                "sold_count": 0,
                "confirmed_count": 0,
                "bid_candidate_count": 0,
                "total_amount_krw": 0,
                "items": [],
            },
        )
        status = str(row.get("status_label") or "")
        amount = _safe_krw(row.get("sold_price_krw"))
        if amount <= 0:
            amount = _safe_krw(row.get("list_price_krw"))
        group["sold_count"] += 1
        if status == "낙찰 확정":
            group["confirmed_count"] += 1
        elif status == "입찰 후보":
            group["bid_candidate_count"] += 1
        group["total_amount_krw"] += amount
        title = str(row.get("title") or "").strip() or "제목 미상"
        size = str(row.get("size") or "").strip()
        label = f"[{size}] {title}" if size else title
        group["items"].append(f"{label} ({amount:,}원)")

    known_dates = sorted(
        (key for key in groups if key != _BAND_UNKNOWN_DATE),
        reverse=True,
    )
    ordered_keys = [
        *known_dates,
        *([_BAND_UNKNOWN_DATE] if _BAND_UNKNOWN_DATE in groups else []),
    ]
    dates: list[dict[str, Any]] = []
    for date_key in ordered_keys:
        group = groups[date_key]
        dates.append(
            {
                "date": date_key,
                "sold_count": int(group["sold_count"]),
                "confirmed_count": int(group["confirmed_count"]),
                "bid_candidate_count": int(group["bid_candidate_count"]),
                "total_amount_krw": int(group["total_amount_krw"]),
                "items_summary": ", ".join(group["items"]),
            }
        )
    return {
        "dates": dates,
        "total_sold_count": sum(item["sold_count"] for item in dates),
        "total_confirmed_count": sum(
            item["confirmed_count"] for item in dates
        ),
        "total_bid_candidate_count": sum(
            item["bid_candidate_count"] for item in dates
        ),
        "total_amount_krw": sum(item["total_amount_krw"] for item in dates),
        "days": len(dates),
    }


def _bunjang_title_with_same_day_tag(title: str) -> str:
    """Add the delivery tag while preserving Bunjang's 40-character limit."""
    tagged = title if title.startswith(SAME_DAY_TAG) else f"{SAME_DAY_TAG} {title}".strip()
    if len(tagged) <= _BUNJANG_TITLE_LIMIT:
        return tagged

    prefix = f"{SAME_DAY_TAG} "
    remainder = (
        tagged[len(prefix) :]
        if tagged.startswith(prefix)
        else tagged[len(SAME_DAY_TAG) :].lstrip()
    )
    available = max(0, _BUNJANG_TITLE_LIMIT - len(prefix))
    trimmed = remainder[:available].rstrip()
    if len(remainder) > available and " " in trimmed:
        trimmed = trimmed.rsplit(" ", 1)[0]
    return f"{prefix}{trimmed}"[:_BUNJANG_TITLE_LIMIT].rstrip()


def _snap_minute_to_ten(value: object, default: int = 0) -> int:
    try:
        minute = int(value)
    except (TypeError, ValueError):
        minute = default
    minute = max(0, min(59, minute))
    return (minute // 10) * 10


def _snap_interval_to_ten(value: object, default: int = 10) -> int:
    try:
        interval = int(value)
    except (TypeError, ValueError):
        interval = default
    return max(10, (max(10, interval) // 10) * 10)


def _earliest_band_schedule(
    now_kst: datetime, *, hour: int, minute: int
) -> datetime:
    """Mirror shell ``earliest_schedule``: today if now <= slot - 40 minutes."""
    now_kst = now_kst.astimezone(KST)
    target_hour = max(0, min(23, int(hour)))
    target_minute = _snap_minute_to_ten(minute)
    target_time = time(hour=target_hour, minute=target_minute)
    candidate = datetime.combine(now_kst.date(), target_time, KST)
    while now_kst > candidate - timedelta(minutes=40):
        candidate += timedelta(days=1)
    return candidate


@dataclass(frozen=True, slots=True)
class CashflowPolicy:
    """Operator-tunable liquidation policy with loss-prevention defaults."""

    target_cash_krw: int = 400_000
    min_margin_krw: int = 5_000
    bunjang_fee_rate: float = 0.06
    band_auction_ratio: float = 0.85
    cutoff_date_kst: str | None = None
    exclude_new_sourcing: bool = True
    band_daily_limit: int = 60
    band_per_account_limit: int = 30
    band_accounts: tuple[str, ...] = ("default", "slot2")
    band_start_hour_kst: int = 10
    band_start_minute_kst: int = 0
    band_interval_minutes: int = 10
    allow_below_floor: bool = False
    band_max_bunjang_price_for_mainstream_krw: int = 45_000
    band_min_price_krw: int = 3_000
    band_max_price_krw: int = 20_000
    cost_per_kg_krw: int = 5_000


@dataclass(frozen=True, slots=True)
class CashflowCandidate:
    """One existing SKU with its recommended liquidation prices."""

    sku_id: str
    pid: str
    title: str
    brand: str
    category: str
    size: str
    market_tier: str
    season_status: str
    sourced_at: str
    registered_at: str | None
    views: int
    likes: int
    daily_views: float
    age_days: int
    sourcing_cost_krw: int
    cost_known: bool
    estimated_weight_kg: float
    effective_cost_krw: int
    current_price_krw: int
    applied_bunjang_discount_pct: int
    applied_band_discount_pct: int
    bunjang_floor_krw: int
    band_floor_krw: int
    recommended_bunjang_price_krw: int | None
    recommended_band_price_krw: int | None
    recommended_auction_start_krw: int | None
    expected_band_profit_krw: int | None
    expected_bunjang_profit_krw: int | None
    liquidity_score: int
    has_backup_price: bool
    band_eligible: bool = True
    bunjang_eligible: bool = True
    band_ineligible_reason: str = ""
    ai_price_rationale: str = ""
    active_channels: tuple[str, ...] = ()
    urgent_round: int = 0
    unsold_urgent_days: int = 0
    band_rationale: str = ""
    band_exposure_count: int = 0
    band_rotation_status: str = "신규 대기"


class CashflowService:
    """Deterministic liquidation calculations and ledger mutations."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self._clock = clock or kst_now
        self._band_learned_pricer: Any | None = None

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=KST)
        return now.astimezone(KST)

    def _get_band_learned_pricer(self) -> Any | None:
        if self._band_learned_pricer is None:
            try:
                from nnos.intelligence.band_market_learner import BandLearnedPricer

                self._band_learned_pricer = BandLearnedPricer(self.db, clock=self._clock)
            except Exception:
                return None
        return self._band_learned_pricer

    @staticmethod
    def _resolved_cutoff(policy: CashflowPolicy, now: datetime) -> str | None:
        if not policy.exclude_new_sourcing:
            return None
        return _date_prefix(policy.cutoff_date_kst) or now.date().isoformat()

    def _load_skus(self) -> list[Sku]:
        placeholders = ", ".join("?" for _ in _NON_TERMINAL_STATES)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM skus WHERE state IN ({placeholders}) ORDER BY sku_id;",
                tuple(state.value for state in _NON_TERMINAL_STATES),
            ).fetchall()
        return [row_to_sku(row) for row in rows]

    def _active_channels_for(
        self, sku_ids: Sequence[str]
    ) -> dict[str, tuple[str, ...]]:
        if not sku_ids:
            return {}
        statuses = tuple(status.value for status in _ACTIVE_CHANNEL_STATUSES)
        channel_placeholders = ", ".join("?" for _ in statuses)
        result: dict[str, set[str]] = {}
        batch_size = 400
        with self.db.read_connection() as conn:
            for offset in range(0, len(sku_ids), batch_size):
                batch = tuple(sku_ids[offset : offset + batch_size])
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT sku_id, channel_code
                    FROM channel_listings
                    WHERE sku_id IN ({placeholders})
                      AND listing_status IN ({channel_placeholders});
                    """,
                    (*batch, *statuses),
                ).fetchall()
                for row in rows:
                    result.setdefault(str(row["sku_id"]), set()).add(
                        str(row["channel_code"])
                    )
        return {
            sku_id: tuple(
                sorted(channels, key=lambda code: (_CHANNEL_ORDER.get(code, 99), code))
            )
            for sku_id, channels in result.items()
        }

    def _band_channeled_sku_ids(self, sku_ids: Sequence[str]) -> set[str]:
        if not sku_ids:
            return set()
        placeholders = ", ".join("?" for _ in sku_ids)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT sku_id FROM channel_listings
                WHERE sku_id IN ({placeholders})
                  AND channel_code = ?
                  AND (
                      listing_status = ?
                      OR (
                          listing_status = ?
                          AND remote_listing_id IS NOT NULL
                          AND TRIM(remote_listing_id) != ''
                      )
                  );
                """,
                (
                    *sku_ids,
                    ChannelCode.BAND.value,
                    ListingStatus.ACTIVE.value,
                    ListingStatus.RESERVED.value,
                ),
            ).fetchall()
        return {str(row["sku_id"]) for row in rows}

    def _reserved_slots_on(self, kst_date: str) -> int:
        """Count Band reservations already queued for one KST start date."""
        statuses = tuple(status.value for status in _BAND_CHANNELED_STATUSES)
        status_placeholders = ", ".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT channel_payload_json FROM channel_listings
                WHERE channel_code = ?
                  AND listing_status IN ({status_placeholders});
                """,
                (ChannelCode.BAND.value, *statuses),
            ).fetchall()
        count = 0
        for row in rows:
            payload = row["channel_payload_json"]
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    continue
            if not isinstance(payload, Mapping):
                continue
            scheduled = str(payload.get("scheduled_for_kst") or "")
            if scheduled[:10] == kst_date:
                count += 1
        return count

    @staticmethod
    def _is_winter_candidate(candidate: CashflowCandidate) -> bool:
        text = f"{candidate.category} {candidate.title}".casefold()
        return any(token in text for token in _WINTER_TOKENS) or (
            candidate.season_status == "PEAK"
        )

    @staticmethod
    def _preset_matches(candidate: CashflowCandidate, preset: str) -> bool:
        key = str(preset or "ALL_EXISTING").strip().upper()
        if key == "WINTER":
            return CashflowService._is_winter_candidate(candidate)
        if key == "HIGH_MAIN":
            return candidate.market_tier in {"HIGH_END", "MAINSTREAM"}
        if key == "LOW_BUNDLE":
            return (
                candidate.market_tier == "NON_MAINSTREAM"
                and 10_000 <= candidate.current_price_krw <= 28_000
            )
        return True

    def _build_candidate(
        self,
        sku: Sku,
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        learned_pricer: Any | None = None,
        active_channels: tuple[str, ...] = (),
    ) -> CashflowCandidate | None:
        attributes = sku.attributes
        state_value = attributes.get("cashflow_bunjang_state")
        urgent_state = state_value if isinstance(state_value, Mapping) else {}
        today_kst = now.date().isoformat()
        first_applied_date = _date_prefix(urgent_state.get("first_applied_date"))
        last_applied_date = _date_prefix(urgent_state.get("last_applied_date"))
        unsold_urgent_days = 0
        if first_applied_date:
            try:
                first_date = datetime.strptime(first_applied_date, "%Y-%m-%d").date()
                unsold_urgent_days = max(0, (now.date() - first_date).days)
            except ValueError:
                unsold_urgent_days = 0
        urgent_round = _attribute_int(urgent_state, "rounds")
        last_applied_price = _attribute_int(
            urgent_state, "last_applied_price_krw"
        ) or None
        if _is_excluded_attribute(attributes.get("cashflow_excluded")):
            return None
        reference_date = _sku_reference_date(sku)
        if cutoff and reference_date and reference_date > cutoff:
            return None

        cashflow_backup = attributes.get("cashflow_backup")
        backup_price = (
            cashflow_backup.get("base_list_price_krw")
            if isinstance(cashflow_backup, Mapping)
            else None
        )
        if (
            isinstance(backup_price, int)
            and not isinstance(backup_price, bool)
            and backup_price > 0
        ):
            current_price = backup_price
        else:
            current_price = (
                sku.base_list_price_krw
                if sku.base_list_price_krw > 0
                else max(0, sku.band_list_price_krw)
            )
        cost = max(0, int(sku.sourcing_cost_krw))
        cost_known = cost > 0
        min_margin = int(policy.min_margin_krw)

        registered_at = attributes.get("bunjang_registered_at")
        registered = (
            str(registered_at).strip()
            if isinstance(registered_at, (str, int, float))
            and str(registered_at).strip()
            else sku.first_listed_at
        )
        sourced_at = sku.sourced_at or ""
        age_dates = [
            value
            for value in (
                _date_prefix(sku.sourced_at),
                _date_prefix(sku.first_listed_at),
                _date_prefix(registered_at),
            )
            if value
        ]
        age_anchor = min(age_dates) if age_dates else None
        if age_anchor:
            try:
                anchor_date = datetime.strptime(age_anchor, "%Y-%m-%d").date()
                age_days = max(0, (now.date() - anchor_date).days)
            except ValueError:
                age_days = 0
        else:
            age_days = 0

        views = _attribute_int(attributes, "bunjang_views")
        likes = _attribute_int(attributes, "bunjang_likes")
        daily_views = _attribute_float(attributes, "bunjang_daily_views")
        if daily_views <= 0:
            daily_views = _attribute_float(attributes, "daily_views")
        if daily_views <= 0 and views > 0:
            daily_views = views / max(1, age_days)

        garment_season = attributes.get("garment_season")
        stored_season = str(attributes.get("season_status") or "").strip().upper()
        season_status = (
            stored_season
            if stored_season in {"PEAK", "SHOULDER", "OFF_SEASON"}
            else season_status_for_month(garment_season, now.month)
        )
        winter_text = f"{sku.category} {sku.title}".casefold()
        winter = any(token in winter_text for token in _WINTER_TOKENS)
        tier = _normalize_tier(attributes.get("market_tier"))

        estimated_weight = _estimate_garment_weight_kg(sku.category, sku.title)
        effective_cost = (
            cost
            if cost_known
            else int(round(estimated_weight * int(policy.cost_per_kg_krw)))
        )
        fee_bp = _fee_basis_points(policy.bunjang_fee_rate)
        fee_denominator = max(1, 10_000 - fee_bp)
        floor_gross = (effective_cost + min_margin) * 10_000
        bunjang_floor = max(
            8_000,
            _ceil_1000((floor_gross + fee_denominator - 1) // fee_denominator),
        )
        band_gender = _resolve_band_gender(sku)
        band_padding = _is_band_padding(sku)
        band_floor, _band_start, band_ceiling = _band_price_bounds(
            band_gender, band_padding
        )
        band_eligible, band_ineligible_reason = _band_eligibility(
            tier, current_price, age_days, band_padding
        )
        bunjang_listing = ChannelCode.BUNJANG.value in active_channels
        bunjang_pid = str(attributes.get("bunjang_pid") or "").strip()
        declared_target = str(
            attributes.get("cashflow_channel")
            or attributes.get("channel_target")
            or attributes.get("channel_mode")
            or ""
        ).strip().upper().replace("-", "_").replace(" ", "_")
        band_only = bool(
            attributes.get("band_only") is True
            or declared_target in {"BAND", "BAND_ONLY", "밴드", "밴드만"}
        )
        explicit_bunjang_eligible = attributes.get("bunjang_eligible")
        if bunjang_pid or bunjang_listing or not band_eligible:
            bunjang_eligible = True
        elif isinstance(explicit_bunjang_eligible, bool):
            bunjang_eligible = explicit_bunjang_eligible
        else:
            bunjang_eligible = not band_only

        if bunjang_eligible:
            recommended_bunjang, ai_price_rationale = _compute_ai_optimal_price_krw(
                attributes=attributes,
                current_price=current_price,
                tier=tier,
                age_days=age_days,
                views=views,
                likes=likes,
                season_status=season_status,
                bunjang_floor=bunjang_floor,
                effective_cost_krw=effective_cost,
                estimated_weight_kg=estimated_weight,
                policy=policy,
                unsold_urgent_days=unsold_urgent_days,
                today_kst=today_kst,
                last_applied_date=last_applied_date,
                last_applied_price_krw=last_applied_price,
            )
            bunjang_pct = (
                max(
                    0,
                    min(
                        100,
                        int(
                            round(
                                (current_price - recommended_bunjang)
                                * 100
                                / current_price
                            )
                        ),
                    ),
                )
                if current_price > 0
                else 0
            )
        else:
            recommended_bunjang = None
            bunjang_pct = 0
            ai_price_rationale = "밴드 전용 · 번개 대상 아님"

        if band_eligible:
            recommended_band = _compute_band_price_krw(
                sku,
                tier,
                current_price,
                band_floor,
                policy,
                age_days=age_days,
                views=views,
                likes=likes,
                learned_pricer=learned_pricer,
            )
            band_rationale = (
                "패딩·코트 고정가 · 10,000원"
                if _is_band_padding_or_coat(sku)
                else "일반 의류 고정가 · 5,000원"
            )
        else:
            recommended_band = None
            band_rationale = ""
        auction_bp = max(
            0, min(10_000, int(round(float(policy.band_auction_ratio) * 10_000)))
        )
        if recommended_band is not None:
            auction_raw = _round_ratio_krw(recommended_band, auction_bp, 10_000)
            recommended_auction = _snap_band_trade_price(
                auction_raw,
                min_krw=band_floor,
                max_krw=band_ceiling,
            )
        else:
            recommended_auction = None
        band_pct = (
            max(
                0,
                min(
                    90,
                    int(
                        round(
                            (current_price - recommended_band)
                            * 100
                            / current_price
                        )
                    ),
                ),
            )
            if current_price > 0 and recommended_band is not None
            else 0
        )

        expected_band_profit = (
            recommended_band - effective_cost
            if recommended_band is not None
            else None
        )
        expected_bunjang_profit = (
            _round_ratio_krw(recommended_bunjang, 10_000 - fee_bp, 10_000)
            - effective_cost
            if recommended_bunjang is not None
            else None
        )

        views_score = min(30, views // 10)
        daily_score = min(10, int(daily_views * 2))
        likes_score = min(15, likes)
        if season_status == "PEAK" or winter:
            season_score = 25
        elif season_status == "SHOULDER":
            season_score = 12
        else:
            season_score = 4
        tier_score = {"HIGH_END": 12, "MAINSTREAM": 8}.get(tier, 4)
        if current_price >= 50_000:
            price_score = 8
        elif current_price >= 30_000:
            price_score = 6
        elif current_price >= 15_000:
            price_score = 4
        else:
            price_score = 2
        liquidity_score = min(
            100,
            views_score
            + daily_score
            + likes_score
            + season_score
            + min(20, tier_score + price_score),
        )

        backup = attributes.get("cashflow_backup")
        return CashflowCandidate(
            sku_id=sku.sku_id,
            pid=str(attributes.get("bunjang_pid") or sku.sku_code),
            title=sku.title,
            brand=sku.brand,
            category=sku.category,
            size=sku.size,
            market_tier=tier,
            season_status=season_status,
            sourced_at=sourced_at,
            registered_at=registered,
            views=views,
            likes=likes,
            daily_views=daily_views,
            age_days=age_days,
            sourcing_cost_krw=cost,
            cost_known=cost_known,
            estimated_weight_kg=estimated_weight,
            effective_cost_krw=effective_cost,
            current_price_krw=current_price,
            applied_bunjang_discount_pct=bunjang_pct,
            applied_band_discount_pct=band_pct,
            bunjang_floor_krw=bunjang_floor,
            band_floor_krw=band_floor,
            recommended_bunjang_price_krw=recommended_bunjang,
            recommended_band_price_krw=recommended_band,
            recommended_auction_start_krw=recommended_auction,
            expected_band_profit_krw=expected_band_profit,
            expected_bunjang_profit_krw=expected_bunjang_profit,
            liquidity_score=liquidity_score,
            has_backup_price=isinstance(backup, Mapping) and bool(backup),
            band_eligible=band_eligible,
            bunjang_eligible=bunjang_eligible,
            band_ineligible_reason=band_ineligible_reason,
            ai_price_rationale=ai_price_rationale,
            active_channels=active_channels,
            urgent_round=urgent_round,
            unsold_urgent_days=unsold_urgent_days,
            band_rationale=band_rationale,
        )

    def list_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
        limit: int = 500,
    ) -> list[CashflowCandidate]:
        """List existing inventory only, excluding new sourcing at the cutoff."""
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        learned_pricer = self._get_band_learned_pricer()
        skus = self._load_skus()
        prepare = getattr(learned_pricer, "prepare", None)
        if callable(prepare):
            try:
                prepare(skus, days=60)
            except Exception:
                # BAND learning is advisory; keep liquidation listing available.
                pass
        candidates: list[CashflowCandidate] = []
        channels = self._active_channels_for([sku.sku_id for sku in skus])
        for sku in skus:
            candidate = self._build_candidate(
                sku,
                active_policy,
                now,
                cutoff,
                learned_pricer=learned_pricer,
                active_channels=channels.get(sku.sku_id, ()),
            )
            if candidate is None:
                continue
            if not self._preset_matches(candidate, preset):
                continue
            candidates.append(candidate)
        candidates.sort(
            key=lambda item: (-item.liquidity_score, -item.age_days, item.sku_id)
        )
        if str(preset or "").strip().upper() == "TOP20":
            candidates = candidates[:20]
        if limit > 0:
            candidates = candidates[:limit]
        return candidates

    def list_band_rotation_pool(
        self,
        policy: CashflowPolicy | None = None,
        *,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        """List all active Plan-B Band candidates in rotation priority order."""
        active_policy = replace(
            policy or CashflowPolicy(),
            cutoff_date_kst=None,
            exclude_new_sourcing=False,
        )
        now = now_kst or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        skus = self._load_skus()
        channels = self._active_channels_for([sku.sku_id for sku in skus])
        learned_pricer = self._get_band_learned_pricer()
        prepare = getattr(learned_pricer, "prepare", None)
        if callable(prepare):
            try:
                prepare(skus, days=60)
            except Exception:
                pass

        rotations = BandRotationRepository(self.db)
        listings = ListingRepository(self.db)
        pool: list[CashflowCandidate] = []
        posted_at_by_sku: dict[str, str] = {}
        for sku in skus:
            if not str(sku.title or "").strip():
                continue
            if int(sku.base_list_price_krw or 0) <= 0:
                continue
            candidate = self._build_candidate(
                sku,
                active_policy,
                now,
                None,
                learned_pricer=learned_pricer,
                active_channels=channels.get(sku.sku_id, ()),
            )
            if candidate is None or not candidate.band_eligible:
                continue
            rotation = rotations.get_rotation(sku.sku_id)
            exposure_count = rotation.exposure_count if rotation is not None else 0
            last_posted_at = rotation.last_posted_at if rotation is not None else None
            posted_at_by_sku[sku.sku_id] = (
                last_posted_at or "" if exposure_count > 0 else ""
            )
            pending_reservation = any(
                listing.channel_code is ChannelCode.BAND
                and listing.listing_status
                in {ListingStatus.RESERVED, ListingStatus.ACTIVE}
                and bool(str(listing.remote_listing_id or "").strip())
                for listing in listings.list_for_sku(sku.sku_id)
            )
            rotation_status = (
                "예약중"
                if pending_reservation
                else (
                    "신규 대기"
                    if exposure_count == 0
                    else f"{exposure_count}회 노출 · 재순환"
                )
            )
            pool.append(
                replace(
                    candidate,
                    band_exposure_count=exposure_count,
                    band_rotation_status=rotation_status,
                )
            )

        pool.sort(
            key=lambda item: (
                item.band_rotation_status == "예약중",
                item.band_exposure_count > 0,
                item.band_exposure_count,
                posted_at_by_sku.get(item.sku_id, ""),
                -item.liquidity_score,
                item.sku_id,
            )
        )
        return pool

    def update_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        if isinstance(cost_krw, bool) or not isinstance(cost_krw, int):
            raise TypeError("sourcing cost must be an integer KRW")
        if cost_krw < 0:
            raise ValueError("sourcing cost must be >= 0")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            sourcing_cost_krw=cost_krw,
        )

    @staticmethod
    def _emit_progress(
        callback: Callable[[int, int, str], None] | None,
        current: int,
        total: int,
        label: str,
    ) -> None:
        if callback is None:
            return
        try:
            callback(current, total, label)
        except Exception:
            return

    @staticmethod
    def _signal_identity(signal: Any) -> tuple[str, str, str]:
        metadata = getattr(signal, "raw_metadata", {})
        if not isinstance(metadata, Mapping):
            metadata = {}
        return (
            normalize_exact_match_title(metadata.get("title") or ""),
            normalize_exact_match_title(metadata.get("brand") or ""),
            normalize_exact_match_title(metadata.get("size") or ""),
        )

    def _match_band_sold_signal(
        self,
        signal: Any,
        *,
        listings: ListingRepository,
        skus: SkuRepository,
        sku_title_index: dict[str, list[Sku]],
    ) -> tuple[Sku, Any] | None:
        listing = listings.find_by_remote_listing(
            channel_code=ChannelCode.BAND,
            account_id=str(getattr(signal, "account_id", "") or ""),
            remote_listing_id=str(getattr(signal, "remote_listing_id", "") or ""),
        )
        sku: Sku | None = None
        signal_sku_id = str(getattr(signal, "sku_id", "") or "").strip()
        if signal_sku_id:
            sku = skus.get_sku(signal_sku_id)
        if sku is None:
            signal_sku_code = str(getattr(signal, "sku_code", "") or "").strip()
            if signal_sku_code:
                sku = skus.get_by_sku_code(signal_sku_code)
        if sku is None and listing is not None:
            sku = skus.get_sku(listing.sku_id)
        if sku is None:
            title, brand, size = self._signal_identity(signal)
            if title:
                candidates = sku_title_index.get(title, [])
                if brand or size:
                    candidates = [
                        item
                        for item in candidates
                        if (not brand or normalize_exact_match_title(item.brand) == brand)
                        and (not size or normalize_exact_match_title(item.size) == size)
                    ]
                if len(candidates) == 1:
                    sku = candidates[0]
        if sku is None:
            return None

        band_listing = listing
        if band_listing is None:
            rows = [
                item
                for item in listings.list_for_sku(sku.sku_id)
                if item.channel_code == ChannelCode.BAND
            ]
            band_listing = next(
                (
                    item
                    for item in rows
                    if item.account_id == str(getattr(signal, "account_id", ""))
                ),
                rows[0] if rows else None,
            )
        return sku, band_listing

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only the two owned BAND feeds, mark OS sales, and hide linked Bunjang stock."""
        registry = getattr(self, "channel_registry", None)
        discovered_band_adapters = (
            list(band_adapters)
            if band_adapters is not None
            else (
                list(registry.list_by_channel(ChannelCode.BAND))
                if registry is not None
                else []
            )
        )
        account_adapters: dict[str, Any] = {}
        for adapter in discovered_band_adapters:
            account_id = str(getattr(adapter, "account_id", "") or "")
            if account_id in {"default", "slot2"}:
                account_adapters.setdefault(account_id, adapter)
        resolved_band_adapters = [
            account_adapters[account_id]
            for account_id in ("default", "slot2")
            if account_id in account_adapters
        ]

        listings = ListingRepository(self.db)
        skus = SkuRepository(self.db)
        signals: list[Any] = []
        sync_failures: list[dict[str, str]] = [
            {"account_id": account_id, "error": "밴드 계정 어댑터를 찾을 수 없습니다."}
            for account_id in ("default", "slot2")
            if account_id not in account_adapters
        ]
        for index, adapter in enumerate(resolved_band_adapters, start=1):
            account_id = str(getattr(adapter, "account_id", "") or "")
            targets = listings.list_sync_targets(
                channel_code=ChannelCode.BAND,
                account_id=account_id,
                statuses=frozenset(
                    {ListingStatus.ACTIVE, ListingStatus.RESERVED}
                ),
            )
            try:
                account_signals = adapter.sync_sold(targets)
            except Exception as exc:
                sync_failures.append(
                    {
                        "account_id": account_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
            else:
                signals.extend(
                    signal
                    for signal in account_signals or ()
                    if str(getattr(signal, "account_id", "") or "") == account_id
                )
            self._emit_progress(
                progress_callback,
                index,
                len(resolved_band_adapters),
                f"{account_id} 밴드 판매완료 스캔",
            )

        sku_title_index: dict[str, list[Sku]] = {}
        for sku in self._load_skus():
            title = normalize_exact_match_title(sku.title)
            if title:
                sku_title_index.setdefault(title, []).append(sku)

        now_iso = self._now().isoformat(timespec="seconds")
        os_marked_sold: list[str] = []
        matched_sku_ids: list[str] = []
        unmatched: list[dict[str, Any]] = []
        pending_review: list[dict[str, Any]] = []
        for signal in signals:
            match = self._match_band_sold_signal(
                signal,
                listings=listings,
                skus=skus,
                sku_title_index=sku_title_index,
            )
            if match is None:
                unmatched.append(
                    {
                        "account_id": str(getattr(signal, "account_id", "") or ""),
                        "remote_listing_id": str(
                            getattr(signal, "remote_listing_id", "") or ""
                        ),
                        "reason": "OS 재고 매칭 실패",
                    }
                )
                continue
            sku, band_listing = match
            confidence = str(getattr(signal, "confidence", "") or "").upper()
            post_key = str(getattr(signal, "post_key", "") or "").strip()
            exact_post_match = bool(
                band_listing is not None
                and str(getattr(band_listing, "remote_listing_id", "") or "")
                == str(getattr(signal, "remote_listing_id", "") or "")
            ) or bool(
                post_key
                and post_key == str(getattr(signal, "remote_listing_id", "") or "")
            )
            if auto_mode and confidence != "HIGH" and not exact_post_match:
                pending_review.append({
                    "sku_id": sku.sku_id,
                    "account_id": str(getattr(signal, "account_id", "") or ""),
                    "remote_listing_id": str(getattr(signal, "remote_listing_id", "") or ""),
                    "reason": "자동 처리 신뢰도 부족 · 수동 확인 필요",
                })
                continue
            matched_sku_ids.append(sku.sku_id)
            final_price = int(
                getattr(signal, "final_sold_price_krw", 0)
                or sku.band_list_price_krw
                or 0
            )
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}:
                skus.update_sku(
                    sku.sku_id,
                    expected_lock_version=sku.lock_version,
                    state=SkuState.SOLD,
                    sold_channel=ChannelCode.BAND,
                    sold_account_id=str(
                        getattr(signal, "account_id", "") or "default"
                    ),
                    sold_reference_url=getattr(signal, "remote_url", None),
                    final_sold_price=final_price,
                    sold_at=now_iso,
                )
                os_marked_sold.append(sku.sku_id)
            if band_listing is not None and (
                band_listing.listing_status != ListingStatus.SOLD_HERE
            ):
                try:
                    listings.transition_listing(
                        band_listing.listing_id,
                        ListingStatus.SOLD_HERE,
                        expected_from=band_listing.listing_status,
                        now=now_iso,
                    )
                except Exception:
                    try:
                        listings.update_listing(
                            band_listing.listing_id,
                            error_detail="밴드 판매완료 반영 확인 필요",
                            now=now_iso,
                        )
                    except Exception:
                        pass

        matched_sku_ids = list(dict.fromkeys(matched_sku_ids))
        hide = hide_callback or getattr(self, "set_bunjang_hidden_batch", None)
        if matched_sku_ids and callable(hide):
            hide_result = hide(matched_sku_ids, hidden=True)
            bunjang_hidden = list(hide_result.get("changed_sku_ids", ()))
            bunjang_hide_failed = list(hide_result.get("failed", ()))
        else:
            bunjang_hidden = []
            bunjang_hide_failed = (
                [{"sku_id": sku_id, "error": "번개장터 숨김 서비스가 연결되지 않았습니다."}
                 for sku_id in matched_sku_ids]
                if matched_sku_ids else []
            )
        self._emit_progress(
            progress_callback,
            len(os_marked_sold),
            len(matched_sku_ids),
            "밴드 판매완료 반영 · 번개 숨김",
        )
        result: dict[str, Any] = {
            "band_sold_detected": len(signals),
            "os_marked_sold": list(dict.fromkeys(os_marked_sold)),
            "bunjang_hidden": bunjang_hidden,
            "bunjang_hide_failed": bunjang_hide_failed,
            "unmatched_signals": unmatched,
            "pending_review": pending_review,
        }
        if sync_failures:
            result["band_sync_failed"] = sync_failures
        return result

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        bunjang_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated compatibility alias; this path only hides, never deletes."""
        del bunjang_adapters
        return self.reconcile_band_sales_and_hide_bunjang(
            band_adapters=band_adapters,
            hide_callback=hide_callback,
            progress_callback=progress_callback,
        )

    @staticmethod
    def _coerce_candidates(
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        service: CashflowService,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        resolved: list[CashflowCandidate] = []
        unresolved: list[dict[str, str]] = []
        by_id: dict[str, CashflowCandidate] | None = None
        for item in items:
            if isinstance(item, CashflowCandidate):
                resolved.append(item)
                continue
            sku_id = (
                str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            if not sku_id:
                unresolved.append({"sku_id": "", "reason": "SKU 식별자가 없습니다."})
                continue
            if by_id is None:
                by_id = {
                    candidate.sku_id: candidate
                    for candidate in service.list_candidates(
                        "ALL_EXISTING", policy, limit=10_000
                    )
                }
            candidate = by_id.get(sku_id)
            if candidate is None:
                unresolved.append(
                    {"sku_id": sku_id, "reason": "기존 재고 대상이 아닙니다."}
                )
                continue
            resolved.append(candidate)
        del policy, now, cutoff
        return resolved, unresolved

    @staticmethod
    def _sku_is_excluded(sku: Sku, cutoff: str | None) -> bool:
        if _is_excluded_attribute(sku.attributes.get("cashflow_excluded")):
            return True
        reference = _sku_reference_date(sku)
        return bool(cutoff and reference and reference > cutoff)

    @staticmethod
    def _classify_candidates(
        candidates: Sequence[CashflowCandidate], cutoff: str | None
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        allowed: list[CashflowCandidate] = []
        blocked: list[dict[str, str]] = []
        for candidate in candidates:
            reference = _candidate_reference_date(candidate)
            if cutoff and reference and reference > cutoff:
                blocked.append(
                    {
                        "sku_id": candidate.sku_id,
                        "reason": "신규 사입 컷오프 이후 상품입니다.",
                    }
                )
                continue
            allowed.append(candidate)
        return allowed, blocked

    def resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        """Resolve SKU ids or mappings into current candidates without mutation."""
        active_policy = policy or CashflowPolicy()
        now = now_kst or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        return self._resolve_candidates(items, active_policy, now, cutoff)[0]

    def _resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        candidates, unresolved = self._coerce_candidates(
            items, policy, now, cutoff, service=self
        )
        allowed, blocked = self._classify_candidates(candidates, cutoff)
        return allowed, [*blocked, *unresolved]

    def apply_bunjang_urgent_prices(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        skus = SkuRepository(self.db)
        applied: list[str] = []
        blocked: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for candidate in candidates:
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if self._sku_is_excluded(sku, cutoff):
                    excluded.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                if not candidate.bunjang_eligible:
                    excluded.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "밴드 전용 상품 · 번개 대상 아님",
                        }
                    )
                    continue
                current_state = sku.attributes.get("cashflow_bunjang_state")
                if isinstance(current_state, Mapping):
                    refreshed = self._build_candidate(
                        sku,
                        active_policy,
                        now,
                        cutoff,
                        active_channels=candidate.active_channels,
                    )
                    if refreshed is not None and refreshed.bunjang_eligible:
                        candidate = refreshed
                price = candidate.recommended_bunjang_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "번개 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                if not allow_below_floor and price < candidate.bunjang_floor_krw:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": (
                                f"최저 방어가 {candidate.bunjang_floor_krw:,}원 미만"
                            ),
                            "price_krw": price,
                            "floor_krw": candidate.bunjang_floor_krw,
                        }
                    )
                    continue

                attributes = dict(sku.attributes)
                backup = attributes.get("cashflow_backup")
                if not isinstance(backup, Mapping):
                    attributes["cashflow_backup"] = {
                        "base_list_price_krw": sku.base_list_price_krw,
                        "title": sku.title,
                        "description": sku.description,
                        "saved_at": now.isoformat(timespec="seconds"),
                    }
                    backup = attributes["cashflow_backup"]
                base_title = backup.get("title")
                if not isinstance(base_title, str):
                    base_title = sku.title
                base_description = backup.get("description")
                if not isinstance(base_description, str):
                    base_description = sku.description
                title = (
                    _bunjang_title_with_same_day_tag(base_title)
                    if add_same_day_tag
                    else base_title
                )
                description = base_description
                if (
                    add_bundle_notice
                    and URGENT_SALE_NOTICE not in description
                ):
                    description = f"{URGENT_SALE_NOTICE}{description}"

                today_kst = now.date().isoformat()
                prior_state_value = attributes.get("cashflow_bunjang_state")
                prior_state = (
                    prior_state_value
                    if isinstance(prior_state_value, Mapping)
                    else {}
                )
                first_applied_date = (
                    _date_prefix(prior_state.get("first_applied_date"))
                    or today_kst
                )
                last_applied_date = _date_prefix(
                    prior_state.get("last_applied_date")
                )
                prior_rounds = _attribute_int(prior_state, "rounds")
                if last_applied_date == today_kst:
                    rounds = max(1, prior_rounds)
                elif last_applied_date and today_kst > last_applied_date:
                    rounds = max(1, prior_rounds) + 1
                else:
                    rounds = max(1, prior_rounds)
                attributes["cashflow_bunjang_state"] = {
                    "first_applied_date": first_applied_date,
                    "last_applied_date": today_kst,
                    "last_applied_price_krw": int(price),
                    "rounds": rounds,
                }

                price_changed = sku.base_list_price_krw != price
                title_changed = sku.title != title
                description_changed = sku.description != description
                dirty_raw = attributes.get("bunjang_dirty_fields", [])
                dirty_fields = (
                    [str(field) for field in dirty_raw]
                    if isinstance(dirty_raw, list)
                    else []
                )
                for field, changed in (
                    ("price", price_changed),
                    ("title", title_changed),
                    ("description", description_changed),
                ):
                    if changed and field not in dirty_fields:
                        dirty_fields.append(field)
                attributes["bunjang_dirty_fields"] = dirty_fields
                already_dirty = attributes.get("bunjang_sync_dirty") is True
                if price_changed or title_changed or description_changed or dirty_fields:
                    attributes["bunjang_sync_dirty"] = True
                elif already_dirty:
                    attributes["bunjang_sync_dirty"] = True

                updates: dict[str, object] = {"attributes": attributes}
                if price_changed:
                    updates["base_list_price_krw"] = price
                if title_changed:
                    updates["title"] = title
                if description_changed:
                    updates["description"] = description
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        **updates,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    applied.append(sku.sku_id)

        return {
            "applied_count": len(applied),
            "applied_sku_ids": applied,
            "blocked_count": len(blocked),
            "blocked": blocked,
            "failed_count": len(failed),
            "failed": failed,
            "excluded_count": len(excluded),
            "excluded": excluded,
        }

    def restore_bunjang_backup_prices(
        self, sku_ids: Sequence[str]
    ) -> dict[str, Any]:
        skus = SkuRepository(self.db)
        restored: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for sku_id in dict.fromkeys(str(item) for item in sku_ids if str(item)):
                sku = skus.get_sku(sku_id)
                if sku is None:
                    failed.append({"sku_id": sku_id, "error": "SKU를 찾을 수 없습니다."})
                    continue
                backup = sku.attributes.get("cashflow_backup")
                if not isinstance(backup, Mapping):
                    skipped.append(
                        {"sku_id": sku_id, "reason": "급매 백업이 없습니다."}
                    )
                    continue
                fields: dict[str, object] = {}
                dirty_fields: list[str] = []
                price = backup.get("base_list_price_krw")
                if (
                    isinstance(price, int)
                    and not isinstance(price, bool)
                    and price > 0
                ):
                    fields["base_list_price_krw"] = price
                    dirty_fields.append("price")
                title = backup.get("title")
                if isinstance(title, str):
                    fields["title"] = title
                    dirty_fields.append("title")
                description = backup.get("description")
                if isinstance(description, str):
                    fields["description"] = description
                    dirty_fields.append("description")
                if not fields:
                    skipped.append(
                        {"sku_id": sku_id, "reason": "복원할 백업 값이 없습니다."}
                    )
                    continue
                attributes = dict(sku.attributes)
                attributes.pop("cashflow_bunjang_state", None)
                attributes["bunjang_sync_dirty"] = True
                existing_raw = attributes.get("bunjang_dirty_fields", [])
                existing = (
                    [str(field) for field in existing_raw]
                    if isinstance(existing_raw, list)
                    else []
                )
                for field in dirty_fields:
                    if field not in existing:
                        existing.append(field)
                attributes["bunjang_dirty_fields"] = existing
                attributes["cashflow_restored_at"] = self._now().isoformat(
                    timespec="seconds"
                )
                fields["attributes"] = attributes
                try:
                    skus.update_sku(
                        sku_id,
                        expected_lock_version=sku.lock_version,
                        **fields,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    restored.append(sku_id)
        return {
            "restored_count": len(restored),
            "restored_sku_ids": restored,
            "skipped_count": len(skipped),
            "skipped": skipped,
            "failed_count": len(failed),
            "failed": failed,
        }

    @staticmethod
    def _band_copy_body(
        sku: Sku,
        *,
        band_price: int,
    ) -> str:
        return band_post_body(sku, band_price)

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
        direct_shell: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = (now_kst or self._now())
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        candidates = list(dict.fromkeys(candidates))
        if direct_shell:
            candidates = candidates[:60]
        else:
            candidates.sort(key=lambda item: (-item.liquidity_score, item.sku_id))
        skipped_ineligible = [
            {
                "sku_id": item.sku_id,
                "reason": item.band_ineligible_reason or "밴드 판매 대상 제외",
            }
            for item in candidates
            if not item.band_eligible
        ]
        candidates = [item for item in candidates if item.band_eligible]
        if not candidates:
            return {
                "queued_count": 0,
                "already_channeled": [],
                "blocked": excluded,
                "blocked_count": len(excluded),
                "failed": [],
                "failed_count": 0,
                "excluded_count": len(excluded),
                "skipped_ineligible": skipped_ineligible,
                "skipped_ineligible_count": len(skipped_ineligible),
                "days_span": 0,
                "round_capacity": 0,
                "band_interval_minutes": _snap_interval_to_ten(
                    active_policy.band_interval_minutes
                ),
                "first_scheduled_kst": None,
                "last_scheduled_kst": None,
                "queued": [],
            }

        accounts = tuple(
            account
            for account in active_policy.band_accounts
            if str(account).strip()
        ) or ("default",)
        if direct_shell:
            accounts = ("default", "slot2")
        if direct_shell:
            per_account = 30
            round_capacity = 60
        else:
            per_account = max(1, int(active_policy.band_per_account_limit))
            requested_round_limit = max(1, int(active_policy.band_daily_limit))
            round_capacity = min(
                requested_round_limit, per_account * len(accounts)
            )
        interval = _snap_interval_to_ten(active_policy.band_interval_minutes)
        base_start = _earliest_band_schedule(
            now,
            hour=active_policy.band_start_hour_kst,
            minute=active_policy.band_start_minute_kst,
        )
        already_channeled = sorted(
            self._band_channeled_sku_ids([item.sku_id for item in candidates])
        )
        already_set = set(already_channeled)
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = [dict(item) for item in excluded]
        failed: list[dict[str, str]] = []
        schedule_index = (
            0
            if direct_shell
            else self._reserved_slots_on(base_start.date().isoformat())
        )
        with self.db.write_transaction():
            for candidate_index, candidate in enumerate(candidates, start=1):
                self._emit_progress(
                    progress_callback,
                    candidate_index,
                    len(candidates),
                    "밴드 예약 가격·일정 계산",
                )
                if candidate.sku_id in already_set:
                    continue
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if self._sku_is_excluded(sku, cutoff):
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                price = candidate.recommended_band_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "밴드 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                band_floor = min(
                    candidate.band_floor_krw,
                    10_000 if _is_band_padding_or_coat(sku) else 5_000,
                )
                if not allow_below_floor and price < band_floor:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": f"밴드 최저 방어가 {band_floor:,}원 미만",
                            "price_krw": price,
                            "floor_krw": band_floor,
                        }
                    )
                    continue

                if direct_shell:
                    account_id = "default" if candidate_index <= 30 else "slot2"
                    scheduled = base_start
                else:
                    day_offset = schedule_index // round_capacity
                    slot_in_round = schedule_index % round_capacity
                    account_slot = slot_in_round // per_account
                    account_index = min(account_slot, len(accounts) - 1)
                    account_id = str(accounts[account_index])
                    # Queued reservations keep 10-minute slots and roll over
                    # after the requested account capacity is exhausted.
                    scheduled = base_start + timedelta(days=day_offset)
                body = self._band_copy_body(sku, band_price=price)
                scheduled_text = scheduled.isoformat(timespec="seconds")
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        band_list_price_krw=price,
                    )
                    payload: dict[str, Any] = {
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "title": sku.title,
                        "body": body,
                        "extra_payload": {
                            "cashflow_sale": True,
                            "cashflow_mode": str(mode or "SHELL").upper(),
                            "band_interval_minutes": interval,
                        },
                    }
                    unpublished_listing = None
                    if direct_shell:
                        unpublished_listing = next(
                            (
                                item
                                for item in listings.list_for_sku(sku.sku_id)
                                if item.channel_code is ChannelCode.BAND
                                and item.listing_status
                                in {ListingStatus.DRAFT, ListingStatus.RESERVED}
                                and not str(item.remote_listing_id or "").strip()
                            ),
                            None,
                        )
                    if unpublished_listing is not None:
                        listing = listings.update_listing(
                            unpublished_listing.listing_id,
                            account_id=account_id,
                            listed_price_krw=price,
                            remote_listing_id=None,
                            remote_url=None,
                            channel_payload=payload,
                        )
                    else:
                        listing = listings.create_listing(
                            sku_id=sku.sku_id,
                            channel_code=ChannelCode.BAND,
                            account_id=account_id,
                            listed_price_krw=price,
                            listing_status=(
                                ListingStatus.DRAFT
                                if direct_shell
                                else ListingStatus.RESERVED
                            ),
                            channel_payload=payload,
                        )
                    if not direct_shell:
                        outbox.enqueue(
                            idempotency_key=(
                                f"cashflow-band:{mode}:{sku.sku_id}:"
                                f"{scheduled_text[:10]}"
                            ),
                            job_type=OutboxJobType.PUBLISH,
                            sku_id=sku.sku_id,
                            listing_id=listing.listing_id,
                            channel_code=ChannelCode.BAND,
                            account_id=account_id,
                            payload=payload,
                            available_at=scheduled_text,
                            now=now.isoformat(timespec="seconds"),
                        )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                queued.append(
                    {
                        "sku_id": sku.sku_id,
                        "account_id": account_id,
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "listing_id": listing.listing_id,
                        "title": sku.title,
                        "body": body,
                        "mode": str(mode or "SHELL").upper(),
                    }
                )
                schedule_index += 1

        if queued:
            first_scheduled = queued[0]["scheduled_for_kst"]
            last_scheduled = max(item["scheduled_for_kst"] for item in queued)
            dates = {
                datetime.fromisoformat(item["scheduled_for_kst"]).date()
                for item in queued
            }
            days_span = (max(dates) - min(dates)).days + 1
        else:
            first_scheduled = None
            last_scheduled = None
            days_span = 0
        return {
            "queued_count": len(queued),
            "already_channeled": already_channeled,
            "blocked": blocked,
            "blocked_count": len(blocked),
            "failed": failed,
            "failed_count": len(failed),
            "excluded_count": len(excluded),
            "skipped_ineligible": skipped_ineligible,
            "skipped_ineligible_count": len(skipped_ineligible),
            "days_span": days_span,
            "round_capacity": round_capacity,
            "band_interval_minutes": interval,
            "first_scheduled_kst": first_scheduled,
            "last_scheduled_kst": last_scheduled,
            "queued": queued,
        }

    def enqueue_band_direct_reservations(
        self,
        sku_ids: Sequence[str],
        *,
        accounts: tuple[str, ...] = ("default", "slot2"),
        start_hour_kst: int = 10,
        start_minute_kst: int = 0,
        interval_minutes: int = 10,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Queue hand-selected SKUs for BAND without cashflow eligibility rules."""
        account_ids = tuple(dict.fromkeys(str(account).strip() for account in accounts))
        if not account_ids or any(
            account not in {"default", "slot2"} for account in account_ids
        ):
            raise ValueError("밴드 예약 계정은 default 또는 slot2여야 합니다.")
        if not 0 <= int(start_hour_kst) <= 23:
            raise ValueError("예약 시작 시각은 0~23시여야 합니다.")
        if not 0 <= int(start_minute_kst) <= 59:
            raise ValueError("예약 시작 분은 0~59분이어야 합니다.")

        ids = tuple(dict.fromkeys(str(sku_id).strip() for sku_id in sku_ids if str(sku_id).strip()))
        interval = _snap_interval_to_ten(interval_minutes)
        start_minute = _snap_minute_to_ten(start_minute_kst)
        now = self._now()
        base_start = _earliest_band_schedule(
            now, hour=int(start_hour_kst), minute=start_minute
        )
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        queued: list[dict[str, Any]] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        per_account_count = {account: 0 for account in account_ids}
        account_limit = 30

        for index, sku_id in enumerate(ids, start=1):
            self._emit_progress(
                progress_callback, index, len(ids), "밴드 단독 예약 대상 확인"
            )
            sku = skus.get_sku(sku_id)
            if sku is None:
                skipped.append({"sku_id": sku_id, "reason": "SKU를 찾을 수 없습니다."})
                continue
            if sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                skipped.append(
                    {"sku_id": sku_id, "reason": "판매 또는 폐기 완료 상품입니다."}
                )
                continue
            if sku.state not in {SkuState.ANALYZED, SkuState.LISTED, SkuState.ROTATING}:
                skipped.append(
                    {
                        "sku_id": sku_id,
                        "reason": f"예약할 수 없는 상품 상태입니다: {sku.state.value}",
                    }
                )
                continue
            if not sku.title.strip() or not clean_band_title(sku.title, sku.attributes):
                skipped.append({"sku_id": sku_id, "reason": "상품 제목이 비어 있습니다."})
                continue

            media = effective_media(skus.list_media(sku_id))
            photo_paths = []
            for item in media:
                if item.media_role.value == "STUDIO_VTON":
                    continue
                candidate_path = (
                    item.studio_path
                    if item.media_role.value == "STUDIO_SHADOW" and item.studio_path
                    else item.original_path
                )
                path = Path(candidate_path)
                if path.is_file() and path.suffix.casefold() in {
                    ".jpg", ".jpeg", ".png", ".webp"
                }:
                    photo_paths.append(str(path.resolve(strict=False)))
            photo_paths = list(dict.fromkeys(photo_paths))[:10]
            if not photo_paths:
                skipped.append({"sku_id": sku_id, "reason": "등록할 사진이 없습니다."})
                continue
            if len(photo_paths) < 3:
                skipped.append(
                    {
                        "sku_id": sku_id,
                        "reason": f"밴드 예약에는 사진 3~10장이 필요합니다 ({len(photo_paths)}장).",
                    }
                )
                continue

            price = (
                int(sku.band_list_price_krw)
                if int(sku.band_list_price_krw or 0) > 0
                else 10_000 if _is_band_padding_or_coat(sku) else 5_000
            )
            body = band_post_body(sku, price)
            account_id = next(
                (
                    account
                    for account in account_ids
                    if per_account_count[account] < account_limit
                ),
                "",
            )
            if not account_id:
                skipped.append(
                    {
                        "sku_id": sku_id,
                        "reason": "선택한 밴드 계정의 예약 한도(계정당 30건)를 초과했습니다.",
                    }
                )
                continue
            schedule_index = len(queued)
            scheduled = base_start + timedelta(minutes=schedule_index * interval)
            scheduled_text = scheduled.isoformat(timespec="seconds")
            payload: dict[str, Any] = {
                "price_krw": price,
                "scheduled_for_kst": scheduled_text,
                "title": body.splitlines()[0],
                "body": body,
                "media_paths": photo_paths,
                "extra_payload": {
                    "band_direct_reservation": True,
                    "band_interval_minutes": interval,
                },
            }
            try:
                with self.db.write_transaction():
                    current = skus.get_sku(sku_id)
                    if current is None:
                        raise ValueError("SKU를 찾을 수 없습니다.")
                    if current.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                        skipped.append(
                            {"sku_id": sku_id, "reason": "판매 또는 폐기 완료 상품입니다."}
                        )
                        continue
                    if current.state not in {
                        SkuState.ANALYZED,
                        SkuState.LISTED,
                        SkuState.ROTATING,
                    }:
                        skipped.append(
                            {
                                "sku_id": sku_id,
                                "reason": (
                                    "예약할 수 없는 상품 상태입니다: "
                                    f"{current.state.value}"
                                ),
                            }
                        )
                        continue
                    if any(
                        listing.channel_code is ChannelCode.BAND
                        and listing.listing_status
                        in {ListingStatus.ACTIVE, ListingStatus.RESERVED}
                        for listing in listings.list_for_sku(sku_id)
                    ):
                        skipped.append(
                            {"sku_id": sku_id, "reason": "이미 밴드에 예약 또는 게시된 상품입니다."}
                        )
                        continue
                    listing = listings.create_listing(
                        sku_id=sku_id,
                        channel_code=ChannelCode.BAND,
                        account_id=account_id,
                        listed_price_krw=price,
                        listing_status=ListingStatus.DRAFT,
                        channel_payload=payload,
                    )
                    fields: dict[str, Any] = {"band_list_price_krw": price}
                    if current.state is SkuState.ANALYZED:
                        fields["state"] = SkuState.LISTED
                    skus.update_sku(
                        sku_id,
                        expected_lock_version=current.lock_version,
                        **fields,
                    )
            except Exception as exc:
                failed.append(
                    {"sku_id": sku_id, "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            queued.append(
                {
                    "sku_id": sku_id,
                    "account_id": account_id,
                    "price_krw": price,
                    "scheduled_for_kst": scheduled_text,
                    "listing_id": listing.listing_id,
                    "title": payload["title"],
                    "body": body,
                    "media_paths": photo_paths,
                }
            )
            per_account_count[account_id] += 1

        if ids and progress_callback is not None:
            progress_callback(len(ids), len(ids), "밴드 단독 예약 큐 생성 완료")
        return {
            "queued_count": len(queued),
            "queued": queued,
            "skipped_count": len(skipped),
            "skipped": skipped,
            "failed_count": len(failed),
            "failed": failed,
            "band_interval_minutes": interval,
            "first_scheduled_kst": queued[0]["scheduled_for_kst"] if queued else None,
            "last_scheduled_kst": queued[-1]["scheduled_for_kst"] if queued else None,
        }

    def build_band_copy_text(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
        deadline_text: str = "금요일 자정",
        bundle_2_price: int = 32_000,
        bundle_3_price: int = 45_000,
    ) -> str:
        del deadline_text, bundle_2_price, bundle_3_price
        key = str(mode or "URGENT_SALE").strip().upper()
        ordered = sorted(
            items, key=lambda item: (-item.liquidity_score, item.sku_id)
        )
        skus = SkuRepository(self.db)
        bodies = []
        for item in ordered:
            if not item.band_eligible:
                continue
            price = (
                item.recommended_auction_start_krw
                if key == "SAFE_AUCTION"
                else item.recommended_band_price_krw
            )
            if price is None:
                continue
            sku = skus.get_sku(item.sku_id)
            if sku is not None:
                bodies.append(band_post_body(sku, price))
            else:
                title = clean_band_title(item.title, {})
                bodies.append(f"{title}\n{price:,}")
        return "\n\n".join(bodies)


class CashflowServiceMixin(RuntimeServiceMixin):
    """Runtime facade methods for the cashflow liquidation tab."""

    def list_cashflow_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_candidates(preset, policy)

    def list_band_rotation_pool(
        self,
        policy: CashflowPolicy | None = None,
        *,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_band_rotation_pool(
            policy, now_kst=now_kst
        )

    def update_cashflow_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        CashflowService(self.db).update_sourcing_cost(sku_id, cost_krw)

    def set_band_comment_permission(
        self, target_label: str, *, background: bool | None = None
    ) -> dict[str, Any]:
        """Change Damine account 1's band-wide comment permission."""
        from nnos.channels.band.shell_bridge import ShellBandBridge

        bridge = ShellBandBridge(
            self.storage,
            self.db,
            getattr(self, "channel_registry", None),
            background_mode=bool(getattr(self, "chrome_background_mode", False)),
        )
        result = bridge.set_comment_permission(
            target_label, account_id="default", background=background
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker("band", "default")
            except Exception:
                pass
        return result

    def learn_band_market_history(
        self,
        *,
        days: int = 60,
        skip_existing_closed: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[Any]:
        """Read-only BAND feed scan; posts are never edited or deleted."""
        from nnos.intelligence.band_market_learner import BandHistoryCollector

        collector = BandHistoryCollector(self.db, storage=self.storage)
        return collector.collect_band_feed(
            days=days,
            max_posts=1_500,
            skip_existing_closed=skip_existing_closed,
            progress_callback=progress_callback,
        )

    def find_band_sold_match_candidates(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
        background: bool | None = None,
    ) -> list[Any]:
        """Read and compare recent own posts for both configured BAND accounts."""
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        service = CashflowService(self.db)
        skus = [sku for sku in service._load_skus() if sku.state not in {SkuState.SOLD,
                                                                           SkuState.LIQUIDATED}]
        candidates = BandSoldMatcher(self.db).collect_and_match(
            skus,
            background=(
                bool(getattr(self, "chrome_background_mode", False))
                if background is None
                else bool(background)
            ),
            progress_callback=progress_callback,
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in ("default", "slot2"):
                try:
                    marker("band", account)
                except Exception:
                    pass
        return candidates

    def scan_band_own_posts_with_matches(
        self,
        *,
        days: int = 30,
        background: bool | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Scan both owned BAND accounts, then return every post with its match.

        The scan is strictly read-only.  Rows are ordered ``낙찰 확정`` first,
        then ``입찰 후보``, then ``진행중`` so the HUD can present a human
        confirmation queue without hiding unmatched posts.
        """
        from nnos.intelligence.band_market_learner import (
            BandHistoryCollector,
            evaluate_band_sale_signal,
        )
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        collector = BandHistoryCollector(
            self.db, storage=getattr(self, "storage", None)
        )
        active_background = (
            bool(getattr(self, "chrome_background_mode", False))
            if background is None
            else bool(background)
        )
        posts = collector.collect_own_posts(
            accounts=("default", "slot2"),
            days=days,
            background=active_background,
            progress_callback=progress_callback,
        )
        service = CashflowService(self.db)
        skus = [
            sku
            for sku in service._load_skus()
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}
        ]
        matcher = BandSoldMatcher(self.db, collector=collector)
        candidates = matcher.find_candidates(skus, posts)
        # ``find_candidates`` is best-first, so keep each post's best SKU.
        by_post: dict[str, Any] = {}
        for candidate in candidates:
            by_post.setdefault(candidate.post_uid, candidate)
        rows: list[dict[str, Any]] = []
        for post in posts:
            signal = evaluate_band_sale_signal(
                post.comments_summary,
                comment_count=post.comment_count,
                list_price_krw=post.list_price_krw,
            )
            candidate = by_post.get(post.post_uid)
            rows.append(
                {
                    "account_id": post.account_id or "default",
                    "status_label": signal.status_label,
                    "sold_price_krw": signal.sold_price_krw,
                    "list_price_krw": int(post.list_price_krw or 0),
                    "posted_at": str(post.posted_at or ""),
                    "title": _band_post_title(post.body_text),
                    "size": str(post.size or ""),
                    "comment_count": max(0, int(post.comment_count or 0)),
                    "winning_or_last_comment": signal.winning_or_last_comment,
                    "post_url": post.post_url,
                    "matched_sku_id": candidate.sku_id if candidate else "",
                    "matched_sku_title": candidate.sku_title if candidate else "",
                    "match_rationale": (
                        candidate.rationale if candidate else "미매칭"
                    ),
                    "candidate": candidate,
                }
            )
        order = {"낙찰 확정": 0, "입찰 후보": 1, "진행중": 2}
        rows.sort(
            key=lambda row: (
                order.get(str(row["status_label"]), 9),
                str(row["account_id"]),
                str(row["post_url"]),
            )
        )
        if progress_callback is not None:
            progress_callback(len(rows), len(rows), "밴드 판매완료 판정 완료")
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in dict.fromkeys(
                str(post.account_id or "default") for post in posts
            ):
                try:
                    marker("band", account)
                except Exception:
                    pass
        return {
            "rows": rows,
            "total": len(rows),
            "confirmed": sum(
                1 for row in rows if row["status_label"] == "낙찰 확정"
            ),
            "candidates": sum(
                1 for row in rows if row["status_label"] == "입찰 후보"
            ),
        }

    def confirm_band_sold_match_candidates(
        self,
        candidates: Sequence[Any],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply only user-confirmed rows, then hide linked Bunjang listings."""
        service = CashflowService(self.db)
        skus = {sku.sku_id: sku for sku in service._load_skus()}
        now_iso = service._now().isoformat(timespec="seconds")
        listings = ListingRepository(self.db)
        repo = SkuRepository(self.db)
        confirmed: dict[str, Any] = {}
        for candidate in candidates:
            sku_id = str(getattr(candidate, "sku_id", "") or "")
            if sku_id and sku_id not in confirmed:
                confirmed[sku_id] = candidate
        marked: list[str] = []
        for index, (sku_id, candidate) in enumerate(confirmed.items(), start=1):
            sku = skus.get(sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            confirmed_price = int(getattr(candidate, "sold_price_krw", 0) or 0)
            if confirmed_price <= 0:
                confirmed_price = int(
                    sku.band_list_price_krw or sku.base_list_price_krw or 0
                )
            repo.update_sku(
                sku_id,
                expected_lock_version=sku.lock_version,
                state=SkuState.SOLD,
                sold_channel=ChannelCode.BAND,
                sold_account_id=str(getattr(candidate, "account_id", "default") or "default"),
                sold_reference_url=str(getattr(candidate, "post_url", "") or "") or None,
                final_sold_price=confirmed_price,
                sold_at=now_iso,
            )
            marked.append(sku_id)
            post_url = str(getattr(candidate, "post_url", "") or "")
            for listing in listings.list_for_sku(sku_id):
                if (listing.channel_code == ChannelCode.BAND
                        and listing.remote_url == post_url
                        and listing.listing_status != ListingStatus.SOLD_HERE):
                    try:
                        listings.transition_listing(
                            listing.listing_id,
                            ListingStatus.SOLD_HERE,
                            expected_from=listing.listing_status,
                            now=now_iso,
                        )
                    except Exception:
                        pass
            service._emit_progress(
                progress_callback,
                index,
                len(confirmed),
                f"OS SOLD 반영 {sku_id}",
            )
        hidden_result = self.set_bunjang_hidden_batch(marked, hidden=True) if marked else {
            "changed_sku_ids": [], "failed": []
        }
        return {
            "os_marked_sold": marked,
            "bunjang_hidden": list(hidden_result.get("changed_sku_ids", ())),
            "bunjang_hide_failed": list(hidden_result.get("failed", ())),
        }

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only default/slot2 own posts, mark OS SOLD, then hide Bunjang."""
        registry = getattr(self, "channel_registry", None)
        band_adapters: list[Any] = []
        if registry is not None:
            by_account: dict[str, Any] = {}
            for adapter in registry.list_by_channel(ChannelCode.BAND):
                account_id = str(getattr(adapter, "account_id", "") or "")
                if account_id in {"default", "slot2"}:
                    by_account.setdefault(account_id, adapter)
            band_adapters = [
                by_account[account_id]
                for account_id in ("default", "slot2")
                if account_id in by_account
            ]
        result = CashflowService(self.db).reconcile_band_sales_and_hide_bunjang(
            band_adapters=band_adapters,
            hide_callback=self.set_bunjang_hidden_batch,
            auto_mode=auto_mode,
            progress_callback=progress_callback,
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker) and not result.get("band_sync_failed"):
            for adapter in band_adapters:
                account_id = str(getattr(adapter, "account_id", "default") or "default")
                try:
                    marker("band", account_id)
                except Exception:
                    pass
        return result

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated name retained for callers; it performs hidden-state changes only."""
        return self.reconcile_band_sales_and_hide_bunjang(
            progress_callback=progress_callback
        )

    def run_band_daily_sync_and_learn(
        self,
        *,
        manual: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Run the 21:30 owned-account sync followed immediately by seven-day learning."""
        now = kst_now()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_planned_for_date FROM scheduler_checkpoints WHERE task_key = ?;",
                (_BAND_DAILY_CHECKPOINT,),
            ).fetchone()
        last_completed = str(row["last_planned_for_date"] or "") if row else ""
        planned_slot = (
            now.date().isoformat()
            if manual and now.time() >= time(21, 30)
            else pending_band_daily_sync_slot(now, last_completed)
        )
        if not manual and planned_slot is None:
            return {"skipped": True, "reason": "오늘 회차가 이미 완료되었습니다."}

        if planned_slot:
            with self.db.write_transaction() as conn:
                current = conn.execute(
                    """SELECT last_planned_for_date, status, detail_json
                       FROM scheduler_checkpoints WHERE task_key = ?;""",
                    (_BAND_DAILY_CHECKPOINT,),
                ).fetchone()
                if (
                    not manual
                    and current
                    and str(current["last_planned_for_date"] or "") == planned_slot
                ):
                    return {"skipped": True, "reason": "해당 회차가 이미 완료되었습니다."}
                if current and current["status"] == "RUNNING":
                    try:
                        details = json.loads(str(current["detail_json"] or "{}"))
                        running_pid = int(details.get("pid", 0))
                        running_slot = str(details.get("running_slot", ""))
                        if running_slot == planned_slot and running_pid > 0:
                            os.kill(running_pid, 0)
                            return {"skipped": True, "reason": "같은 회차가 이미 실행 중입니다."}
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        pass
                conn.execute(
                    """INSERT INTO scheduler_checkpoints (
                           task_key, last_started_at, status, detail_json, updated_at
                       ) VALUES (?, ?, 'RUNNING', ?, ?)
                       ON CONFLICT(task_key) DO UPDATE SET
                           last_started_at = excluded.last_started_at,
                           status = 'RUNNING', detail_json = excluded.detail_json,
                           updated_at = excluded.updated_at;""",
                    (
                        _BAND_DAILY_CHECKPOINT,
                        now.isoformat(timespec="seconds"),
                        json.dumps({"running_slot": planned_slot, "pid": os.getpid()}),
                        now.isoformat(timespec="seconds"),
                    ),
                )

        try:
            sync_result = self.reconcile_band_sales_and_hide_bunjang(
                auto_mode=not manual, progress_callback=progress_callback
            )
            if sync_result.get("band_sync_failed"):
                raise RuntimeError(
                    "밴드 계정 스캔 실패: "
                    + json.dumps(sync_result["band_sync_failed"], ensure_ascii=False)
                )
            posts = self.learn_band_market_history(
                days=7,
                skip_existing_closed=True,
                progress_callback=progress_callback,
            )
        except Exception as exc:
            if planned_slot:
                with self.db.write_transaction() as conn:
                    conn.execute(
                        """UPDATE scheduler_checkpoints
                           SET status='FAILED', detail_json=?, updated_at=?
                           WHERE task_key=?;""",
                        (json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                         kst_now().isoformat(timespec="seconds"), _BAND_DAILY_CHECKPOINT),
                    )
            raise
        if planned_slot:
            finished = kst_now().isoformat(timespec="seconds")
            with self.db.write_transaction() as conn:
                conn.execute(
                    """UPDATE scheduler_checkpoints
                       SET last_planned_for_date=?, last_succeeded_at=?, status='SUCCEEDED',
                           detail_json=?, updated_at=? WHERE task_key=?;""",
                    (
                        planned_slot,
                        finished,
                        json.dumps({"sold": sync_result.get("os_marked_sold", []),
                                    "hidden": sync_result.get("bunjang_hidden", []),
                                    "learned_posts": len(posts)}, ensure_ascii=False),
                        finished,
                        _BAND_DAILY_CHECKPOINT,
                    ),
                )
        return {"skipped": False, "slot": planned_slot, "sync": sync_result, "posts": posts}

    def apply_and_push_bunjang_urgent(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        push_remote: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        candidates = service.resolve_candidates(items, policy=policy)
        skus = SkuRepository(self.db)
        already_synced: list[str] = []
        for candidate in candidates:
            if not candidate.bunjang_eligible:
                continue
            sku = skus.get_sku(candidate.sku_id)
            if sku is None:
                continue
            backup = sku.attributes.get("cashflow_backup")
            if (
                isinstance(backup, Mapping)
                and sku.attributes.get("bunjang_sync_dirty") is False
            ):
                already_synced.append(candidate.sku_id)
        already_synced = list(dict.fromkeys(already_synced))
        already_synced_set = set(already_synced)
        apply_items = [
            item
            for item in items
            if (
                item.sku_id
                if isinstance(item, CashflowCandidate)
                else str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            not in already_synced_set
        ]
        local = service.apply_bunjang_urgent_prices(
            apply_items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            policy=policy,
        )
        pushed: dict[str, Any] | None = None
        if push_remote and local["applied_sku_ids"]:
            try:
                pushed = self.push_bunjang_updates(
                    list(local["applied_sku_ids"]),
                    progress_callback=progress_callback,
                )
            except Exception as exc:
                pending_ids = list(local["applied_sku_ids"])
                pushed = {
                    "applied_sku_ids": [],
                    "failed_count": len(pending_ids),
                    "failed": [
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        for sku_id in pending_ids
                    ],
                }
        applied_ids = (
            list(pushed.get("applied_sku_ids", ()))
            if pushed is not None
            else list(local["applied_sku_ids"])
        )
        push_failed = int(pushed.get("failed_count", 0)) if pushed else 0
        return {
            "applied_count": len(applied_ids),
            "applied_sku_ids": applied_ids,
            "local_applied_count": int(local["applied_count"]),
            "local_applied_sku_ids": list(local["applied_sku_ids"]),
            "blocked_count": int(local["blocked_count"]),
            "blocked": local["blocked"],
            "excluded_count": int(local["excluded_count"]),
            "excluded": local["excluded"],
            "failed_count": int(local["failed_count"]) + push_failed,
            "local_failed": local["failed"],
            "already_synced_count": len(already_synced),
            "already_synced_sku_ids": already_synced,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def restore_and_push_bunjang_backup(
        self,
        sku_ids: Sequence[str],
        *,
        push_remote: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        local = CashflowService(self.db).restore_bunjang_backup_prices(sku_ids)
        pushed: dict[str, Any] | None = None
        if push_remote and local["restored_sku_ids"]:
            pushed = self.push_bunjang_updates(
                list(local["restored_sku_ids"]),
                progress_callback=progress_callback,
            )
        return {
            **local,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def enqueue_band_direct_reservations(
        self,
        sku_ids: Sequence[str],
        *,
        accounts: tuple[str, ...] = ("default", "slot2"),
        start_hour_kst: int = 10,
        start_minute_kst: int = 0,
        interval_minutes: int = 10,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Queue hand-selected BAND-only items, then publish via the shell bridge."""
        result = CashflowService(self.db).enqueue_band_direct_reservations(
            sku_ids,
            accounts=accounts,
            start_hour_kst=start_hour_kst,
            start_minute_kst=start_minute_kst,
            interval_minutes=interval_minutes,
            progress_callback=progress_callback,
        )
        reservations = [
            dict(item)
            for item in result.get("queued", ())
            if isinstance(item, Mapping)
        ]
        if not reservations:
            return result

        bridge = None
        staged_files: list[Path] = []
        staged_directories: list[Path] = []
        shell_failed: list[dict[str, Any]] = []
        successful_ids: set[str] = set()
        succeeded_accounts: set[str] = set()
        account_reservations: dict[str, list[dict[str, Any]]] = {}
        for item in reservations:
            account = str(item.get("account_id") or "default")
            account_reservations.setdefault(account, []).append(item)

        def is_session_error(text: str) -> bool:
            lowered = text.casefold()
            return any(
                token in lowered
                for token in ("세션", "연결", "chrome", "로그인", "cdp")
            )

        try:
            from nnos.channels.band.shell_bridge import ShellBandBridge

            bridge = ShellBandBridge(
                self.storage,
                self.db,
                getattr(self, "channel_registry", None),
                background_mode=bool(getattr(self, "chrome_background_mode", False)),
            )
            stage_root = (Path(self.storage.app_root) / ".band_staging").resolve(
                strict=False
            )
            for item in reservations:
                sku_id = str(item.get("sku_id") or "")
                try:
                    source_paths = [
                        Path(str(path)).resolve(strict=False)
                        for path in item.get("media_paths", ())
                    ]
                    folder = (stage_root / sku_id).resolve(strict=False)
                    if folder.parent != stage_root:
                        raise ValueError(f"잘못된 밴드 사진 스테이징 SKU ID: {sku_id}")
                    existing = (
                        sorted(
                            path
                            for path in folder.iterdir()
                            if path.is_file()
                            and path.suffix.casefold()
                            in {".jpg", ".jpeg", ".png", ".webp"}
                        )
                        if folder.is_dir()
                        else []
                    )
                    if 3 <= len(existing) <= 10:
                        continue
                    if folder.exists():
                        raise ValueError(
                            f"기존 밴드 사진 스테이징 폴더를 확인할 수 없습니다: {sku_id}"
                        )
                    if len(source_paths) < 3:
                        raise ValueError(f"밴드 예약에 필요한 사진이 부족합니다: {sku_id}")
                    folder.mkdir(parents=True, exist_ok=False)
                    staged_directories.append(folder)
                    for image_index, source in enumerate(source_paths[:10], start=1):
                        if not source.is_file():
                            raise FileNotFoundError(
                                f"밴드 등록 사진을 찾을 수 없습니다: {source}"
                            )
                        target = folder / f"{image_index:02d}{source.suffix.casefold()}"
                        shutil.copy2(source, target)
                        staged_files.append(target)
                except Exception as exc:
                    shell_failed.append(
                        {
                            "sku_id": sku_id,
                            "account_id": str(item.get("account_id") or "default"),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    account = str(item.get("account_id") or "default")
                    account_reservations[account] = [
                        candidate
                        for candidate in account_reservations.get(account, [])
                        if str(candidate.get("sku_id") or "") != sku_id
                    ]

            batch_factory = bridge._batch_factory
            current_account = "default"

            source_accounts_store = bridge.accounts_store
            actual_accounts = {
                str(account.id): account
                for account in source_accounts_store.load()
            }
            for account, group in tuple(account_reservations.items()):
                if group and (
                    account not in actual_accounts
                    or not bool(actual_accounts[account].enabled)
                ):
                    shell_failed.extend(
                        {
                            "sku_id": str(item.get("sku_id") or ""),
                            "account_id": account,
                            "error": f"선택한 밴드 계정이 비활성화되었거나 없습니다: {account}",
                        }
                        for item in group
                    )
                    account_reservations[account] = []

            class DirectAccountStore:
                """Keep BandBatch's selected account update from dropping the other slot."""

                def load(self) -> list[Any]:
                    loaded = source_accounts_store.load()
                    for account in loaded:
                        if str(account.id) in {"default", "slot2"}:
                            account.enabled = True
                    return loaded

                def session(self, account: Any) -> Any:
                    return source_accounts_store.session(account)

                def save(self, selected_accounts: Sequence[Any]) -> None:
                    merged = {
                        str(account.id): account
                        for account in source_accounts_store.load()
                    }
                    for selected in selected_accounts:
                        target = merged.get(str(selected.id))
                        if target is not None:
                            for name, value in vars(selected).items():
                                setattr(target, name, value)
                    source_accounts_store.save(list(merged.values()))

            batch_account_store = DirectAccountStore()
            bridge.accounts_store = batch_account_store

            def account_batch_factory(
                accounts_store: Any,
                available_accounts: Sequence[Any],
                journal: Path,
                **kwargs: Any,
            ) -> Any:
                selected = [
                    account
                    for account in available_accounts
                    if str(getattr(account, "id", "")) == current_account
                ]
                return batch_factory(batch_account_store, selected, journal, **kwargs)

            bridge._batch_factory = account_batch_factory
            for account in dict.fromkeys(str(value) for value in accounts):
                current_account = str(account)
                group = account_reservations.get(current_account, [])
                if not group:
                    continue
                try:
                    shell_result = bridge.publish_cashflow_reservations(
                        group,
                        progress_callback=progress_callback,
                        background=bool(
                            getattr(self, "chrome_background_mode", False)
                        ),
                    )
                except Exception as exc:
                    shell_failed.extend(
                        {
                            "sku_id": str(item.get("sku_id") or ""),
                            "account_id": current_account,
                            "session_error": is_session_error(str(exc)),
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        for item in group
                    )
                    continue
                successful = {
                    str(sku_id)
                    for sku_id in shell_result.get("succeeded_sku_ids", ())
                }
                successful_ids.update(successful)
                succeeded_accounts.update(
                    str(account_id)
                    for account_id in shell_result.get("succeeded_accounts", ())
                )
                reported_failures = {
                    str(failure.get("sku_id") or "")
                    for failure in shell_result.get("failed", ())
                    if isinstance(failure, Mapping)
                }
                for failure in shell_result.get("failed", ()):
                    if isinstance(failure, Mapping):
                        shell_failed.append(
                            {
                                "sku_id": str(failure.get("sku_id") or ""),
                                "account_id": current_account,
                                "session_error": False,
                                "error": str(failure.get("error") or "밴드 예약 발행 실패"),
                            }
                        )
                messages = [str(message) for message in shell_result.get("messages", ())]
                for item in group:
                    sku_id = str(item.get("sku_id") or "")
                    if sku_id in successful or sku_id in reported_failures:
                        continue
                    shell_failed.append(
                        {
                            "sku_id": sku_id,
                            "account_id": current_account,
                            "session_error": bool(messages)
                            and is_session_error(messages[0]),
                            "error": messages[0]
                            if messages
                            else "밴드 예약 발행이 완료되지 않았습니다.",
                        }
                    )

            marker = getattr(self, "mark_channel_session_verified", None)
            if callable(marker):
                for account in succeeded_accounts:
                    try:
                        marker("band", account)
                    except Exception:
                        pass
        except Exception as exc:
            shell_failed.extend(
                {
                    "sku_id": str(item.get("sku_id") or ""),
                    "account_id": str(item.get("account_id") or "default"),
                    "session_error": is_session_error(str(exc)),
                    "error": f"{type(exc).__name__}: {exc}",
                }
                for item in reservations
                if str(item.get("sku_id") or "") not in successful_ids
                and not any(
                    failure.get("sku_id") == str(item.get("sku_id") or "")
                    for failure in shell_failed
                )
            )
        finally:
            for path in staged_files:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            for directory in reversed(staged_directories):
                try:
                    directory.rmdir()
                except OSError:
                    pass

        all_failures = [
            *(
                dict(item)
                for item in result.get("failed", ())
                if isinstance(item, Mapping)
            ),
            *shell_failed,
        ]
        successful_reservations = [
            item
            for item in reservations
            if str(item.get("sku_id") or "") in successful_ids
        ]
        result.update(
            queued_count=len(successful_reservations),
            queued=successful_reservations,
            failed=all_failures,
            failed_count=len(all_failures),
            shell_band_direct=True,
            succeeded_accounts=tuple(sorted(succeeded_accounts)),
        )
        return result

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        try:
            from nnos.channels.band.shell_bridge import ShellBandBridge

            bridge = ShellBandBridge(
                self.storage,
                self.db,
                self.channel_registry,
                background_mode=bool(getattr(self, "chrome_background_mode", False)),
            )
            account_ids = {
                account.id
                for account in bridge.accounts_store.load()
                if account.enabled and account.id in {"default", "slot2"}
            }
        except (ImportError, AttributeError, TypeError, OSError):
            account_ids = set()
            bridge = None
        if bridge is None or account_ids != {"default", "slot2"}:
            return CashflowService(self.db).enqueue_band_channeling_reservations(
                items,
                mode=mode,
                allow_below_floor=allow_below_floor,
                policy=policy,
                progress_callback=progress_callback,
            )
        result = CashflowService(self.db).enqueue_band_channeling_reservations(
            items,
            mode=mode,
            allow_below_floor=allow_below_floor,
            policy=policy,
            direct_shell=True,
            progress_callback=progress_callback,
        )
        shell_result = bridge.publish_cashflow_reservations(
            result.get("queued", ()),
            progress_callback=progress_callback,
            background=bool(getattr(self, "chrome_background_mode", False)),
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in shell_result.get("succeeded_accounts", ()):
                try:
                    marker("band", str(account))
                except Exception:
                    pass
        result["shell_band"] = shell_result
        result["shell_band_direct"] = True
        result["failed_count"] += int(shell_result.get("failed_count", 0))
        result["failed"].extend(shell_result.get("failed", ()))
        return result

    def execute_full_cashflow_channeling(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        band_mode: str = "SHELL",
        allow_below_floor: bool = False,
        push_bunjang: bool = True,
        enqueue_band: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        active_policy = policy or CashflowPolicy()
        resolved = service.resolve_candidates(items, policy=active_policy)
        bunjang_result = self.apply_and_push_bunjang_urgent(
            items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            push_remote=push_bunjang,
            policy=policy,
            progress_callback=progress_callback,
        )
        band_result: dict[str, Any] | None = None
        if enqueue_band:
            band_result = self.enqueue_band_channeling_reservations(
                resolved,
                mode=band_mode,
                allow_below_floor=allow_below_floor,
                policy=active_policy,
                progress_callback=progress_callback,
            )
        band_queued_ids = (
            [str(item.get("sku_id", "")) for item in band_result.get("queued", ())]
            if band_result is not None
            else []
        )
        changed_ids = list(
            dict.fromkeys([*bunjang_result["local_applied_sku_ids"], *band_queued_ids])
        )
        bunjang_target_count = len(
            {
                candidate.sku_id
                for candidate in resolved
                if candidate.bunjang_eligible
            }
        )
        bunjang_complete_count = min(
            bunjang_target_count,
            int(bunjang_result["applied_count"])
            + int(bunjang_result.get("already_synced_count", 0)),
        )
        bunjang_not_applied_count = max(
            0, bunjang_target_count - bunjang_complete_count
        )
        bunjang_summary = (
            f"번개 반영 {bunjang_complete_count}건 / "
            f"미반영 {bunjang_not_applied_count}건"
        )
        failure_details: list[Mapping[str, Any]] = [
            item
            for item in bunjang_result.get("local_failed", ())
            if isinstance(item, Mapping)
        ]
        pushed = bunjang_result.get("push")
        if isinstance(pushed, Mapping):
            failure_details.extend(
                item
                for item in pushed.get("failed", ())
                if isinstance(item, Mapping)
            )
        not_applied_reasons = []
        if bunjang_result.get("failed_count"):
            not_applied_reasons.append(f"실패 {bunjang_result['failed_count']}건")
        if bunjang_result.get("blocked_count"):
            not_applied_reasons.append(f"방어선 차단 {bunjang_result['blocked_count']}건")
        if bunjang_result.get("excluded_count"):
            not_applied_reasons.append(f"제외 {bunjang_result['excluded_count']}건")
        if isinstance(pushed, Mapping) and pushed.get("skipped_count"):
            not_applied_reasons.append(
                f"원격 리스팅 미확인 {pushed['skipped_count']}건"
            )
        if not_applied_reasons:
            bunjang_summary += f" ({' · '.join(not_applied_reasons)})"
        if failure_details:
            first_error = str(
                failure_details[0].get("error")
                or failure_details[0].get("reason")
                or "상세 원인 미제공"
            )
            bunjang_summary += f" · 첫 실패: {first_error[:120]}"
        return {
            "requested_count": len(items),
            "bunjang_applied_count": int(bunjang_result["applied_count"]),
            "bunjang_local_applied_count": int(
                bunjang_result["local_applied_count"]
            ),
            "bunjang_failed_count": int(bunjang_result["failed_count"]),
            "bunjang_blocked_count": int(bunjang_result["blocked_count"]),
            "bunjang_already_synced_count": int(
                bunjang_result.get("already_synced_count", 0)
            ),
            "bunjang_not_applied_count": bunjang_not_applied_count,
            "bunjang_summary": bunjang_summary,
            "band_queued_count": (
                int(band_result["queued_count"]) if band_result is not None else 0
            ),
            "band_already_channeled_count": (
                len(band_result["already_channeled"])
                if band_result is not None
                else 0
            ),
            "band_blocked_count": (
                int(band_result.get("blocked_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible_count": (
                int(band_result.get("skipped_ineligible_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible": (
                list(band_result.get("skipped_ineligible", ()))
                if band_result is not None
                else []
            ),
            "band_failed_count": (
                int(band_result.get("failed_count", 0))
                if band_result is not None
                else 0
            ),
            "band_days_span": (
                int(band_result.get("days_span", 0))
                if band_result is not None
                else 0
            ),
            "band_first_scheduled_kst": (
                band_result.get("first_scheduled_kst")
                if band_result is not None
                else None
            ),
            "band_last_scheduled_kst": (
                band_result.get("last_scheduled_kst")
                if band_result is not None
                else None
            ),
            "skus_changed": changed_ids,
            "bunjang": bunjang_result,
            "band": band_result,
        }

    def build_band_urgent_copy(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
    ) -> str:
        return CashflowService(self.db).build_band_copy_text(items, mode=mode)


__all__ = [
    "CashflowCandidate",
    "CashflowPolicy",
    "CashflowService",
    "CashflowServiceMixin",
    "SAME_DAY_TAG",
    "URGENT_SALE_NOTICE",
    "_compute_band_price_krw",
    "_estimate_garment_weight_kg",
    "_round_1000",
]

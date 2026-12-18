"""Pure cashflow policy, pricing, and candidate models.

This module owns the deterministic constants, dataclasses, and price/filter
helpers that used to live at the top of :mod:`nnos.services.cashflow_service`.
It has no ledger, UI, or runtime dependency, so pricing policy can be tested in
isolation.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from nnos.domain.entities import KST, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState


def emit_progress(
    callback: Callable[[int, int, str], None] | None,
    current: int,
    total: int,
    label: str,
) -> None:
    """Invoke a progress callback without letting UI failures break a batch."""
    if callback is None:
        return
    try:
        callback(current, total, label)
    except Exception:
        return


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


def compute_band_ai_price_with_rationale(
    sku: Sku,
    *,
    tier: str = "NON_MAINSTREAM",
    current_price: int = 0,
    age_days: int = 0,
    views: int = 0,
    likes: int = 0,
    exposure_count: int = 0,
    season_status: str = "SHOULDER",
    prev_band_price_krw: int = 0,
    learned_pricer: Any | None = None,
) -> tuple[int, str]:
    """Compute Band starting price: <40k uses 5k/10k base; >=40k uses 50-80% AI markdown.

    Previous unsold Band price (`prev_band_price_krw`) is NEVER a floor/defense;
    if the item was already exposed and unsold, it acts as a resistance ceiling
    to lower the next Band starting price toward base_band.
    """
    base_band = 10_000 if _is_band_padding_or_coat(sku) else 5_000
    price = max(0, int(current_price or sku.base_list_price_krw or 0))
    days = max(0, int(age_days or 0))
    prev_ref = max(0, int(prev_band_price_krw or 0))

    # High-price items (>= 40,000 KRW): 50%~80% multi-factor AI markdown for Band auction entry
    if price >= 40_000:
        # Base age decay curve:
        # 0-13d -> 50-55%, 14-29d -> 55-63%, 30-59d -> 63-72%, 60d+ -> 72-80%
        if days < 14:
            discount_pct = 50.0 + (days * 5.0 / 14.0)
        elif days < 30:
            discount_pct = 55.0 + ((days - 14) * 8.0 / 16.0)
        elif days < 60:
            discount_pct = 63.0 + ((days - 30) * 9.0 / 30.0)
        else:
            discount_pct = 72.0 + min(8.0, (days - 60) * 8.0 / 60.0)

        # Market stagnation & exposure fatigue adjustments
        if (days >= 7 and views <= 15 and likes <= 1) or views >= 30:
            discount_pct += 4.0
        if exposure_count >= 1:
            discount_pct += min(9.0, float(exposure_count) * 3.0)
        if str(season_status).upper() == "OFF_SEASON":
            discount_pct += 5.0
        elif str(season_status).upper() == "PEAK":
            discount_pct -= 3.0
        if str(tier).upper() == "HIGH_END":
            discount_pct -= 3.0

        clamped_pct = max(50.0, min(80.0, discount_pct))
        raw_target = int(round(price * (100.0 - clamped_pct) / 100.0))
        final_price = max(base_band, _round_1000(raw_target, min_krw=base_band))

        learned_note = ""
        if learned_pricer is not None:
            try:
                rec = learned_pricer.recommend(sku, floor_krw=base_band)
                rec_price = int(getattr(rec, "recommended_price_krw", 0) or 0)
                rec_conf = float(getattr(rec, "confidence", 0.0) or 0.0)
                if rec_price >= base_band and rec_conf >= 0.45:
                    avg_price = int(round((final_price + rec_price) / 2.0))
                    blended = _round_1000(avg_price, min_krw=base_band)
                    if blended != final_price:
                        final_price = max(base_band, blended)
                        learned_note = " · 학습보정"
            except Exception:
                pass

        resistance_note = ""
        if exposure_count >= 1 and prev_ref > base_band:
            resistance_cap = max(base_band, prev_ref - 2_000)
            if final_price > resistance_cap:
                final_price = resistance_cap
                resistance_note = f" · 이전 {prev_ref:,}원 미판매 감가"

        actual_pct = max(0, int(round((price - final_price) * 100 / price)))
        rationale = (
            f"AI -{actual_pct}% (4만원+ 감가 · {days}일 체류{learned_note}{resistance_note})"
        )
        return final_price, rationale

    label = "패딩·코트 기본가 10,000원" if base_band == 10_000 else "일반 의류 기본가 5,000원"
    if exposure_count >= 1 and prev_ref > base_band:
        label = f"{label} (이전 {prev_ref:,}원 미판매→기본가)"
    return base_band, label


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
    exposure_count: int = 0,
    season_status: str = "SHOULDER",
    learned_pricer: Any | None = None,
) -> int:
    """Compute Band starting price using default 5k/10k base + 50-80% AI stale high-price drop."""
    del band_floor, policy
    price, _ = compute_band_ai_price_with_rationale(
        sku,
        tier=tier,
        current_price=current_price,
        age_days=age_days,
        views=views,
        likes=likes,
        exposure_count=exposure_count,
        season_status=season_status,
        learned_pricer=learned_pricer,
    )
    return price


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
    if "is_sold" in row and row.get("is_sold") is not None:
        sold = row.get("is_sold")
        if isinstance(sold, str):
            return sold.strip().casefold() in {"1", "true", "yes", "on"}
        return sold is True or sold == 1
    if str(row.get("status_label") or "") in _BAND_SALE_STATUSES:
        return True
    return False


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
        if size and size.casefold() != "free" and not title.startswith("["):
            label = f"[{size}] {title}"
        else:
            label = title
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


def _snap_interval_to_ten(value: object, default: int = 0) -> int:
    try:
        interval = int(value)
    except (TypeError, ValueError):
        interval = default
    if interval <= 0:
        return 0
    return (interval // 10) * 10


def _earliest_band_schedule(
    now_kst: datetime,
    *,
    hour: int,
    minute: int,
    schedule_date_kst: str | None = None,
) -> datetime:
    """Resolve Band reservation start datetime in KST (honoring explicit schedule_date_kst)."""
    from datetime import date

    now_kst = now_kst.astimezone(KST)
    target_hour = max(0, min(23, int(hour)))
    target_minute = _snap_minute_to_ten(minute)
    target_time = time(hour=target_hour, minute=target_minute)

    explicit_date: date | None = None
    raw_date = str(schedule_date_kst or "").strip()
    if raw_date:
        try:
            explicit_date = date.fromisoformat(raw_date[:10])
        except ValueError:
            explicit_date = None

    if explicit_date is not None:
        candidate = datetime.combine(explicit_date, target_time, KST)
        # Honor user-picked date down to BAND's 10-minute minimum lead time.
        if explicit_date == now_kst.date() and now_kst > candidate - timedelta(minutes=10):
            candidate += timedelta(days=1)
        return candidate

    candidate = datetime.combine(now_kst.date(), target_time, KST)
    while now_kst > candidate - timedelta(minutes=10):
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
    band_interval_minutes: int = 0
    band_schedule_date_kst: str | None = None
    band_price_override_krw: int | None = None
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
    thumbnail_path: str = ""
    band_last_posted_at: str = ""
    band_rotation_tier: int = 0
    band_selectable: bool = True
    band_planned_account: str = ""



__all__ = [
    "BAND_ALLOWED_PRICES",
    "CashflowCandidate",
    "CashflowPolicy",
    "SAME_DAY_TAG",
    "URGENT_SALE_NOTICE",
    "_ACTIVE_CHANNEL_STATUSES",
    "_BAND_CHANNELED_STATUSES",
    "_BAND_DAILY_CHECKPOINT",
    "_BAND_SALE_STATUSES",
    "_BAND_UNKNOWN_DATE",
    "_BOTTOM_TOKENS",
    "_BUNJANG_TITLE_LIMIT",
    "_CHANNEL_ORDER",
    "_COAT_TOKENS",
    "_HEAVY_OUTERWEAR_TOKENS",
    "_LIGHT_OUTERWEAR_TOKENS",
    "_LIGHT_TOP_TOKENS",
    "_MID_TOP_TOKENS",
    "_NON_TERMINAL_STATES",
    "_PADDING_TOKENS",
    "_TIER_LABELS",
    "_WINTER_TOKENS",
    "_ai_price_anchor",
    "_attribute_anchor_int",
    "_attribute_float",
    "_attribute_int",
    "_band_eligibility",
    "_band_post_title",
    "_band_price_bounds",
    "_band_row_date",
    "_band_row_is_sale",
    "_bunjang_title_with_same_day_tag",
    "_candidate_reference_date",
    "_ceil_1000",
    "_compute_ai_optimal_price_krw",
    "_compute_band_price_krw",
    "_date_prefix",
    "_earliest_band_schedule",
    "_estimate_garment_weight_kg",
    "_fee_basis_points",
    "_is_band_padding",
    "_is_band_padding_or_coat",
    "_is_excluded_attribute",
    "_normalize_tier",
    "_resolve_band_gender",
    "_round_1000",
    "_round_ratio_krw",
    "_safe_krw",
    "_sku_reference_date",
    "_snap_band_trade_price",
    "_snap_interval_to_ten",
    "_snap_minute_to_ten",
    "emit_progress",
    "pending_band_daily_sync_slot",
    "summarize_band_sales_by_date",
]

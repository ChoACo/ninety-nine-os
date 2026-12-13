"""Deterministic resale-price adjustments for condition, tier, season and retail anchors."""

from __future__ import annotations

import math
import re
import statistics
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from html import unescape
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import urlencode

from nnos.domain.catalog_copy import protect_vintage_price
from nnos.domain.entities import KST
from nnos.domain.enums import GenderTarget
from nnos.intelligence.bunjang_market_pricing import (
    BunjangPriceEstimate,
    UrllibHttpTransport,
    parse_price,
)

MarketTier = Literal["NON_MAINSTREAM", "MAINSTREAM", "HIGH_END"]
RarityClass = Literal["CHEAP_NOBRAND", "STANDARD", "MANIAC_VINTAGE"]
VisualConditionGrade = Literal["S", "A+", "A", "B", "C"]
GarmentSeason = Literal["SPRING_FALL", "SUMMER", "WINTER", "ALL_SEASON"]
SeasonStatus = Literal["PEAK", "SHOULDER", "OFF_SEASON"]

RETAIL_REQUEST_TIMEOUT_SECONDS = 3.0
RETAIL_CIRCUIT_BREAKER_FAILURES = 3
RETAIL_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 120.0
MINIMUM_RECOMMENDED_PRICE_KRW = 3_000
MINIMUM_STANDARD_PRICE_KRW = 5_000
_LOW_VALUE_BRANDS = frozenset({"", "노브랜드", "보세", "빈티지", "기타"})
_HIGH_END_BRANDS = frozenset(
    {
        "ACNE STUDIOS",
        "아크네스튜디오",
        "ARC'TERYX",
        "아크테릭스",
        "AMI",
        "아미",
        "BALENCIAGA",
        "발렌시아가",
        "BURBERRY",
        "버버리",
        "CHANEL",
        "샤넬",
        "COMME DES GARCONS",
        "꼼데가르송",
        "GUCCI",
        "구찌",
        "HERMES",
        "에르메스",
        "LOUIS VUITTON",
        "루이비통",
        "MAISON KITSUNE",
        "메종키츠네",
        "MAISON MARGIELA",
        "메종마르지엘라",
        "MONCLER",
        "몽클레르",
        "PRADA",
        "프라다",
        "RALPH LAUREN PURPLE LABEL",
        "SAINT LAURENT",
        "생로랑",
        "STONE ISLAND",
        "스톤아일랜드",
        "THOM BROWNE",
        "톰브라운",
        "WOOYOUNGMI",
        "우영미",
        "HENRY COTTON'S",
        "헨리코튼",
        "SOLID HOMME",
        "솔리드옴므",
        "SYSTEM HOMME",
        "시스템옴므",
        "TIME HOMME",
        "타임옴므",
        "JILLSTUART NEW YORK",
        "질스튜어트뉴욕",
        "KUHO",
        "구호",
        "LEMAIRE",
        "르메르",
        "OUR LEGACY",
        "아워레가시",
        "ANDERSSON BELL",
        "앤더슨벨",
        "RECTO",
        "렉토",
        "THE MUSEUM VISITOR",
        "더뮤지엄비지터",
    }
)
_MAINSTREAM_BRANDS = frozenset(
    {
        "ADIDAS",
        "BOSS",
        "보스",
        "CARHARTT",
        "칼하트",
        "H&M",
        "JORDAN",
        "조던",
        "LEVI'S",
        "리바이스",
        "MUJI",
        "NIKE",
        "나이키",
        "PATAGONIA",
        "파타고니아",
        "POLHAM",
        "폴햄",
        "POLO",
        "폴로",
        "POLO RALPH LAUREN",
        "RALPH LAUREN",
        "랄프로렌",
        "STUSSY",
        "스투시",
        "THE NORTH FACE",
        "노스페이스",
        "TOMMY",
        "TOMMY HILFIGER",
        "타미힐피거",
        "UNIQLO",
        "유니클로",
        "ZARA",
        "자라",
    }
)
_VALID_TIERS = frozenset({"NON_MAINSTREAM", "MAINSTREAM", "HIGH_END"})
_VALID_GRADES = frozenset({"S", "A+", "A", "B", "C"})


@runtime_checkable
class RetailPriceProvider(Protocol):
    """Injectable source of a product's new-retail price; unavailable means ``None``."""

    def get_retail_price(
        self,
        *,
        brand: str,
        product: str,
        category: str = "",
        style_code: str = "",
        model_line: str = "",
    ) -> int | None:
        """Return a verified-looking KRW retail anchor without raising on lookup failure."""
        ...


@dataclass(frozen=True, slots=True)
class PricingEngineV2Result:
    """Final recommendation together with the evidence used by the v2 policy."""

    recommended_krw: int
    market_price_krw: int
    market_tier: MarketTier
    visual_condition_grade: VisualConditionGrade
    garment_season: GarmentSeason
    season_status: SeasonStatus
    size_liquidity_factor: float
    retail_price_krw: int | None
    defer_markdown_until_season: bool
    percentile_used: str
    retail_anchor_warning: str = ""
    learned_multiplier: float = 1.0
    learned_sample_count: int = 0
    learned_avg_days_to_sell: float | None = None
    learned_basis: str = "none"
    learned_historical_median_krw: int | None = None
    ask_to_sold_ratio: float | None = None
    pricing_steps: tuple[dict[str, object], ...] = ()


def _brand_key(value: object) -> str:
    return re.sub(r"[^0-9A-Z가-힣]", "", str(value or "").upper())


def resolve_rarity_class(
    *, brand: str, rarity_class: object = "STANDARD", vintage_signals: object = ()
) -> RarityClass:
    """Normalize model rarity labels and fail closed for unsupported no-brand claims."""
    signals = (
        [str(signal).strip() for signal in vintage_signals if str(signal).strip()]
        if isinstance(vintage_signals, (list, tuple, set, frozenset))
        else []
    )
    brand_key = _brand_key(brand)
    low_value_brand_keys = {_brand_key(value) for value in _LOW_VALUE_BRANDS}
    if brand_key in low_value_brand_keys and not signals:
        return "CHEAP_NOBRAND"
    value = str(rarity_class or "STANDARD").strip().upper()
    if value in {"CHEAP_NOBRAND", "MANIAC_VINTAGE"}:
        return value  # type: ignore[return-value]
    return "STANDARD"


def _market_samples_are_sufficient(estimate: BunjangPriceEstimate) -> bool:
    return estimate.sample_count >= 3 or (
        estimate.sample_count >= 2
        and (
            estimate.sold_count >= 1
            or (estimate.avg_visual_similarity or 0.0) >= 0.72
            or (getattr(estimate, "avg_semantic_similarity", None) or 0.0) >= 0.78
        )
    )


def _tier_brand_keys(brands: frozenset[str]) -> frozenset[str]:
    return frozenset(_brand_key(brand) for brand in brands)


_HIGH_END_BRAND_KEYS = _tier_brand_keys(_HIGH_END_BRANDS)
_MAINSTREAM_BRAND_KEYS = _tier_brand_keys(_MAINSTREAM_BRANDS)


def _normalize_tier(value: object) -> MarketTier | None:
    tier = str(value or "").strip().upper()
    return tier if tier in _VALID_TIERS else None  # type: ignore[return-value]


def resolve_market_tier(
    *,
    brand: str,
    p50_krw: int = 0,
    median_krw: int = 0,
    sample_count: int = 0,
    ai_market_tier: str = "",
) -> MarketTier:
    """Blend known brand positioning, live median, sample strength and AI prior."""
    brand_key = _brand_key(brand)
    if brand_key in _HIGH_END_BRAND_KEYS:
        return "HIGH_END"
    if brand_key in _MAINSTREAM_BRAND_KEYS:
        return "MAINSTREAM"

    ai_tier = _normalize_tier(ai_market_tier)
    market_median = p50_krw if p50_krw > 0 else median_krw
    if sample_count < 3 or market_median <= 0:
        return ai_tier or "NON_MAINSTREAM"

    if market_median >= 150_000 or (ai_tier == "HIGH_END" and market_median >= 80_000):
        return "HIGH_END"
    if market_median >= 45_000 or (ai_tier == "MAINSTREAM" and market_median >= 25_000):
        return "MAINSTREAM"
    return "NON_MAINSTREAM"


def size_liquidity_factor(
    size: object, gender_target: object, category: str = ""
) -> float:
    """Return category-aware liquidity for common versus extreme sizes."""
    normalized = re.sub(r"\s+", "", str(size or "")).upper()
    gender = str(getattr(gender_target, "value", gender_target) or "").upper()
    category_key = re.sub(r"\s+", "", str(category or "")).casefold()
    female = gender in {GenderTarget.WOMEN.value, "FEMALE", "WOMAN", "여성", "여자"}
    bottoms = any(
        token in category_key
        for token in (
            "바지", "팬츠", "데님", "청바지", "슬랙스", "반바지", "트레이닝", "조거", "치노"
        )
    )
    footwear = any(
        token in category_key
        for token in ("신발", "스니커즈", "운동화", "구두", "부츠", "로퍼", "샌들")
    )
    if normalized in {"S", "M", "L", "XL", "FREE"}:
        return 1.0
    if footwear:
        numeric = re.fullmatch(r"(\d+)(?:MM)?", normalized)
        if numeric:
            shoe_size = int(numeric.group(1))
            return 0.92 if shoe_size <= 225 or shoe_size >= 295 else 1.0
        return 1.0
    if bottoms:
        numeric = re.search(r"\d+", normalized)
        if numeric:
            waist = int(numeric.group())
            if 28 <= waist <= 34:
                return 1.0
            if waist <= 26 or waist >= 38:
                return 0.90
        return 1.0

    if female and normalized in {"XXS", "XXL"}:
        return 0.92
    if normalized in {"XXS", "XS", "3XL", "XXXL", "4XL"}:
        return 0.90
    numeric = re.fullmatch(r"(\d+)(?:이하|이상)?", normalized)
    if numeric:
        value = int(numeric.group(1))
        if female and (value == 88 or value >= 110 or normalized.endswith("이상")):
            return 0.92
        upper_or_unspecified = not category_key or not bottoms and not footwear
        if upper_or_unspecified:
            if 44 <= value <= 54:
                return 1.0
            if 85 <= value <= 115:
                return 0.90 if value in {85, 115} else 1.0
            if value <= 42 or value >= 56:
                return 0.90
    return 1.0


def estimate_nobrand_fair_price_krw(
    *,
    category: str,
    material: str,
    title: str,
    design_appeal: str,
    visual_condition_grade: str,
    ai_suggested_price_krw: int,
) -> tuple[int, str]:
    """Estimate the realistic Bunjang consumer price for no-brand apparel."""
    category_text = f"{category} {title}".casefold()
    if any(token in category_text for token in ("티셔츠", "반팔", "나시")):
        minimum, middle, maximum = 6_000, 9_000, 13_000
    elif any(
        token in category_text
        for token in ("셔츠", "남방", "블라우스", "맨투맨", "후드", "니트", "가디건")
    ):
        minimum, middle, maximum = 9_000, 14_000, 22_000
    elif any(
        token in category_text
        for token in ("팬츠", "슬랙스", "데님", "청바지", "스커트", "원피스")
    ):
        minimum, middle, maximum = 10_000, 15_000, 24_000
    elif any(token in category_text for token in ("코트", "패딩", "다운", "무스탕", "가죽자켓")):
        minimum, middle, maximum = 18_000, 27_000, 42_000
    elif any(
        token in category_text
        for token in ("자켓", "재킷", "점퍼", "블루종", "바람막이", "베스트")
    ):
        minimum, middle, maximum = 13_000, 19_000, 29_000
    elif any(
        token in category_text
        for token in ("신발", "가방", "모자", "잡화", "로퍼", "부츠", "스니커즈")
    ):
        minimum, middle, maximum = 9_000, 15_000, 25_000
    else:
        minimum, middle, maximum = 9_000, 14_000, 22_000

    fabric_text = f"{material} {title}".casefold().replace(" ", "")
    premium = (
        "캐시미어", "울", "모100", "모혼방", "모헤어", "실크", "리얼레더", "소가죽", "양가죽",
        "구스다운", "덕다운", "핸드메이드",
    )
    mid_tier = ("코듀로이", "데님", "면100", "코튼", "트위드", "스웨이드", "린넨")
    if any(token in fabric_text for token in premium):
        material_factor, ceiling_factor = 1.30, 1.35
    elif any(token in fabric_text for token in mid_tier):
        material_factor, ceiling_factor = 1.10, 1.10
    else:
        material_factor, ceiling_factor = 1.00, 1.00
    appeal = str(design_appeal or "MEDIUM").upper()
    design_factor = {"HIGH": 1.15, "LOW": 0.80}.get(appeal, 1.00)
    grade = str(visual_condition_grade or "A").upper()
    condition_factor = {"S": 1.15, "A+": 1.05, "B": 0.82, "C": 0.65}.get(grade, 1.00)
    floor_bound = round(minimum * material_factor)
    ceil_bound = round(maximum * ceiling_factor)
    formula_price = min(
        ceil_bound,
        max(floor_bound, round(middle * material_factor * design_factor * condition_factor)),
    )
    ai_price = max(0, int(ai_suggested_price_krw))
    blended = round((formula_price + ai_price) / 2) if ai_price else formula_price
    final_price = min(ceil_bound, max(floor_bound, blended))
    evidence = (
        f"품목대 {minimum:,}/{middle:,}/{maximum:,}원 · 소재 {material_factor:.2f}×"
        f" · 디자인 {design_factor:.2f}× · 상태 {condition_factor:.2f}×"
        f" · 공식가 {formula_price:,}원 · AI와 50:50 · 범위 {floor_bound:,}~{ceil_bound:,}원"
    )
    return final_price, evidence


def season_status_for_month(garment_season: object, month: int) -> SeasonStatus:
    """Classify the current month as peak, shoulder or off-season in KST."""
    if not 1 <= month <= 12:
        raise ValueError(f"month must be between 1 and 12, got {month}")
    season = str(garment_season or "ALL_SEASON").strip().upper()
    if season == "WINTER":
        peak, shoulder = {12, 1, 2}, {3, 11}
    elif season == "SUMMER":
        peak, shoulder = {6, 7, 8}, {5, 9}
    elif season == "SPRING_FALL":
        peak, shoulder = {3, 4, 9, 10}, {2, 5, 8, 11}
    else:
        return "SHOULDER"
    if month in peak:
        return "PEAK"
    if month in shoulder:
        return "SHOULDER"
    return "OFF_SEASON"


def _condition_percentile(
    estimate: BunjangPriceEstimate, grade: VisualConditionGrade
) -> tuple[int, str]:
    p25 = estimate.p25_krw
    p50 = estimate.p50_krw or estimate.median_krw
    p75 = estimate.p75_krw
    if grade in {"S", "A+"}:
        return (p75 if p75 > 0 else round(p50 * 1.12)), "P75"
    if grade == "A":
        return p50, "P50"
    if grade == "B":
        return (round((p25 + p50) / 2) if p25 > 0 and p50 > 0 else p50), "P35"
    return (p25 if p25 > 0 else p50), "P25"


def _round_to_thousand(amount: float) -> int:
    return max(0, int((amount + 500) // 1_000) * 1_000)


def calculate_price_v2(
    *,
    estimate: BunjangPriceEstimate,
    brand: str,
    size: str,
    gender_target: GenderTarget | str,
    visual_condition_grade: str,
    market_tier: str,
    garment_season: str,
    llm_price_krw: int = 0,
    retail_price_krw: int | None = None,
    learned_multiplier: float = 1.0,
    learned_sample_count: int = 0,
    learned_avg_days_to_sell: float | None = None,
    learned_basis: str = "none",
    learned_historical_median_krw: int | None = None,
    vintage_tier: object = "standard",
    rarity_class: object = "STANDARD",
    vintage_signals: object = (),
    category: str = "",
    material: str = "",
    title: str = "",
    design_appeal: str = "MEDIUM",
    ai_suggested_price_krw: int = 0,
    now: datetime | None = None,
) -> PricingEngineV2Result:
    """Apply condition percentile, tier, liquidity, season and retail-anchor policies."""
    grade_value = str(visual_condition_grade or "A").strip().upper()
    grade: VisualConditionGrade = (
        grade_value if grade_value in _VALID_GRADES else "A"  # type: ignore[assignment]
    )
    median = estimate.p50_krw or estimate.median_krw
    tier = resolve_market_tier(
        brand=brand,
        p50_krw=estimate.p50_krw,
        median_krw=estimate.median_krw,
        sample_count=estimate.sample_count,
        ai_market_tier=market_tier,
    )
    rarity = resolve_rarity_class(
        brand=brand, rarity_class=rarity_class, vintage_signals=vintage_signals
    )
    sufficient_market_samples = _market_samples_are_sufficient(estimate)
    if sufficient_market_samples:
        market_price, percentile = _condition_percentile(estimate, grade)
    elif rarity == "CHEAP_NOBRAND":
        market_price, nobrand_formula_basis = estimate_nobrand_fair_price_krw(
            category=category,
            material=material,
            title=title,
            design_appeal=design_appeal,
            visual_condition_grade=grade,
            ai_suggested_price_krw=(ai_suggested_price_krw or llm_price_krw),
        )
        percentile = "NOBRAND_FAIR_PRICE"
    else:
        market_price = max(0, llm_price_krw)
        percentile = "GLOBAL_AI"
    if market_price <= 0:
        market_price = max(0, llm_price_krw) or median

    p50_price = estimate.p50_krw or estimate.median_krw
    p75_clamped = (
        sufficient_market_samples
        and grade in {"S", "A+"}
        and p50_price > 0
        and estimate.p75_krw > p50_price * 1.6
    )
    if p75_clamped:
        market_price = min(estimate.p75_krw, round(p50_price * 1.35))

    ask_ratio = estimate.ask_to_sold_ratio
    ask_ratio_applied = (
        sufficient_market_samples
        and ask_ratio is not None
        and estimate.sample_count > 0
        and estimate.sold_count / estimate.sample_count < 0.5
    )
    if ask_ratio_applied and ask_ratio is not None:
        market_price = round(market_price * ask_ratio)
        percentile = f"{percentile}·ASK_TO_SOLD"

    ask_only_factor: float | None = None
    if sufficient_market_samples and ask_ratio is None and estimate.sold_count == 0:
        ask_only_factor = 0.92 if tier == "HIGH_END" else 0.90
        market_price = round(market_price * ask_only_factor)
        percentile = f"{percentile}·ASK_ONLY"

    factor = size_liquidity_factor(size, gender_target, category)
    effective_now = (now or datetime.now(KST)).astimezone(KST)
    season = str(garment_season or "ALL_SEASON").strip().upper()
    season_value: GarmentSeason = (
        season
        if season in {"SPRING_FALL", "SUMMER", "WINTER", "ALL_SEASON"}
        else "ALL_SEASON"  # type: ignore[assignment]
    )
    season_status = season_status_for_month(season_value, effective_now.month)
    multiplier = 1.0
    if season_status == "PEAK" and tier in {"MAINSTREAM", "HIGH_END"}:
        multiplier = 1.05
    elif season_status == "OFF_SEASON" and tier == "NON_MAINSTREAM":
        multiplier = 0.85
    defer_markdown = season_status == "OFF_SEASON" and tier == "HIGH_END"
    safe_sample_count = (
        max(0, int(learned_sample_count))
        if isinstance(learned_sample_count, int)
        and not isinstance(learned_sample_count, bool)
        else 0
    )
    safe_learned_multiplier = (
        float(learned_multiplier)
        if isinstance(learned_multiplier, int | float)
        and not isinstance(learned_multiplier, bool)
        and math.isfinite(float(learned_multiplier))
        and safe_sample_count >= 3
        else 1.0
    )
    safe_learned_multiplier = min(1.15, max(0.85, safe_learned_multiplier))
    size_adjusted_price = market_price * factor
    seasonal_adjusted_price = size_adjusted_price * multiplier
    learned_adjusted_price = seasonal_adjusted_price * safe_learned_multiplier
    price = learned_adjusted_price

    retail_price = (
        retail_price_krw
        if isinstance(retail_price_krw, int)
        and not isinstance(retail_price_krw, bool)
        and retail_price_krw > 0
        else None
    )
    anchor_warning = ""
    if (
        retail_price is not None
        and grade in {"S", "A+", "A"}
        and price < retail_price * 0.25
    ):
        # A verified new-price anchor plus a strong visual grade should not be
        # overridden by a likely wrong-line or wrong-model market sample.
        price = round(retail_price * 0.25)
        anchor_warning = "신품 참고가 대비 과도한 저평가 의심"

    tier_labels = {
        "NON_MAINSTREAM": "비주류",
        "MAINSTREAM": "주류",
        "HIGH_END": "고가",
    }
    season_labels = {"PEAK": "제철", "SHOULDER": "환절기", "OFF_SEASON": "역시즌"}
    grade_percentile = f"{percentile}"
    if sufficient_market_samples:
        base_basis = (
            f"국내 시세 {grade_percentile} · 표본 {estimate.sample_count}건 · "
            f"판매완료 {estimate.sold_count}건"
        )
        if p75_clamped:
            p75_guarded_price = min(estimate.p75_krw, round(p50_price * 1.35))
            base_basis += f" · 이상 분포 방어 P75→P50×1.35 ({p75_guarded_price:,}원)"
        if ask_ratio is not None:
            ratio_basis = f"호가대비 실거래율 {ask_ratio:.0%}"
            base_basis += f" · {ratio_basis}{' 보정 적용' if ask_ratio_applied else ''}"
        if ask_only_factor is not None:
            base_basis += f" · 판매중 호가 전용 보정 {ask_only_factor:.2f}×"
    else:
        if rarity == "CHEAP_NOBRAND":
            base_basis = (
                f"보세 체감가 (품목·소재·디자인·상태 반영) · {nobrand_formula_basis}"
            )
        else:
            base_basis = f"국내 표본 부족 · 글로벌 AI 추정가 {market_price:,}원"
    avg_days = (
        f" · 평균 {learned_avg_days_to_sell:.1f}일"
        if isinstance(learned_avg_days_to_sell, int | float)
        and not isinstance(learned_avg_days_to_sell, bool)
        and math.isfinite(float(learned_avg_days_to_sell))
        else ""
    )
    historical_price_basis = (
        f" · 과거 중앙값 {learned_historical_median_krw:,}원"
        if isinstance(learned_historical_median_krw, int)
        and not isinstance(learned_historical_median_krw, bool)
        and learned_historical_median_krw > 0
        else ""
    )
    if retail_price is None:
        retail_basis = "신품 참고가 없음 · 상한 캡/저평가 보정 미적용"
    else:
        cap_ratio = 0.85 if grade in {"S", "A+"} else 0.75
        cap_price = int(retail_price * cap_ratio // 1_000) * 1_000
        anchor_action = (
            "저평가 의심 하한 보호 및 수동 검토"
            if anchor_warning == "신품 참고가 대비 과도한 저평가 의심"
            else "저평가 보정 미발동"
        )
        retail_basis = (
            f"신품 참고가 {retail_price:,}원 · 상한 {cap_ratio:.0%} "
            f"({cap_price:,}원) · {anchor_action}"
        )
        if anchor_warning:
            retail_basis += f" · {anchor_warning}"

    apply_vintage_protection = (
        not sufficient_market_samples
        and (rarity == "MANIAC_VINTAGE" or tier == "HIGH_END")
    )
    if rarity == "CHEAP_NOBRAND":
        minimum_price = MINIMUM_RECOMMENDED_PRICE_KRW
    elif sufficient_market_samples:
        minimum_price = MINIMUM_STANDARD_PRICE_KRW
    elif tier in {"MAINSTREAM", "HIGH_END"}:
        minimum_price = 15_000
    else:
        minimum_price = 10_000
    vintage_floor = (
        protect_vintage_price(0, vintage_tier) if apply_vintage_protection else 0
    )
    effective_floor = max(minimum_price, vintage_floor) if price > 0 else 0
    if price > 0:
        protected_price = (
            protect_vintage_price(round(price), vintage_tier)
            if apply_vintage_protection
            else round(price)
        )
        price = max(protected_price, minimum_price, vintage_floor)
    if retail_price is not None:
        cap_ratio = 0.85 if grade in {"S", "A+"} else 0.75
        cap = int(retail_price * cap_ratio // 1_000) * 1_000
        if cap >= effective_floor:
            price = min(price, cap)
        elif effective_floor > 0:
            anchor_warning = anchor_warning or "RETAIL_CAP_CONFLICTS_WITH_VINTAGE_FLOOR"
    recommended = _round_to_thousand(price)
    if retail_price is not None:
        cap = int(retail_price * (0.85 if grade in {"S", "A+"} else 0.75) // 1_000) * 1_000
        if cap >= effective_floor:
            recommended = min(recommended, cap)

    pricing_steps: tuple[dict[str, object], ...] = (
        {
            "stage": "기준가",
            "basis": base_basis,
            "amount_krw": int(market_price),
        },
        {
            "stage": "사이즈 유동성",
            "basis": f"사이즈 {size or '미지정'} · 계수 {factor:.2f}×",
            "amount_krw": int(round(size_adjusted_price)),
        },
        {
            "stage": "계절성 · 3-Tier",
            "basis": (
                f"{tier_labels[tier]} × {season_labels[season_status]} · "
                f"계수 {multiplier:.2f}×"
            ),
            "amount_krw": int(round(seasonal_adjusted_price)),
        },
        {
            "stage": "자체 판매학습",
            "basis": (
                f"계수 {safe_learned_multiplier:.2f}× · "
                f"표본 {safe_sample_count}건{avg_days}{historical_price_basis} · "
                f"기준 {learned_basis or 'none'}"
            ),
            "amount_krw": int(round(learned_adjusted_price)),
        },
        {
            "stage": "신품가 앵커",
            "basis": retail_basis,
            "amount_krw": int(round(price)),
        },
        {
            "stage": "하한선 · 반올림",
            "basis": (
                (
                    f"CHEAP_NOBRAND · 최저 {minimum_price:,}원 · 빈티지 하한 미적용"
                    if rarity == "CHEAP_NOBRAND"
                    else (
                        f"국내 시세 충분({estimate.sample_count}건) → "
                        "고정 빈티지 하한 미적용 · 시장가 우선 · 최소 5,000원"
                        if sufficient_market_samples
                        else (
                            f"국내 표본 부족({estimate.sample_count}건) · "
                            f"기본 하한 {minimum_price:,}원 · "
                            f"빈티지 보호 하한 {vintage_floor:,}원"
                            if apply_vintage_protection
                            else (
                                f"국내 표본 부족({estimate.sample_count}건) · "
                                f"기본 하한 {minimum_price:,}원"
                            )
                        )
                    )
                )
                + " · 최종 1,000원 단위 반올림"
            ),
            "amount_krw": recommended,
        },
    )

    return PricingEngineV2Result(
        recommended_krw=recommended,
        market_price_krw=market_price,
        market_tier=tier,
        visual_condition_grade=grade,
        garment_season=season_value,
        season_status=season_status,
        size_liquidity_factor=factor,
        retail_price_krw=retail_price,
        defer_markdown_until_season=defer_markdown,
        percentile_used=percentile,
        retail_anchor_warning=anchor_warning,
        learned_multiplier=safe_learned_multiplier,
        learned_sample_count=safe_sample_count,
        learned_avg_days_to_sell=(
            learned_avg_days_to_sell
            if isinstance(learned_avg_days_to_sell, int | float)
            and not isinstance(learned_avg_days_to_sell, bool)
            and math.isfinite(float(learned_avg_days_to_sell))
            else None
        ),
        learned_basis=str(learned_basis or "none"),
        learned_historical_median_krw=(
            learned_historical_median_krw
            if isinstance(learned_historical_median_krw, int)
            and not isinstance(learned_historical_median_krw, bool)
            and learned_historical_median_krw > 0
            else None
        ),
        ask_to_sold_ratio=ask_ratio,
        pricing_steps=pricing_steps,
    )


@runtime_checkable
class _RetailHttpTransport(Protocol):
    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        ...


class PublicWebRetailPriceClient:
    """Bounded public-web new-price lookup; network failures degrade to ``None``."""

    SEARCH_URL = "https://www.google.com/search"

    def __init__(self, *, transport: _RetailHttpTransport | None = None) -> None:
        self._transport = transport or UrllibHttpTransport(
            timeout_seconds=RETAIL_REQUEST_TIMEOUT_SECONDS
        )
        self._failure_count = 0
        self._cooldown_until = 0.0
        self._lock = threading.Lock()

    def get_retail_price(
        self,
        *,
        brand: str,
        product: str,
        category: str = "",
        style_code: str = "",
        model_line: str = "",
    ) -> int | None:
        if not brand.strip() or not product.strip():
            return None
        with self._lock:
            if self._cooldown_until > time.monotonic():
                return None
        query = " ".join(
            part.strip()
            for part in (brand, model_line, style_code, product, category, "정가")
            if part.strip()
        )
        url = f"{self.SEARCH_URL}?{urlencode({'q': query})}"
        try:
            html = self._transport.get_text(
                url,
                headers={
                    "User-Agent": "Mozilla/5.0 (compatible; NinetyNineOS/2.1)",
                    "Accept": "text/html,application/xhtml+xml",
                    "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
                },
                timeout_sec=RETAIL_REQUEST_TIMEOUT_SECONDS,
            )
        except Exception:
            with self._lock:
                self._failure_count += 1
                if self._failure_count >= RETAIL_CIRCUIT_BREAKER_FAILURES:
                    self._cooldown_until = (
                        time.monotonic() + RETAIL_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            return None
        html = unescape(html)
        marked_prices = re.findall(
            r"(?:정가|소비자가|출고가|공식몰|신품가)[^0-9]{0,40}"
            r"([0-9][0-9,]{3,})\s*원",
            html,
            flags=re.IGNORECASE,
        )
        prices = [
            parsed
            for value in marked_prices
            if (parsed := parse_price(value)) is not None and parsed >= 10_000
        ]
        if not prices:
            with self._lock:
                self._failure_count += 1
                if self._failure_count >= RETAIL_CIRCUIT_BREAKER_FAILURES:
                    self._cooldown_until = (
                        time.monotonic() + RETAIL_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            return None
        with self._lock:
            self._failure_count = 0
            self._cooldown_until = 0.0
        return round(statistics.median(prices))


RetailPriceClient = PublicWebRetailPriceClient

__all__ = [
    "GarmentSeason",
    "MarketTier",
    "RarityClass",
    "MINIMUM_RECOMMENDED_PRICE_KRW",
    "PricingEngineV2Result",
    "PublicWebRetailPriceClient",
    "RetailPriceClient",
    "RetailPriceProvider",
    "SeasonStatus",
    "VisualConditionGrade",
    "calculate_price_v2",
    "estimate_nobrand_fair_price_krw",
    "resolve_market_tier",
    "resolve_rarity_class",
    "season_status_for_month",
    "size_liquidity_factor",
]

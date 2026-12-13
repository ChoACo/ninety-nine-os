"""Whole-inventory price verification and metadata/health anomaly auditor (PR-33.2).

Pure domain logic with zero database or UI side effects. Flags:
- PRICE_INVALID: price < 1,000 KRW or not on a 100 KRW step
- PRICE_FIRE_SALE_SUSPECT: suspiciously low / orphaned fire-sale price
- PRICE_OVERPRICED_DRIFT: list price far above AI recommended price
- METADATA_ANOMALY: missing brand, generic category, placeholder title, >40-char title
- STORE_BRAND_LEAK: Ninety-Nine brand tokens inside Damine store copy
- MEDIA_MISSING: zero attached product images
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from nnos.domain.bunjang_validator import (
    BUNJANG_MIN_PRICE_KRW,
    BUNJANG_PRICE_STEP_KRW,
    BUNJANG_TITLE_MAX_LEN,
)

AuditSeverity = Literal["CRITICAL", "WARNING"]
AuditCategory = Literal[
    "PRICE_INVALID",
    "PRICE_FIRE_SALE_SUSPECT",
    "PRICE_OVERPRICED_DRIFT",
    "METADATA_ANOMALY",
    "STORE_BRAND_LEAK",
    "MEDIA_MISSING",
]

_PLACEHOLDER_TITLE_RE = re.compile(
    r"^(?:\[당일발송\]\s*)?(?:\[[^\]]+\]\s*)?(?:상의|하의|아우터|기타|의류|상품|옷)$"
)
_DAMINE_FORBIDDEN_TOKENS: tuple[str, ...] = (
    "나인티나인",
    "NINETY-NINE",
    "NINETYNINE",
    "99 VINTAGE",
)
_OUTERWEAR_KEYWORDS: tuple[str, ...] = (
    "패딩",
    "다운",
    "코트",
    "자켓",
    "재킷",
    "점퍼",
    "무스탕",
    "트렌치",
    "아우터",
)
_HIGH_END_FLOOR_KRW = 18_000
_OUTERWEAR_MAINSTREAM_FLOOR_KRW = 12_000


def _round_100(amount: int) -> int:
    if amount < BUNJANG_MIN_PRICE_KRW:
        return BUNJANG_MIN_PRICE_KRW
    return ((amount + 50) // BUNJANG_PRICE_STEP_KRW) * BUNJANG_PRICE_STEP_KRW


@dataclass(frozen=True, slots=True)
class AuditSkuInput:
    """Minimal projection of one active SKU for deterministic health auditing."""

    sku_id: str
    sku_code: str
    title: str
    brand: str
    category: str
    size: str
    gender_target: str
    base_list_price_krw: int
    description: str = ""
    market_tier: str = "MAINSTREAM"
    ai_recommended_price_krw: int | None = None
    media_count: int = 0
    bunjang_pid: str = ""
    bunjang_hidden: bool = False
    has_cashflow_backup: bool = False


@dataclass(frozen=True, slots=True)
class InventoryAuditFinding:
    """One actionable price/metadata/health issue detected on a SKU."""

    sku_id: str
    sku_code: str
    bunjang_pid: str
    title: str
    brand: str
    category: str
    current_price_krw: int
    ai_recommended_price_krw: int | None
    suggested_price_krw: int | None
    severity: AuditSeverity
    category_code: AuditCategory
    message: str


@dataclass(frozen=True, slots=True)
class InventoryAuditReport:
    """Aggregated audit result across all active SKUs."""

    total_scanned: int
    healthy_count: int
    flagged_sku_count: int
    critical_count: int
    warning_count: int
    counts_by_category: dict[str, int]
    findings: tuple[InventoryAuditFinding, ...]


def audit_single_sku(
    item: AuditSkuInput,
    *,
    store_profile_id: str = "ninety_nine",
) -> tuple[InventoryAuditFinding, ...]:
    """Return all price, metadata, media, and store-isolation findings for one SKU."""
    findings: list[InventoryAuditFinding] = []
    price = int(item.base_list_price_krw or 0)
    ai_price = (
        int(item.ai_recommended_price_krw)
        if isinstance(item.ai_recommended_price_krw, int)
        and not isinstance(item.ai_recommended_price_krw, bool)
        and item.ai_recommended_price_krw > 0
        else None
    )
    tier = str(item.market_tier or "MAINSTREAM").strip().upper()
    category_text = str(item.category or "").strip()
    title_text = str(item.title or "").strip()
    brand_text = str(item.brand or "").strip()
    size_text = str(item.size or "").strip()
    is_outerwear = any(tok in category_text or tok in title_text for tok in _OUTERWEAR_KEYWORDS)

    def _add(
        severity: AuditSeverity,
        category_code: AuditCategory,
        message: str,
        suggested_price_krw: int | None = None,
    ) -> None:
        findings.append(
            InventoryAuditFinding(
                sku_id=item.sku_id,
                sku_code=item.sku_code,
                bunjang_pid=item.bunjang_pid,
                title=title_text or item.sku_code,
                brand=brand_text,
                category=category_text or "기타",
                current_price_krw=price,
                ai_recommended_price_krw=ai_price,
                suggested_price_krw=suggested_price_krw,
                severity=severity,
                category_code=category_code,
                message=message,
            )
        )

    # 1. Invalid price (< 1,000 KRW or non-100 KRW step)
    if price < BUNJANG_MIN_PRICE_KRW:
        suggested = _round_100(ai_price) if ai_price is not None else 10_000
        _add(
            "CRITICAL",
            "PRICE_INVALID",
            f"판매가 {price:,}원이 최소 규격(1,000원) 미만입니다.",
            suggested_price_krw=suggested,
        )
    elif price % BUNJANG_PRICE_STEP_KRW != 0:
        _add(
            "CRITICAL",
            "PRICE_INVALID",
            f"판매가 {price:,}원이 100원 단위가 아닙니다.",
            suggested_price_krw=_round_100(price),
        )
    else:
        # 2. Suspicious low / orphaned fire-sale price
        if ai_price is not None and price < int(ai_price * 0.55) and (ai_price - price) >= 8_000:
            _add(
                "CRITICAL",
                "PRICE_FIRE_SALE_SUSPECT",
                (
                    f"현재가 {price:,}원이 AI 추천가({ai_price:,}원) 대비 "
                    f"{round((1 - price / ai_price) * 100)}% 낮습니다 (급매 잔류·저가 오류 의심)."
                ),
                suggested_price_krw=_round_100(ai_price),
            )
        elif tier == "HIGH_END" and price <= 15_000:
            suggested = _round_100(ai_price) if ai_price is not None else _HIGH_END_FLOOR_KRW
            _add(
                "CRITICAL",
                "PRICE_FIRE_SALE_SUSPECT",
                f"고가(HIGH_END) 티어 상품이 {price:,}원으로 설정되어 있습니다 (급매 잔류 의심).",
                suggested_price_krw=suggested,
            )
        elif tier == "MAINSTREAM" and is_outerwear and price <= 10_000:
            suggested = (
                _round_100(ai_price)
                if ai_price is not None
                else _OUTERWEAR_MAINSTREAM_FLOOR_KRW
            )
            _add(
                "WARNING",
                "PRICE_FIRE_SALE_SUSPECT",
                f"주류(MAINSTREAM) 아우터가 {price:,}원으로 설정되어 있습니다 (저가 확인 필요).",
                suggested_price_krw=suggested,
            )

        # 3. Overpriced drift vs AI recommendation
        if ai_price is not None and price > int(ai_price * 1.50) and (price - ai_price) >= 10_000:
            _add(
                "WARNING",
                "PRICE_OVERPRICED_DRIFT",
                (
                    f"현재가 {price:,}원이 AI 추천가({ai_price:,}원)보다 "
                    f"{round((price / ai_price - 1) * 100)}% 높습니다."
                ),
                suggested_price_krw=_round_100(ai_price),
            )

    # 4. Metadata / AI misanalysis checks
    meta_issues: list[str] = []
    if not title_text or _PLACEHOLDER_TITLE_RE.match(title_text):
        meta_issues.append("상품명이 일반 placeholder 형태입니다")
    elif len(title_text) > BUNJANG_TITLE_MAX_LEN:
        meta_issues.append(f"상품명이 {len(title_text)}자로 번장 40자 제한을 초과합니다")
    if not brand_text:
        meta_issues.append("브랜드 누락")
    if not category_text or category_text == "기타":
        meta_issues.append("카테고리 '기타' 미분류")
    if not size_text:
        meta_issues.append("사이즈 누락")
    if meta_issues:
        severity: AuditSeverity = (
            "CRITICAL"
            if (not title_text or _PLACEHOLDER_TITLE_RE.match(title_text) or len(title_text) > 40)
            else "WARNING"
        )
        _add(severity, "METADATA_ANOMALY", " · ".join(meta_issues))

    # 5. Store brand isolation check (Damine must never leak Ninety-Nine copy)
    if store_profile_id == "damine":
        combined_upper = f"{title_text}\n{item.description}".upper()
        leaked = [tok for tok in _DAMINE_FORBIDDEN_TOKENS if tok in combined_upper]
        if leaked:
            _add(
                "CRITICAL",
                "STORE_BRAND_LEAK",
                f"다미네옷가게 상품에 나인티나인 문구 혼입: {', '.join(leaked)}",
            )

    # 6. Media missing check
    if int(item.media_count or 0) <= 0:
        _add("WARNING", "MEDIA_MISSING", "등록된 로컬 상품 사진이 0장입니다.")

    return tuple(findings)


def audit_inventory_skus(
    items: Sequence[AuditSkuInput],
    *,
    store_profile_id: str = "ninety_nine",
) -> InventoryAuditReport:
    """Audit all active SKUs and produce a prioritized anomaly report."""
    all_findings: list[InventoryAuditFinding] = []
    flagged_sku_ids: set[str] = set()
    counts_by_category: dict[str, int] = {}

    for item in items:
        sku_findings = audit_single_sku(item, store_profile_id=store_profile_id)
        if sku_findings:
            flagged_sku_ids.add(item.sku_id)
            for finding in sku_findings:
                all_findings.append(finding)
                counts_by_category[finding.category_code] = (
                    counts_by_category.get(finding.category_code, 0) + 1
                )

    severity_rank: Mapping[str, int] = {"CRITICAL": 0, "WARNING": 1}
    all_findings.sort(
        key=lambda f: (severity_rank.get(f.severity, 9), f.category_code, f.current_price_krw)
    )
    critical_count = sum(1 for f in all_findings if f.severity == "CRITICAL")
    warning_count = sum(1 for f in all_findings if f.severity == "WARNING")
    total_scanned = len(items)
    return InventoryAuditReport(
        total_scanned=total_scanned,
        healthy_count=max(0, total_scanned - len(flagged_sku_ids)),
        flagged_sku_count=len(flagged_sku_ids),
        critical_count=critical_count,
        warning_count=warning_count,
        counts_by_category=counts_by_category,
        findings=tuple(all_findings),
    )


def extract_ai_recommended_price(attributes: Mapping[str, Any]) -> int | None:
    """Extract positive integer AI recommended price from SKU attributes."""
    for key in (
        "ai_recommended_price_krw",
        "recommended_price_krw",
        "pricing_recommended_krw",
    ):
        raw = attributes.get(key)
        if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
            return raw
    pricing = attributes.get("pricing")
    if isinstance(pricing, Mapping):
        for key in ("recommended_price_krw", "target_price_krw", "final_price_krw"):
            raw = pricing.get(key)
            if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0:
                return raw
    return None

"""Ninety-Nine Vintage catalog copy and vintage-tier pricing guardrails."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from typing import Any

_HEADER = "[ NINETY-NINE VINTAGE ]"
_NOTICE = (
    "[ NOTICE ]\n"
    "• 빈티지 의류 특성상 미세한 사용감이 있을 수 있으니 상세 사진과 택을 함께 확인해 주세요.\n"
    "• 배송비 : 일반 3,500원"
)
_MEASUREMENT_LABELS = {
    "shoulder_cm": "어깨",
    "shoulder": "어깨",
    "chest_cm": "가슴단면",
    "chest": "가슴단면",
    "sleeve_cm": "소매",
    "sleeve": "소매",
    "length_cm": "총장",
    "length": "총장",
    "waist_cm": "허리",
    "waist": "허리",
    "rise_cm": "밑위",
    "thigh_cm": "허벅지",
    "hem_cm": "밑단",
}
_MATERIAL_WORDS = re.compile(
    r"면|코튼|울|모헤어|캐시미어|알파카|나일론|폴리에스터|폴리|레이온|실크|견|"
    r"가죽|레더|구스다운|다운|린넨|마\b|아크릴|스판|데님|소재",
    re.IGNORECASE,
)
_DEFECT_WORDS = re.compile(r"얼룩|오염|구멍|찢김|보풀|마모|파손|뜯김|지퍼 고장")
_NEGATED_DEFECT = re.compile(
    r"(?:얼룩|오염|구멍|찢김|보풀|마모|파손|뜯김)\s*(?:없음|없습니다|없어요|미확인)"
)

SEMI_VINTAGE_MIN_PRICE_KRW = 30_000
ARCHIVE_MIN_PRICE_KRW = 50_000


def protect_vintage_price(price_krw: int, vintage_tier: object) -> int:
    """Prevent AI suggestions from pricing identified vintage/archive pieces as low-cost used."""
    tier = str(vintage_tier or "standard").strip().casefold()
    floor = {
        "semi_vintage": SEMI_VINTAGE_MIN_PRICE_KRW,
        "archive": ARCHIVE_MIN_PRICE_KRW,
    }.get(tier, 0)
    return max(int(price_krw), floor)


def _measurement_text(measurements: Mapping[str, Any] | None) -> str:
    if not isinstance(measurements, Mapping):
        return ""
    values: list[str] = []
    for key, label in _MEASUREMENT_LABELS.items():
        value = measurements.get(key)
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            continue
        item = f"{label} {value:g}cm"
        if item not in values:
            values.append(item)
    return " / ".join(values)


def _editorial_comment(
    comment: object, *, material: str, vintage_tier: str, vintage_signals: Iterable[object]
) -> str:
    text = re.sub(r"\s+", " ", str(comment or "")).strip()
    if not text:
        text = (
            "사진에서 확인되는 실루엣과 디테일이 돋보이는 아이템입니다. "
            "마감과 핏의 균형이 차분한 무드를 완성합니다."
        )
    if not material:
        sentences = re.split(r"(?<=[.!?다요])\s+", text)
        text = " ".join(sentence for sentence in sentences if not _MATERIAL_WORDS.search(sentence))
    text = re.sub(
        r"(?:편하게 착용하기 좋은 기본템|다양한 스타일에 매치하기 좋습니다|"
        r"색상은[^.!?。]*[.!?。]?)",
        "",
        text,
    )
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        text = (
            "사진에서 확인되는 실루엣과 디테일이 돋보이는 아이템입니다. "
            "마감과 핏의 균형이 차분한 무드를 완성합니다."
        )

    signals = [
        str(item).strip()
        for item in vintage_signals
        if str(item).strip() and (material or not _MATERIAL_WORDS.search(str(item)))
    ]
    if vintage_tier in {"semi_vintage", "archive"} and signals:
        evidence = ", ".join(signals[:2])
        sentence = (
            f"{evidence}에서 확인되는 연식과 디테일이 "
            "이 아이템의 빈티지 무드를 선명하게 보여줍니다."
        )
        if sentence not in text:
            text = f"{text} {sentence}".strip()
    sentences = [part.strip() for part in re.split(r"(?<=[.!?다요])\s+", text) if part.strip()]
    return " ".join(sentences[:3])


def format_ninety_nine_description(
    *,
    brand: object,
    size: object,
    condition: object,
    material: object = "",
    measurements: Mapping[str, Any] | None = None,
    check: object = "",
    item_comment: object = "",
    vintage_tier: object = "standard",
    vintage_signals: Iterable[object] = (),
) -> str:
    """Build the shop's listing template, emitting material/measurements only when verified."""
    existing = str(item_comment or "").strip()
    if existing.startswith(_HEADER) and "[ ITEM COMMENT ]" in existing and "[ NOTICE ]" in existing:
        return existing
    material_text = str(material or "").strip()
    tier = str(vintage_tier or "standard").strip().casefold()
    signals = tuple(vintage_signals)
    comment = _editorial_comment(
        item_comment,
        material=material_text,
        vintage_tier=tier,
        vintage_signals=signals,
    )
    lines = [
        _HEADER,
        "",
        f"• Brand : {str(brand or '확인 필요').strip()}",
        f"• Size : {str(size or '확인 필요').strip()}",
        f"• Condition : {str(condition or '확인 필요').strip()}",
    ]
    if material_text:
        lines.append(f"• Material : {material_text}")
    measured_text = _measurement_text(measurements)
    if measured_text:
        lines.append(f"• Measurements : {measured_text}")
    check_text = str(check or "").strip()
    remaining_check = _NEGATED_DEFECT.sub("", check_text)
    if check_text and _DEFECT_WORDS.search(remaining_check):
        lines.append(f"• Check : {check_text}")
    lines.extend(("", "[ ITEM COMMENT ]", comment, "", _NOTICE))
    return "\n".join(lines)


__all__ = [
    "ARCHIVE_MIN_PRICE_KRW",
    "SEMI_VINTAGE_MIN_PRICE_KRW",
    "format_ninety_nine_description",
    "protect_vintage_price",
]

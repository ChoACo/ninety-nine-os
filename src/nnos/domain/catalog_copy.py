"""Ninety-Nine Vintage catalog copy and vintage-tier pricing guardrails."""

from __future__ import annotations

import os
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
    r"가죽|레더|구스다운|다운|린넨|마\b|아크릴|스판|데님|소재|"
    r"cotton|wool|mohair|cashmere|alpaca|nylon|polyester|rayon|silk|leather|linen",
    re.IGNORECASE,
)
_DEFECT_WORDS = re.compile(r"얼룩|오염|구멍|찢김|보풀|마모|파손|뜯김|지퍼 고장")
_NEGATED_DEFECT = re.compile(
    r"(?:얼룩|오염|구멍|찢김|보풀|마모|파손|뜯김)\s*(?:없음|없습니다|없어요|미확인)"
)
_FORBIDDEN_COPY = re.compile(
    r"모델|사진상으로\s*확인되는\s*부분은\s*없으나|"
    r"중고\s*의류\s*특성상\s*사용감이\s*있을\s*수\s*있습니다|"
    r"\b(?:19|20)\d{2}\s*년대\s*(?:제품|아이템|상품)?\s*(?:으로|로|의)"
    r"|\b(?:19|20)\d{2}\s*년대\s*(?:제품|아이템|상품)"
    ,
    re.IGNORECASE,
)
_TAG_INVALID = re.compile(r"[^0-9A-Za-z가-힣]")
_ITEM_TERMS = (
    "플리츠스커트", "플리츠 스커트", "플리츠", "블라우스", "반팔티셔츠", "반팔 티셔츠",
    "긴팔티셔츠", "긴팔 티셔츠", "티셔츠", "맨투맨", "후드집업", "후드티", "셔츠",
    "니트", "가디건", "울자켓", "자켓", "재킷", "코트", "패딩", "바람막이",
    "데님팬츠", "청바지", "팬츠", "슬랙스", "스커트", "원피스", "가방", "운동화",
)
_STYLE_TERMS = (
    "스트라이프", "체크", "프릴", "자수", "레이스", "리본", "플라워", "데님", "울", "코튼",
)


def _tag(value: object) -> str:
    return _TAG_INVALID.sub("", str(value or "").strip().lstrip("#"))[:9]


def build_bunjang_hashtags(
    *,
    brand: object = "",
    category: object = "",
    title: object = "",
    material: object = "",
    features: Iterable[object] = (),
    gender_target: object = "",
    hashtags: object = (),
) -> list[str]:
    """Return five normalized, ordered Bunjang search tags from SKU evidence."""
    category_text = f"{category} {title}".casefold()
    raw_brand = str(brand or "").strip()
    brand_parts = [part.strip() for part in re.split(r"[/|]", raw_brand) if part.strip()]
    feature_text = " ".join(str(item or "") for item in features or ())
    source_tags = (
        re.split(r"[,\s]+", str(hashtags))
        if isinstance(hashtags, str)
        else [str(item) for item in hashtags]
        if isinstance(hashtags, Iterable)
        else []
    )
    candidates: list[str] = []
    # Priority 1: confirmed brand spellings.
    candidates.extend(brand_parts)
    # Priority 2: the actual item/category, preferring specific item terms.
    candidates.extend(
        term.replace(" ", "")
        for term in _ITEM_TERMS
        if term.casefold() in category_text
    )
    # Priority 3: visible details and confirmed material/feature terms.
    details = f"{material} {feature_text} {' '.join(source_tags)}"
    candidates.extend(
        term.replace(" ", "")
        for term in _STYLE_TERMS
        if term.casefold() in details.casefold()
    )
    target = str(getattr(gender_target, "value", gender_target) or "").upper()
    candidates.extend(
        {
            "WOMEN": ("여성빈티지", "데일리룩"),
            "KIDS": ("키즈빈티지", "키즈룩"),
            "MEN": ("남성빈티지", "데일리룩"),
            "UNISEX": ("유니섹스", "데일리룩"),
        }.get(target, ("빈티지", "데일리룩"))
    )
    # AI-provided candidates supplement evidence but never displace the audience tag.
    candidates.extend(source_tags)
    # Priority 5: broad styling/seasonal discovery terms fill any remaining slots.
    candidates.extend(("봄코디", "간절기", "빈티지", "구제", "데일리룩"))
    result: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        cleaned = _tag(candidate)
        key = cleaned.casefold()
        if cleaned and key not in seen:
            result.append(cleaned)
            seen.add(key)
        if len(result) == 5:
            break
    return result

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
    text = _clean_editorial_text(comment)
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
        existing_sentences = [
            part.strip()
            for part in re.split(r"(?<=[.!?다요])\s+", text)
            if part.strip()
        ]
        text = existing_sentences[0] if existing_sentences else text
        evidence = ", ".join(signals[:2])
        sentence = (
            f"{evidence}에서 확인되는 연식과 디테일이 "
            "이 아이템의 빈티지 무드를 선명하게 보여줍니다."
        )
        if sentence not in text:
            text = f"{text} {sentence}".strip()
    sentences = [part.strip() for part in re.split(r"(?<=[.!?다요])\s+", text) if part.strip()]
    if len(sentences) == 1:
        sentences.append("정돈된 마감이 디자인의 인상을 차분하게 완성합니다.")
    return " ".join(sentences[:2])


def _clean_editorial_text(value: object) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    # Remove a complete sentence containing prohibited speculation/template copy.
    text = re.sub(
        r"[^.!?。]*?(?:모델|사진상으로\s*확인되는\s*부분은\s*없으나|"
        r"중고\s*의류\s*특성상\s*사용감이\s*있을\s*수\s*있습니다|"
        r"(?:19|20)\d{2}\s*년대)[^.!?。]*[.!?。]?",
        " ",
        text,
        flags=re.IGNORECASE,
    )
    text = _FORBIDDEN_COPY.sub("", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _styling_copy(value: object) -> str:
    text = _clean_editorial_text(value)
    if not text:
        text = "데님 팬츠와 심플한 이너를 매치하면 디테일이 자연스럽게 살아납니다."
    sentences = [part.strip() for part in re.split(r"(?<=[.!?다요])\s+", text) if part.strip()]
    return " ".join(sentences[:2])


def format_ninety_nine_description(
    *,
    brand: object,
    size: object,
    condition: object,
    material: object = "",
    measurements: Mapping[str, Any] | None = None,
    check: object = "",
    item_comment: object = "",
    styling_comment: object = "",
    vintage_tier: object = "standard",
    vintage_signals: Iterable[object] = (),
    plain_mode: bool | None = None,
) -> str:
    """Build the shop's listing template, emitting material/measurements only when verified.

    ``plain_mode`` removes the shop header and shipping notice. When left as
    ``None``, the ``NNOS_PLAIN_DESCRIPTION=1`` environment selects plain mode.
    """
    plain = (
        plain_mode
        if plain_mode is not None
        else os.environ.get("NNOS_PLAIN_DESCRIPTION", "").strip() == "1"
    )
    existing = str(item_comment or "").strip()
    wrapped_description = (
        "[ ITEM COMMENT ]" in existing
        and "[ STYLING ]" in existing
        and (
            (existing.startswith(_HEADER) and "[ NOTICE ]" in existing)
            or existing.startswith("• Brand :")
        )
    )
    if wrapped_description:
        item_match = re.search(
            r"\[ ITEM COMMENT \]\s*\n(.*?)(?=\n\s*\[ STYLING \])",
            existing,
            flags=re.DOTALL,
        )
        styling_match = re.search(
            r"\[ STYLING \]\s*\n(.*?)(?=\n\s*\[ NOTICE \]|\Z)",
            existing,
            flags=re.DOTALL,
        )
        if item_match:
            item_comment = item_match.group(1).strip()
        if styling_match:
            styling_comment = styling_match.group(1).strip()
        if not material:
            material_match = re.search(r"(?im)^• Material : (.+)$", existing)
            if material_match:
                material = material_match.group(1).strip()
        check_match = re.search(r"(?im)^• Check : (.+)$", existing)
        if not check and check_match:
            check = check_match.group(1).strip()
    material_text = str(material or "").strip()
    tier = str(vintage_tier or "standard").strip().casefold()
    signals = tuple(vintage_signals)
    comment = _editorial_comment(
        item_comment,
        material=material_text,
        vintage_tier=tier,
        vintage_signals=signals,
    )
    lines: list[str] = []
    if not plain:
        lines.extend((_HEADER, ""))
    lines.extend(
        (
            f"• Brand : {str(brand or '확인 필요').strip()}",
            f"• Size : {str(size or '확인 필요').strip()}",
            f"• Condition : {str(condition or '확인 필요').strip()}",
        )
    )
    if material_text:
        lines.append(f"• Material : {material_text}")
    measured_text = _measurement_text(measurements)
    if measured_text:
        lines.append(f"• Measurements : {measured_text}")
    check_text = str(check or "").strip()
    remaining_check = _NEGATED_DEFECT.sub("", check_text)
    if check_text and _DEFECT_WORDS.search(remaining_check):
        lines.append(f"• Check : {check_text}")
    styling = _styling_copy(styling_comment)
    lines.extend(("", "[ ITEM COMMENT ]", comment, "", "[ STYLING ]", styling))
    if not plain:
        lines.extend(("", _NOTICE))
    return "\n".join(lines)


__all__ = [
    "ARCHIVE_MIN_PRICE_KRW",
    "SEMI_VINTAGE_MIN_PRICE_KRW",
    "build_bunjang_hashtags",
    "format_ninety_nine_description",
    "protect_vintage_price",
]

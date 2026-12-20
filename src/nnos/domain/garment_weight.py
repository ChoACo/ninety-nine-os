"""Pure domain garment weight estimation for 5,000 KRW/kg sourcing-cost floor."""

from __future__ import annotations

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
_LIGHT_OUTERWEAR_TOKENS = (
    "자켓",
    "재킷",
    "점퍼",
    "바람막이",
    "블레이저",
    "플리스",
    "집업",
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


def estimate_garment_weight_kg(category: str, title: str) -> float:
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


__all__ = ["estimate_garment_weight_kg"]

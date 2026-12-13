"""Deterministic Bunjang listing validation, title trimming, and tag normalization."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

BUNJANG_TITLE_MAX_LEN = 40
BUNJANG_MIN_PRICE_KRW = 1_000
BUNJANG_PRICE_STEP_KRW = 100
BUNJANG_MAX_TAGS = 5
BUNJANG_MAX_IMAGES = 12

_WHITESPACE_RE = re.compile(r"\s+")
_DAMINE_FORBIDDEN_BRAND_TOKENS = ("NINETY-NINE", "NINETY NINE", "나인티나인")


@dataclass(frozen=True, slots=True)
class BunjangValidationResult:
    """Pre-flight validation outcome for a Bunjang listing payload."""

    ok: bool
    errors: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()

    @property
    def summary_text(self) -> str:
        if self.errors:
            return " · ".join(self.errors)
        if self.warnings:
            return " · ".join(self.warnings)
        return "번장 등록/수정 규격 적합"


def trim_bunjang_title(title: str, *, max_len: int = BUNJANG_TITLE_MAX_LEN) -> str:
    """Trim a Bunjang title cleanly to ``max_len`` characters without breaking word tokens."""
    normalized = _WHITESPACE_RE.sub(" ", str(title or "").strip())
    if len(normalized) <= max_len:
        return normalized
    words = normalized.split(" ")
    kept: list[str] = []
    for word in words:
        candidate = " ".join([*kept, word])
        if len(candidate) <= max_len:
            kept.append(word)
        else:
            break
    if kept:
        return " ".join(kept)
    return normalized[:max_len].rstrip()


def normalize_bunjang_tags(
    raw_tags: Sequence[str] | str,
    *,
    max_tags: int = BUNJANG_MAX_TAGS,
) -> list[str]:
    """Deduplicate and clean Bunjang hashtags (strip leading '#', enforce max count)."""
    items = (
        raw_tags.split(",")
        if isinstance(raw_tags, str)
        else list(raw_tags or ())
    )
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in items:
        token = str(item or "").strip().lstrip("#").strip()
        if not token:
            continue
        key = token.casefold()
        if key in seen:
            continue
        seen.add(key)
        cleaned.append(token[:20])
        if len(cleaned) >= max_tags:
            break
    return cleaned


def validate_bunjang_listing(
    *,
    title: str,
    price_krw: int,
    tags: Sequence[str] | str = (),
    media_paths: Sequence[Path | str] = (),
    update_images: bool = False,
    plain_description: bool = False,
    description: str = "",
) -> BunjangValidationResult:
    """Validate Bunjang Proshop hard rules before opening Chrome CDP."""
    errors: list[str] = []
    warnings: list[str] = []

    clean_title = str(title or "").strip()
    if not clean_title:
        errors.append("상품명이 비어 있습니다")
    elif len(clean_title) > BUNJANG_TITLE_MAX_LEN:
        errors.append(
            f"제목 {len(clean_title)}자 (최대 {BUNJANG_TITLE_MAX_LEN}자 초과)"
        )

    if not isinstance(price_krw, int) or isinstance(price_krw, bool):
        errors.append("가격이 숫자가 아닙니다")
    elif price_krw < BUNJANG_MIN_PRICE_KRW:
        errors.append(f"가격 {price_krw:,}원 (최소 {BUNJANG_MIN_PRICE_KRW:,}원)")
    elif price_krw % BUNJANG_PRICE_STEP_KRW != 0:
        errors.append(
            f"가격 {price_krw:,}원 ({BUNJANG_PRICE_STEP_KRW}원 단위만 가능)"
        )

    raw_tag_list = (
        [t.strip() for t in tags.split(",") if t.strip()]
        if isinstance(tags, str)
        else [str(t).strip() for t in (tags or ()) if str(t).strip()]
    )
    if len(raw_tag_list) > BUNJANG_MAX_TAGS:
        warnings.append(
            f"태그 {len(raw_tag_list)}개 (번장 최대 {BUNJANG_MAX_TAGS}개 권장)"
        )

    if update_images:
        if not media_paths:
            errors.append("반영할 이미지가 없습니다")
        else:
            missing = [str(p) for p in media_paths if not Path(p).is_file()]
            if missing:
                errors.append(f"이미지 파일 누락 {len(missing)}건")
            if len(media_paths) > BUNJANG_MAX_IMAGES:
                warnings.append(
                    f"이미지 {len(media_paths)}장 (최대 {BUNJANG_MAX_IMAGES}장까지 반영)"
                )

    if plain_description and description:
        upper_desc = description.upper()
        if any(token in upper_desc for token in _DAMINE_FORBIDDEN_BRAND_TOKENS):
            warnings.append("다미네옷가게 설명에 나인티나인 문구 포함됨")

    return BunjangValidationResult(
        ok=not errors,
        errors=tuple(errors),
        warnings=tuple(warnings),
    )


__all__ = [
    "BUNJANG_MAX_IMAGES",
    "BUNJANG_MAX_TAGS",
    "BUNJANG_MIN_PRICE_KRW",
    "BUNJANG_PRICE_STEP_KRW",
    "BUNJANG_TITLE_MAX_LEN",
    "BunjangValidationResult",
    "normalize_bunjang_tags",
    "trim_bunjang_title",
    "validate_bunjang_listing",
]

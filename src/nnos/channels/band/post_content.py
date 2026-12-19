"""Canonical two-line body formatting for BAND posts."""

from __future__ import annotations

import re
from collections.abc import Mapping

from nnos.domain.entities import Sku

_LEADING_CASHFLOW_TAGS = re.compile(r"^(?:\s*\[(?:당일발송|급매)\])+\s*", re.IGNORECASE)
_LEADING_CATEGORY_BREADCRUMB_RE = re.compile(
    r"^(?:[가-힣A-Za-z0-9/\s]{1,24}\s*>\s*)+(?:\s*[가-힣A-Za-z0-9/]+\s+){0,3}(?=\[)"
)
_TRAILING_SEO_SUFFIX_RE = re.compile(
    r"(?:\s+(?:맨투맨/스웨트셔츠|셔츠/블라우스|티셔츠/카라티|니트/스웨터|바지/팬츠|아우터/점퍼|"
    r"남성\s*의류|여성\s*의류|아동\s*의류|유아\s*의류|캐주얼\s*셔츠|여름\s*골프웨어))+\s*$"
)
_TRAILING_DUP_CAT_WORDS = ("상의", "아우터", "하의", "바지", "패딩", "니트", "폴로티셔츠", "반팔티")
_NO_BRAND_TOKENS_RE = re.compile(
    r"(?:^|(?<=[\s\]/\-·]))"
    r"(?:노\s*브랜드|무\s*브랜드|브랜드\s*미상|no[\s\-_]*brand|unbranded)"
    r"(?=$|[\s\[/\-·,])",
    re.IGNORECASE,
)
_NO_BRAND_EXACT = frozenset(
    {
        "",
        "노브랜드",
        "노 브랜드",
        "무브랜드",
        "무 브랜드",
        "브랜드미상",
        "브랜드 미상",
        "nobrand",
        "no brand",
        "no-brand",
        "no_brand",
        "unbranded",
        "none",
        "unknown",
        "n/a",
        "-",
    }
)


def is_no_brand(brand: object) -> bool:
    """Return ``True`` when ``brand`` represents an unbranded/unknown label."""
    normalized = " ".join(str(brand or "").strip().casefold().split())
    return normalized in _NO_BRAND_EXACT


def strip_no_brand_from_band_title(title: str) -> str:
    """Remove any '노브랜드' / 'NO BRAND' placeholder words from a BAND title."""
    cleaned = _NO_BRAND_TOKENS_RE.sub(" ", str(title or ""))
    # Clean stray punctuation left behind when stripping a brand token
    cleaned = re.sub(r"\s*[/·]\s*(?=[/·]|$)", " ", cleaned)
    return " ".join(cleaned.split()).strip()


def strip_category_breadcrumbs_from_title(title: str) -> str:
    """Remove Bunjang SEO category breadcrumbs/suffixes from product titles."""
    cleaned = " ".join(str(title or "").split()).strip()
    if not cleaned:
        return ""
    cleaned = _LEADING_CATEGORY_BREADCRUMB_RE.sub("", cleaned).strip()
    for _ in range(3):
        prev = cleaned
        cleaned = _TRAILING_SEO_SUFFIX_RE.sub("", cleaned).strip()
        for word in _TRAILING_DUP_CAT_WORDS:
            if cleaned.endswith(f" {word}"):
                prefix = cleaned[: -len(word) - 1].strip()
                if word in prefix or (word == "상의" and any(k in prefix for k in ("티셔츠", "셔츠", "맨투맨", "후드", "니트", "자켓", "가디건", "블라우스"))):
                    cleaned = prefix
        if cleaned == prev:
            break
    return " ".join(cleaned.split()).strip()


def clean_band_title(title: str, attributes: Mapping[str, object] | None = None) -> str:
    """Prefer the saved original title, strip urgent tags, category breadcrumbs, and '노브랜드'."""
    attrs = attributes or {}
    backup = attrs.get("cashflow_backup")
    backup_title = backup.get("title") if isinstance(backup, Mapping) else None
    source = backup_title if isinstance(backup_title, str) and backup_title.strip() else title
    clean = _LEADING_CASHFLOW_TAGS.sub("", source).strip()
    clean = strip_category_breadcrumbs_from_title(clean)
    return strip_no_brand_from_band_title(clean)


def band_post_body(sku: Sku, price_krw: int) -> str:
    """Return the canonical BAND body: clean product title and formatted price."""
    return f"{clean_band_title(sku.title, sku.attributes)}\n{int(price_krw):,}"


__all__ = [
    "band_post_body",
    "clean_band_title",
    "is_no_brand",
    "strip_category_breadcrumbs_from_title",
    "strip_no_brand_from_band_title",
]

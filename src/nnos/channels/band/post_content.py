"""Canonical two-line body formatting for BAND posts."""

from __future__ import annotations

import re
from collections.abc import Mapping

from nnos.domain.entities import Sku

_LEADING_CASHFLOW_TAGS = re.compile(r"^(?:\s*\[(?:당일발송|급매)\])+\s*", re.IGNORECASE)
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


def clean_band_title(title: str, attributes: Mapping[str, object] | None = None) -> str:
    """Prefer the saved original title, strip urgent tags and '노브랜드'."""
    attrs = attributes or {}
    backup = attrs.get("cashflow_backup")
    backup_title = backup.get("title") if isinstance(backup, Mapping) else None
    source = backup_title if isinstance(backup_title, str) and backup_title.strip() else title
    clean = _LEADING_CASHFLOW_TAGS.sub("", source).strip()
    return strip_no_brand_from_band_title(clean)


def band_post_body(sku: Sku, price_krw: int) -> str:
    """Return the canonical BAND body: clean product title and formatted price."""
    return f"{clean_band_title(sku.title, sku.attributes)}\n{int(price_krw):,}"


__all__ = [
    "band_post_body",
    "clean_band_title",
    "is_no_brand",
    "strip_no_brand_from_band_title",
]

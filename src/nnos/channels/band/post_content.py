"""Canonical two-line body formatting for BAND posts."""

from __future__ import annotations

import re
from collections.abc import Mapping

from nnos.domain.entities import Sku

_LEADING_CASHFLOW_TAGS = re.compile(r"^(?:\s*\[(?:당일발송|급매)\])+\s*", re.IGNORECASE)


def clean_band_title(title: str, attributes: Mapping[str, object]) -> str:
    """Prefer the saved original title and remove urgent tags/line breaks."""
    backup = attributes.get("cashflow_backup")
    backup_title = backup.get("title") if isinstance(backup, Mapping) else None
    source = backup_title if isinstance(backup_title, str) and backup_title.strip() else title
    clean = _LEADING_CASHFLOW_TAGS.sub("", source).strip()
    return " ".join(clean.split())


def band_post_body(sku: Sku, price_krw: int) -> str:
    """Return the canonical BAND body: clean product title and formatted price."""
    return f"{clean_band_title(sku.title, sku.attributes)}\n{int(price_krw):,}"

"""Pure/stateless helpers extracted from analysis_service.py (PR-110)."""

from __future__ import annotations

import os
from typing import Any

from nnos.domain.entities import MediaRole
from nnos.domain.media_order import (
    effective_media,
    sort_media_standard,
    standard_media_sort_orders,
)


def web_anchor_allowed(*, market_tier: str, style_code: str) -> bool:
    """Gate expensive `:online` web-search anchor calls (default: high-end/style-code)."""
    mode = os.environ.get("NNOS_WEB_ANCHOR_MODE", "high_end").strip().lower()
    if mode in {"off", "0", "false", "disabled", "none"}:
        return False
    if mode in {"all", "1", "true", "always"}:
        return True
    normalized_tier = str(market_tier or "").strip().upper()
    if normalized_tier in {"HIGH_END", "LUXURY", "DESIGNER", "PREMIUM"}:
        return True
    return bool(str(style_code or "").strip())


def persist_standard_media_order(repository: Any, sku_id: str) -> None:
    """Persist canonical shot order after a studio render batch."""
    media = repository.list_media(sku_id)
    orders = standard_media_sort_orders(media)
    for item in media:
        sort_order = orders.get(item.media_id)
        if sort_order is not None and item.sort_order != sort_order:
            repository.update_media(item.media_id, sort_order=sort_order)
    refreshed = repository.list_media(sku_id)
    visible = sort_media_standard(effective_media(refreshed))
    primary_id = next(
        (item.media_id for item in visible if item.media_role != MediaRole.STUDIO_VTON),
        None,
    )
    for item in refreshed:
        should_be_primary = item.media_id == primary_id
        if item.is_primary != should_be_primary:
            repository.update_media(item.media_id, is_primary=should_be_primary)


__all__ = ["persist_standard_media_order", "web_anchor_allowed"]

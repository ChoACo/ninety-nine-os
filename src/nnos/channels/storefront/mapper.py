"""Rebuild-proof DTO mappers for Tier-0 Storefront REST API (v2.0.5)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from nnos.channels.base import PublishRequest, SoldSignal
from nnos.domain.enums import ChannelCode


def build_storefront_publish_payload(
    request: PublishRequest,
    *,
    store_slug: str = "ninety-nine",
) -> dict[str, Any]:
    """Serialize ``PublishRequest`` into the canonical OS-to-Storefront JSON schema."""
    sku = request.sku
    title = (request.title_override or sku.title or "").strip()
    description = (request.body_override or sku.description or "").strip()
    raw_tags = sku.attributes.get("tags") if isinstance(sku.attributes, Mapping) else ()
    if isinstance(raw_tags, str):
        tags = [t.strip() for t in raw_tags.split(",") if t.strip()]
    else:
        tags = [str(t).strip() for t in (raw_tags or ()) if str(t).strip()]
    media_files = [str(p.name) for p in request.media_paths]

    return {
        "schema_version": "os-storefront-v1",
        "store_slug": store_slug,
        "idempotency_key": request.idempotency_key,
        "sku_id": sku.sku_id,
        "sku_code": sku.sku_code,
        "content_uid": sku.content_uid,
        "title": title,
        "brand": sku.brand,
        "category": sku.category,
        "gender": (
            sku.gender_target.value
            if hasattr(sku.gender_target, "value")
            else str(sku.gender_target)
        ),
        "size": sku.size,
        "condition": sku.condition_grade,
        "color": sku.color,
        "material": sku.material,
        "measurements": dict(sku.measurements) if isinstance(sku.measurements, Mapping) else {},
        "price_krw": int(request.price_krw),
        "description": description,
        "tags": tags,
        "media_files": media_files,
        "extra": dict(request.extra_payload),
    }


def parse_storefront_sold_signal(
    item: Mapping[str, Any],
    *,
    account_id: str,
) -> SoldSignal | None:
    """Parse a remote storefront sold-order JSON record into a verified ``SoldSignal``."""
    remote_id = str(item.get("remote_listing_id") or item.get("product_id") or "").strip()
    if not remote_id:
        return None
    raw_price = item.get("final_sold_price_krw", item.get("sold_price_krw", 0))
    if isinstance(raw_price, bool):
        return None
    try:
        sold_price = int(raw_price)
    except (TypeError, ValueError):
        return None
    if sold_price < 0:
        return None

    return SoldSignal(
        channel_code=ChannelCode.STOREFRONT,
        account_id=account_id,
        remote_listing_id=remote_id,
        final_sold_price_krw=sold_price,
        sku_id=str(item.get("sku_id") or "").strip() or None,
        sku_code=str(item.get("sku_code") or "").strip() or None,
        content_uid=str(item.get("content_uid") or "").strip() or None,
        remote_url=str(item.get("remote_url") or item.get("url") or "").strip() or None,
        price_source="STOREFRONT_ORDER_API",
        winning_bidder_name=str(item.get("buyer_name") or "").strip(),
        raw_metadata=dict(item),
    )


__all__ = ["build_storefront_publish_payload", "parse_storefront_sold_signal"]

"""Bidirectional bridge between os-server SSOT and ninety-nine-vintage (/api/os/*)."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import mimetypes
import time
from pathlib import Path
from typing import Any

import httpx

from nnos.channels.base import SoldSignal
from nnos.channels.storefront.pulse_emitter import resolve_storefront_sale_mode
from nnos.domain.enums import ChannelCode

logger = logging.getLogger("nnos.channels.storefront.vintage_bridge")


def sign_os_bridge_request(
    raw_body: bytes, secret: str, *, timestamp: int | None = None
) -> dict[str, str]:
    """Generate HMAC-SHA256 + timestamp headers accepted by ninety-nine-vintage /api/os/*."""
    ts = int(time.time()) if timestamp is None else int(timestamp)
    msg = f"{ts}.".encode("ascii") + raw_body
    sig = hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()
    return {
        "X-NNOS-Timestamp": str(ts),
        "X-NNOS-Signature": sig,
        "Content-Type": "application/json",
    }


def upload_media_via_presign(
    *,
    base_url: str,
    hmac_secret: str,
    sku_code: str,
    image_paths: list[Path],
    timeout_sec: float = 20.0,
) -> list[str]:
    """Request R2 presigned PUT URLs from ninety-nine-vintage and upload local images directly."""
    if not image_paths:
        return []
    files_meta = []
    for p in image_paths:
        ctype, _ = mimetypes.guess_type(str(p))
        files_meta.append({"filename": p.name, "content_type": ctype or "image/jpeg"})
    body_bytes = json.dumps(
        {"sku_code": sku_code, "files": files_meta}, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    headers = sign_os_bridge_request(body_bytes, hmac_secret)
    resp = httpx.post(
        f"{base_url.rstrip('/')}/api/os/media/presign",
        content=body_bytes,
        headers=headers,
        timeout=timeout_sec,
    )
    resp.raise_for_status()
    uploads = resp.json().get("uploads") or []
    public_urls: list[str] = []
    for path, slot in zip(image_paths, uploads, strict=False):
        put_url = str(slot.get("upload_url") or "")
        pub_url = str(slot.get("public_url") or "")
        ctype = str(slot.get("content_type") or "image/jpeg")
        if not put_url or not pub_url:
            continue
        put_resp = httpx.put(
            put_url,
            content=path.read_bytes(),
            headers={"Content-Type": ctype},
            timeout=timeout_sec,
        )
        put_resp.raise_for_status()
        public_urls.append(pub_url)
    return public_urls


def build_vintage_product_payload(
    *,
    sku_id: str,
    sku_code: str,
    store_slug: str,
    title: str,
    description: str,
    brand: str,
    category: str,
    category_id: str | None,
    gender: str,
    size_label: str,
    condition_grade: str,
    price_krw: int,
    image_urls: list[str],
    hashtags: list[str] | None = None,
    measurements: dict[str, Any] | None = None,
    explicit_direct_buy: bool = False,
    band_only: bool = False,
) -> dict[str, Any] | None:
    """Build ninety-nine-vintage POST /api/os/products payload honoring Q89 confirmed routing.

    Returns None when item is band_only (must NOT be listed on storefront).
    """
    sale_type = resolve_storefront_sale_mode(
        brand=brand,
        price_krw=price_krw,
        explicit_direct_buy=explicit_direct_buy,
        band_only=band_only,
    )
    if sale_type == "band_only":
        return None
    return {
        "external_sku_id": sku_id,
        "external_sku_code": sku_code,
        "store_slug": store_slug,
        "sale_type": sale_type,  # "fixed" (/shop) or "auction" (/bidding)
        "title": title[:160],
        "enhanced_title": title[:160],
        "description": description[:10000],
        "brand": brand,
        "category": category or "기타",
        "category_id": category_id,
        "gender": gender if gender in {"남성", "여성", "공용"} else "공용",
        "size_label": size_label,
        "condition_grade": condition_grade or "A",
        "starting_price": int(price_krw),
        "fixed_price": int(price_krw) if sale_type == "fixed" else None,
        "image_urls": image_urls,
        "thumbnail_urls": image_urls,
        "hashtags": (hashtags or [])[:8],
        "measurements": measurements or {},
        "ai_enhanced": True,
    }


def handle_vintage_webhook_event(
    *,
    event_type: str,
    store_id: str,
    payload: dict[str, Any],
    cross_channel_lock: Any | None = None,
    notifications: Any | None = None,
) -> dict[str, Any]:
    """Process inbound HMAC-verified ORDER_PAID / ORDER_CANCELLED / ORDER_REFUNDED webhook."""
    ev = str(event_type or "").strip().upper()
    sku_id = str(payload.get("external_sku_id") or payload.get("sku_id") or "").strip() or None
    raw_code = payload.get("external_sku_code") or payload.get("sku_code") or ""
    sku_code = str(raw_code).strip() or None
    remote_id = str(payload.get("product_id") or payload.get("remote_listing_id") or "").strip()
    price_krw = int(payload.get("final_sold_price_krw") or payload.get("price_krw") or 0)

    if ev == "ORDER_PAID":
        locked = False
        conflict = False
        if cross_channel_lock is not None and (sku_id or sku_code or remote_id):
            signal = SoldSignal(
                channel_code=ChannelCode.STOREFRONT,
                account_id="default",
                remote_listing_id=remote_id or str(sku_id or sku_code),
                final_sold_price_krw=max(0, price_krw),
                sku_id=sku_id,
                sku_code=sku_code,
                price_source="VINTAGE_WEBHOOK",
                raw_metadata=dict(payload),
            )
            try:
                outcome = cross_channel_lock.handle_sold_signal(signal)
                locked = outcome.result is not None
                conflict = bool(outcome.duplicate_sale_conflict)
            except Exception as exc:
                logger.warning("Vintage ORDER_PAID lock skipped (%s): %s", sku_id or remote_id, exc)
        return {"handled": True, "action": "sold_lock", "locked": locked, "conflict": conflict}

    if ev in {"ORDER_CANCELLED", "ORDER_REFUNDED"}:
        if notifications is not None:
            notifications.record(
                level="error",
                category="shipment_hold",
                title=f"[출고 보류] 자사몰 결제 취소/환불 ({sku_code or remote_id})",
                message=(
                    f"스토어={store_id} · 주문={payload.get('order_id', '-')} · "
                    "픽업/출고 즉시 보류 및 원장 재입고 복구 필요"
                ),
            )
        return {"handled": True, "action": "shipment_hold_cancelled", "sku_id": sku_id}

    return {"handled": False, "action": "ignored"}

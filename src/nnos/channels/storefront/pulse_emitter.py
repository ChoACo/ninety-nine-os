"""Breathing Storefront (자사몰 숨쉬기 프로젝트) HMAC pulse emitter & Q89 sale-mode router."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger("nnos.channels.storefront.pulse_emitter")

HIGH_END_RARE_BRANDS: frozenset[str] = frozenset(
    {
        "stone island",
        "cp company",
        "c.p. company",
        "acne studios",
        "rick owens",
        "prada",
        "burberry",
        "barbour",
        "moncler",
        "chrome hearts",
        "arc'teryx",
        "arcteryx",
        "maison margiela",
        "margiela",
        "balenciaga",
        "gucci",
        "louis vuitton",
    }
)

_FORBIDDEN_SHIPPING_PHRASES: tuple[str, ...] = (
    "당일발송",
    "당일 발송",
    "당일출고",
    "당일 출고",
    "오늘출발",
    "오늘 출발",
    "4시 전 결제",
    "오후 4시 전",
)


def resolve_storefront_sale_mode(
    *,
    brand: str = "",
    price_krw: int = 0,
    explicit_direct_buy: bool = False,
    explicit_auction: bool = False,
) -> str:
    """Resolve Q89 route: high-end/rare or explicitly designated -> fixed_price (/shop)."""
    norm_brand = str(brand or "").strip().casefold()
    is_high_end_or_rare = (
        any(b in norm_brand for b in HIGH_END_RARE_BRANDS) or int(price_krw or 0) >= 70_000
    )
    if explicit_direct_buy or is_high_end_or_rare:
        return "fixed_price"
    if explicit_auction:
        return "auction"
    return "fixed_price"


def sanitize_pulse_title(title: str) -> str:
    """Strip any forbidden same-day-shipping phrases and ensure PII-free concise title."""
    cleaned = str(title or "").strip()
    for phrase in _FORBIDDEN_SHIPPING_PHRASES:
        cleaned = cleaned.replace(phrase, "")
    return " ".join(cleaned.split())[:160]


def sign_pulse_payload(body_bytes: bytes, secret: str) -> str:
    """Compute HMAC-SHA256 hex digest for os-server -> ninety-nine-vintage internal pulse API."""
    return hmac.new(secret.encode("utf-8"), body_bytes, hashlib.sha256).hexdigest()


@dataclass(frozen=True, slots=True)
class PulsePayload:
    """PII-free real-time activity pulse sent to ninety-nine-vintage."""

    idempotency_key: str
    event_type: str
    channel_label: str
    title: str
    brand: str | None = None
    thumbnail_url: str | None = None
    price_krw: int | None = None
    discount_pct: int | None = None
    product_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "idempotency_key": self.idempotency_key,
            "event_type": self.event_type,
            "channel_label": self.channel_label,
            "title": sanitize_pulse_title(self.title),
            "brand": self.brand,
            "thumbnail_url": self.thumbnail_url,
            "price_krw": self.price_krw,
            "discount_pct": self.discount_pct,
            "product_id": self.product_id,
        }


def emit_storefront_pulse(
    *,
    base_url: str,
    hmac_secret: str,
    payload: PulsePayload,
    timeout_sec: float = 5.0,
) -> tuple[bool, int, str]:
    """Send a single signed PII-free pulse event to ninety-nine-vintage (fail-open)."""
    if not base_url.strip() or not hmac_secret.strip():
        return False, 0, "pulse endpoint or secret not configured"
    url = f"{base_url.rstrip('/')}/api/internal/os-pulse"
    raw = json.dumps(payload.to_dict(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    sig = sign_pulse_payload(raw, hmac_secret)
    try:
        resp = httpx.post(
            url,
            content=raw,
            headers={
                "Content-Type": "application/json",
                "X-NNOS-Signature": sig,
                "X-Idempotency-Key": payload.idempotency_key,
            },
            timeout=timeout_sec,
        )
        return resp.is_success, resp.status_code, resp.text[:200]
    except Exception as exc:
        logger.warning("Breathing Storefront pulse emit failed (fail-open): %s", exc)
        return False, 0, str(exc)

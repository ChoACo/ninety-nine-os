"""Breathing Storefront (자사몰 숨쉬기 프로젝트) HMAC pulse emitter & Q89 sale-mode router."""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import re
import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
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
    band_only: bool = False,
) -> str:
    """Resolve Q89 confirmed routing:
    - High-end/rare brand OR price >= 70,000 KRW OR explicit_direct_buy -> 'fixed' (/shop)
    - Normal items -> NEVER 'fixed' on /shop; channel to 'auction' (/bidding) + Naver Band
      (or 'band_only' when explicitly excluded from storefront auction).
    """
    norm_brand = str(brand or "").strip().casefold()
    is_high_end_or_rare = (
        any(b in norm_brand for b in HIGH_END_RARE_BRANDS) or int(price_krw or 0) >= 70_000
    )
    if explicit_direct_buy or is_high_end_or_rare:
        return "fixed"
    if band_only and not explicit_auction:
        return "band_only"
    return "auction"


_PII_PHONE_RE = re.compile(r"01[016789][-\s]?\d{3,4}[-\s]?\d{4}")
_PII_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PII_HANDLE_RE = re.compile(r"@[\w가-힣.-]{2,30}")
_BACKOFF_STEPS_SEC: tuple[int, ...] = (2, 10, 30, 120, 600)


def sanitize_pulse_title(title: str) -> str:
    """Strip forbidden same-day-shipping phrases and any PII (phone, email, @handle)."""
    cleaned = str(title or "").strip()
    for phrase in _FORBIDDEN_SHIPPING_PHRASES:
        cleaned = cleaned.replace(phrase, "")
    cleaned = _PII_PHONE_RE.sub("", cleaned)
    cleaned = _PII_EMAIL_RE.sub("", cleaned)
    cleaned = _PII_HANDLE_RE.sub("", cleaned)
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


class PulseOutboxStore:
    """SQLite-backed durable outbox for Breathing Storefront pulses with exponential backoff."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode = WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS storefront_pulse_outbox (
                    idempotency_key TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_ts REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    last_error TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def enqueue(self, payload: PulsePayload) -> bool:
        body = json.dumps(payload.to_dict(), ensure_ascii=False, separators=(",", ":"))
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO storefront_pulse_outbox (
                    idempotency_key, payload_json, attempts, next_retry_ts, status
                ) VALUES (?, ?, 0, 0, 'PENDING');
                """,
                (payload.idempotency_key, body),
            )
            return cur.rowcount > 0

    def drain_due(
        self,
        *,
        base_url: str,
        hmac_secret: str,
        limit: int = 20,
        now_ts: float | None = None,
    ) -> dict[str, int]:
        now = time.time() if now_ts is None else now_ts
        sent = 0
        retried = 0
        failed = 0
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT idempotency_key, payload_json, attempts
                FROM storefront_pulse_outbox
                WHERE status = 'PENDING' AND next_retry_ts <= ?
                ORDER BY next_retry_ts ASC
                LIMIT ?;
                """,
                (now, max(1, limit)),
            ).fetchall()
            for r in rows:
                idem = str(r["idempotency_key"])
                raw_dict = json.loads(str(r["payload_json"]))
                attempts = int(r["attempts"] or 0) + 1
                ok, code, msg = emit_storefront_pulse(
                    base_url=base_url,
                    hmac_secret=hmac_secret,
                    payload=PulsePayload(**raw_dict),
                )
                if ok:
                    conn.execute(
                        "UPDATE storefront_pulse_outbox SET status = 'SENT', attempts = ?, "
                        "last_error = '' WHERE idempotency_key = ?;",
                        (attempts, idem),
                    )
                    sent += 1
                elif attempts >= len(_BACKOFF_STEPS_SEC):
                    conn.execute(
                        "UPDATE storefront_pulse_outbox SET status = 'DEAD', attempts = ?, "
                        "last_error = ? WHERE idempotency_key = ?;",
                        (attempts, f"HTTP {code}: {msg}"[:200], idem),
                    )
                    failed += 1
                else:
                    delay = _BACKOFF_STEPS_SEC[min(attempts - 1, len(_BACKOFF_STEPS_SEC) - 1)]
                    conn.execute(
                        "UPDATE storefront_pulse_outbox SET attempts = ?, next_retry_ts = ?, "
                        "last_error = ? WHERE idempotency_key = ?;",
                        (attempts, now + delay, f"HTTP {code}: {msg}"[:200], idem),
                    )
                    retried += 1
        return {"sent": sent, "retried": retried, "failed": failed}

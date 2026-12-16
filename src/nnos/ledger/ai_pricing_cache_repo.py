"""TTL-backed, deterministic cache for hybrid market-pricing AI calls."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from nnos.ledger.connection import LedgerDatabase

COMPARABLE_JUDGE_TTL_SECONDS = 7 * 24 * 60 * 60
WEB_ANCHOR_TTL_SECONDS = 14 * 24 * 60 * 60


def _normalize(value: object) -> str:
    return re.sub(r"[^0-9a-z가-힣]", "", str(value or "").casefold())


def _hash_json(value: object) -> str:
    payload = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class AiPricingCacheRepository:
    """Cache comparable judgments for 7d and web anchors for 14d."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def comparable_key(
        *,
        brand: str,
        model_line: str,
        style_code: str,
        category: str,
        gender_target: str,
        candidates: Sequence[Mapping[str, object]],
        title: str = "",
        ocr_summary: str = "",
        size: str = "",
    ) -> str:
        normalized_candidates = sorted(
            (
                _normalize(item.get("title")),
                price if isinstance(price, int) and not isinstance(price, bool) else 0,
            )
            for item in candidates
            for price in (item.get("price_krw"),)
        )
        return _hash_json(
            {
                "brand": _normalize(brand),
                "model_line": _normalize(model_line),
                "style_code": _normalize(style_code),
                "category": _normalize(category),
                "gender_target": _normalize(gender_target),
                "size": _normalize(size),
                "title": _normalize(title),
                "ocr_summary": _normalize(ocr_summary),
                "candidates": normalized_candidates,
            }
        )

    @staticmethod
    def web_anchor_key(
        *,
        brand: str,
        model_line: str,
        style_code: str,
        category: str,
        gender_target: str,
        size: str = "",
    ) -> str:
        return _hash_json(
            {
                "brand": _normalize(brand),
                "model_line": _normalize(model_line),
                "style_code": _normalize(style_code),
                "category": _normalize(category),
                "gender_target": _normalize(gender_target),
                "size": _normalize(size),
            }
        )

    def get_comparable_judgment(self, cache_key: str) -> dict[str, Any] | None:
        return self._get("comparable_judge_cache", cache_key)

    def save_comparable_judgment(
        self, cache_key: str, response: Mapping[str, Any], *, sku_id: str | None = None
    ) -> None:
        self._save(
            "comparable_judge_cache",
            cache_key,
            response,
            ttl_seconds=COMPARABLE_JUDGE_TTL_SECONDS,
            sku_id=sku_id,
        )

    def get_web_anchor(self, cache_key: str) -> dict[str, Any] | None:
        return self._get("web_anchor_cache", cache_key)

    def save_web_anchor(
        self, cache_key: str, response: Mapping[str, Any], *, sku_id: str | None = None
    ) -> None:
        self._save(
            "web_anchor_cache",
            cache_key,
            response,
            ttl_seconds=WEB_ANCHOR_TTL_SECONDS,
            sku_id=sku_id,
        )

    def _get(self, table: str, cache_key: str) -> dict[str, Any] | None:
        if table not in {"comparable_judge_cache", "web_anchor_cache"}:
            raise ValueError("Unsupported AI pricing cache table")
        with self.db.read_connection() as conn:
            row = conn.execute(
                f"SELECT response_json, expires_at_ts FROM {table} WHERE cache_key = ?;",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        if float(row["expires_at_ts"]) <= time.time():
            with self.db.write_transaction() as conn:
                conn.execute(f"DELETE FROM {table} WHERE cache_key = ?;", (cache_key,))
            return None
        try:
            value = json.loads(str(row["response_json"]))
        except (TypeError, ValueError):
            return None
        return value if isinstance(value, dict) else None

    def _save(
        self,
        table: str,
        cache_key: str,
        response: Mapping[str, Any],
        *,
        ttl_seconds: int,
        sku_id: str | None = None,
    ) -> None:
        if table not in {"comparable_judge_cache", "web_anchor_cache"}:
            raise ValueError("Unsupported AI pricing cache table")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {table}(cache_key, response_json, created_at, expires_at_ts, sku_id)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_json = excluded.response_json,
                    created_at = excluded.created_at,
                    expires_at_ts = excluded.expires_at_ts,
                    sku_id = excluded.sku_id;
                """,
                (
                    cache_key,
                    json.dumps(dict(response), ensure_ascii=False, sort_keys=True),
                    now,
                    time.time() + ttl_seconds,
                    sku_id,
                ),
            )

    def invalidate_for_sku(self, sku_id: str) -> dict[str, int]:
        """Delete comparable and web-anchor entries owned by one SKU."""
        counts: dict[str, int] = {}
        with self.db.write_transaction() as conn:
            for table in ("comparable_judge_cache", "web_anchor_cache"):
                cursor = conn.execute(f"DELETE FROM {table} WHERE sku_id = ?;", (sku_id,))
                counts[table] = max(0, int(cursor.rowcount))
        return counts

    def invalidate_web_anchor_key(self, cache_key: str) -> int:
        """Delete one product-specific web anchor, including pre-ownership rows."""
        with self.db.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM web_anchor_cache WHERE cache_key = ?;", (cache_key,))
            return max(0, int(cursor.rowcount))

    def clear_all(self) -> dict[str, int]:
        """Delete all comparable-judgment and web-anchor entries."""
        counts: dict[str, int] = {}
        with self.db.write_transaction() as conn:
            for table in ("comparable_judge_cache", "web_anchor_cache"):
                cursor = conn.execute(f"DELETE FROM {table};")
                counts[table] = max(0, int(cursor.rowcount))
        return counts


__all__ = [
    "AiPricingCacheRepository",
    "COMPARABLE_JUDGE_TTL_SECONDS",
    "WEB_ANCHOR_TTL_SECONDS",
]

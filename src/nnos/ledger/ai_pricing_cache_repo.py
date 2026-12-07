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
    ) -> str:
        return _hash_json(
            {
                "brand": _normalize(brand),
                "model_line": _normalize(model_line),
                "style_code": _normalize(style_code),
                "category": _normalize(category),
                "gender_target": _normalize(gender_target),
            }
        )

    def get_comparable_judgment(self, cache_key: str) -> dict[str, Any] | None:
        return self._get("comparable_judge_cache", cache_key)

    def save_comparable_judgment(
        self, cache_key: str, response: Mapping[str, Any]
    ) -> None:
        self._save(
            "comparable_judge_cache",
            cache_key,
            response,
            ttl_seconds=COMPARABLE_JUDGE_TTL_SECONDS,
        )

    def get_web_anchor(self, cache_key: str) -> dict[str, Any] | None:
        return self._get("web_anchor_cache", cache_key)

    def save_web_anchor(self, cache_key: str, response: Mapping[str, Any]) -> None:
        self._save(
            "web_anchor_cache",
            cache_key,
            response,
            ttl_seconds=WEB_ANCHOR_TTL_SECONDS,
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
    ) -> None:
        if table not in {"comparable_judge_cache", "web_anchor_cache"}:
            raise ValueError("Unsupported AI pricing cache table")
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                f"""
                INSERT INTO {table}(cache_key, response_json, created_at, expires_at_ts)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_json = excluded.response_json,
                    created_at = excluded.created_at,
                    expires_at_ts = excluded.expires_at_ts;
                """,
                (
                    cache_key,
                    json.dumps(dict(response), ensure_ascii=False, sort_keys=True),
                    now,
                    time.time() + ttl_seconds,
                ),
            )


__all__ = [
    "AiPricingCacheRepository",
    "COMPARABLE_JUDGE_TTL_SECONDS",
    "WEB_ANCHOR_TTL_SECONDS",
]

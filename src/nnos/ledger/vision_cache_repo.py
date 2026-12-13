"""Image-hash analysis cache and user-learned brand aliases."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from nnos.ledger.connection import LedgerDatabase


def _brand_key(value: object) -> str:
    return re.sub(r"[^0-9A-Za-z가-힣]", "", str(value or "")).casefold()


_GENERIC_BRAND_ALIAS_KEYS: frozenset[str] = frozenset(
    _brand_key(item)
    for item in (
        "노브랜드",
        "빈티지",
        "보세",
        "기타",
        "미상",
        "미확인",
        "확인 필요",
        "unbranded",
        "nobrand",
        "no brand",
        "vintage",
        "unknown",
        "n/a",
        "na",
        "none",
        "null",
    )
)


class VisionCacheRepository:
    """Store durable zero-cost analysis results and corrected brand spellings."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def make_cache_key(
        model_name: str,
        image_sha256_sequence: Iterable[str],
        locked_fields: Mapping[str, object] | Iterable[str],
    ) -> str:
        images = [str(value).lower() for value in image_sha256_sequence]
        locked = (
            dict(locked_fields)
            if isinstance(locked_fields, Mapping)
            else sorted(str(value) for value in locked_fields)
        )
        key_material = "|".join(
            (
                model_name.strip(),
                json.dumps(images, ensure_ascii=False, separators=(",", ":")),
                json.dumps(locked, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            )
        )
        return hashlib.sha256(key_material.encode("utf-8")).hexdigest()

    def get_analysis(self, cache_key: str) -> dict[str, Any] | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT payload_json FROM vision_analysis_cache WHERE cache_key = ?;",
                (cache_key,),
            ).fetchone()
        if row is None:
            return None
        try:
            value = json.loads(str(row["payload_json"]))
        except (TypeError, ValueError):
            return None
        if not isinstance(value, dict):
            return None
        if "model_line" not in value or "style_code" not in value:
            with self.db.write_transaction() as conn:
                conn.execute(
                    "DELETE FROM vision_analysis_cache WHERE cache_key = ?;",
                    (cache_key,),
                )
            return None
        return value

    def save_analysis(
        self,
        *,
        cache_key: str,
        model_name: str,
        image_sha256_sequence: Iterable[str],
        locked_fields: Mapping[str, object] | Iterable[str],
        payload: Mapping[str, Any],
        sku_id: str | None = None,
    ) -> None:
        images = [str(value).lower() for value in image_sha256_sequence]
        locked = (
            dict(locked_fields)
            if isinstance(locked_fields, Mapping)
            else sorted(str(value) for value in locked_fields)
        )
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO vision_analysis_cache(
                    cache_key, model_name, image_sha256_sequence_json,
                    locked_fields_json, payload_json, updated_at, sku_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    model_name = excluded.model_name,
                    image_sha256_sequence_json = excluded.image_sha256_sequence_json,
                    locked_fields_json = excluded.locked_fields_json,
                    payload_json = excluded.payload_json,
                    updated_at = excluded.updated_at,
                    sku_id = excluded.sku_id;
                """,
                (
                    cache_key,
                    model_name.strip(),
                    json.dumps(images, separators=(",", ":")),
                    json.dumps(locked, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                    json.dumps(dict(payload), ensure_ascii=False, sort_keys=True),
                    now,
                    sku_id,
                ),
            )

    def invalidate_for_sku(self, sku_id: str) -> int:
        """Delete vision results owned by one SKU and return the deleted count."""
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM vision_analysis_cache WHERE sku_id = ?;", (sku_id,)
            )
            return max(0, int(cursor.rowcount))

    def clear_all(self) -> int:
        """Delete every vision-analysis cache entry."""
        with self.db.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM vision_analysis_cache;")
            return max(0, int(cursor.rowcount))

    def learn_brand_alias(self, raw_text_pattern: object, canonical_brand: object) -> None:
        raw = str(raw_text_pattern or "").strip()
        canonical = str(canonical_brand or "").strip()
        raw_key = _brand_key(raw)
        if (
            not raw
            or not canonical
            or not raw_key
            or raw_key in _GENERIC_BRAND_ALIAS_KEYS
            or raw_key == _brand_key(canonical)
        ):
            return
        now = datetime.now(UTC).isoformat(timespec="seconds")
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO learned_brand_aliases(raw_text_pattern, canonical_brand, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(raw_text_pattern, canonical_brand) DO UPDATE SET
                    updated_at = excluded.updated_at;
                """,
                (raw, canonical, now),
            )

    def match_learned_brand(self, *values: object) -> str | None:
        keys = {
            key
            for value in values
            if (key := _brand_key(value)) and key not in _GENERIC_BRAND_ALIAS_KEYS
        }
        if not keys:
            return None
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT raw_text_pattern, canonical_brand FROM learned_brand_aliases "
                "ORDER BY updated_at DESC, raw_text_pattern COLLATE NOCASE;"
            ).fetchall()
        for row in rows:
            alias_key = _brand_key(row["raw_text_pattern"])
            if not alias_key or alias_key in _GENERIC_BRAND_ALIAS_KEYS:
                continue
            if any(
                alias_key == key or (len(alias_key) >= 4 and alias_key in key)
                for key in keys
            ):
                return str(row["canonical_brand"])
        return None

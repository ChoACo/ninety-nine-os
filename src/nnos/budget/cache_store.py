"""SQLite ``ai_response_cache`` store with SHA-256 primary and ``phash`` secondary keys."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from nnos.budget.pricing_table import (
    resolve_default_bucket,
    resolve_role_model,
    validate_role,
)
from nnos.domain.entities import generate_id, kst_now, kst_week_key
from nnos.domain.enums import BudgetBucket, BudgetMode, SettlementStatus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.time_utils import as_kst, kst_iso

CACHE_SCHEMA_VERSION = "nnos-v2.1-pr1.4"
CacheMatchSource = Literal["sha256", "phash"]


@dataclass(frozen=True, slots=True)
class CacheHit:
    """Validated cached AI response and ``CACHE_HIT`` audit metadata."""

    cache_key: str
    role: str
    model_id: str
    response: dict[str, Any]
    hit_count: int
    matched_via: CacheMatchSource
    usage_id: str | None = None


def compute_cache_key(
    *,
    role: str,
    prompt: str,
    image_sha256s: Sequence[str] = (),
    extra_context: Mapping[str, Any] | str | None = None,
    schema_version: str = CACHE_SCHEMA_VERSION,
) -> str:
    """Compute a canonical 64-character SHA-256 cache key for an AI request."""
    validated_role = validate_role(role)
    envelope = {
        "kind": "sha256",
        "schema_version": schema_version,
        "role": validated_role,
        "prompt": prompt,
        "image_sha256s": [digest.strip().lower() for digest in image_sha256s if digest.strip()],
        "extra_context": extra_context,
    }
    serialized = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def compute_phash_cache_key(
    *,
    role: str,
    phash: str | Sequence[str] | None,
    prompt: str = "",
    extra_context: Mapping[str, Any] | str | None = None,
    schema_version: str = CACHE_SCHEMA_VERSION,
) -> str | None:
    """Compute an auxiliary perceptual-hash cache key, or ``None`` if no ``phash`` exists."""
    if phash is None:
        return None
    validated_role = validate_role(role)
    if isinstance(phash, str):
        cleaned = phash.strip()
        if not cleaned:
            return None
        if cleaned.startswith("phash:") and len(cleaned) == 70:
            return cleaned.lower()
        values = [cleaned.lower()]
    else:
        values = [item.strip().lower() for item in phash if item and item.strip()]
        if not values:
            return None

    envelope = {
        "kind": "phash",
        "schema_version": schema_version,
        "role": validated_role,
        "prompt": prompt,
        "phash_values": values,
        "extra_context": extra_context,
    }
    serialized = json.dumps(envelope, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"phash:{digest}"


def _resolve_existing_sku_id(conn: sqlite3.Connection, sku_id: str | None) -> str | None:
    """Ensure ``sku_id`` satisfies ``FOREIGN KEY (sku_id) REFERENCES skus(sku_id)``."""
    if sku_id is None or not sku_id.strip():
        return None
    cleaned = sku_id.strip()
    row = conn.execute("SELECT 1 FROM skus WHERE sku_id = ?;", (cleaned,)).fetchone()
    return cleaned if row is not None else None


class AiCacheStore:
    """SQLite ``ai_response_cache`` repository with ``0 micro_usd`` ``CACHE_HIT`` logging."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        clock: Callable[[], datetime] = kst_now,
    ) -> None:
        self._db = db
        self._clock = clock

    def _effective_now(self, now: datetime | str | None = None) -> datetime:
        return as_kst(now) if now is not None else as_kst(self._clock())

    def get(
        self,
        cache_key: str,
        *,
        role: str,
        bucket: BudgetBucket | str | None = None,
        phash: str | Sequence[str] | None = None,
        prompt: str = "",
        extra_context: Mapping[str, Any] | str | None = None,
        sku_id: str | None = None,
        requested_model: str | None = None,
        record_usage: bool = True,
        now: datetime | str | None = None,
    ) -> CacheHit | None:
        """Look up ``cache_key`` (and fallback ``phash``) and log ``CACHE_HIT`` on match."""
        validated_role = validate_role(role)
        primary_key = cache_key.strip()
        if not primary_key:
            raise ValueError("cache_key must be non-empty")

        secondary_key = compute_phash_cache_key(
            role=validated_role,
            phash=phash,
            prompt=prompt,
            extra_context=extra_context,
        )

        now_dt = self._effective_now(now)
        now_iso = kst_iso(now_dt)
        week_key = kst_week_key(now_dt)
        resolved_bucket = (
            BudgetBucket(bucket) if bucket is not None else resolve_default_bucket(validated_role)
        )
        req_model = requested_model or resolve_role_model(validated_role, BudgetMode.NORMAL)

        with self._db.write_transaction() as conn:
            row = conn.execute(
                """
                SELECT cache_key, role, model_id, response_json, hit_count
                FROM ai_response_cache
                WHERE cache_key = ? AND role = ?;
                """,
                (primary_key, validated_role),
            ).fetchone()
            matched_via: CacheMatchSource = "sha256"

            if row is None and secondary_key is not None and secondary_key != primary_key:
                row = conn.execute(
                    """
                    SELECT cache_key, role, model_id, response_json, hit_count
                    FROM ai_response_cache
                    WHERE cache_key = ? AND role = ?;
                    """,
                    (secondary_key, validated_role),
                ).fetchone()
                matched_via = "phash"

            if row is None:
                return None

            try:
                decoded = json.loads(str(row["response_json"]))
            except json.JSONDecodeError:
                return None
            if not isinstance(decoded, dict):
                return None

            matched_key = str(row["cache_key"])
            model_id = str(row["model_id"])
            new_hit_count = int(row["hit_count"]) + 1

            conn.execute(
                """
                UPDATE ai_response_cache
                SET hit_count = ?, last_hit_at = ?
                WHERE cache_key = ?;
                """,
                (new_hit_count, now_iso, matched_key),
            )

            usage_id: str | None = None
            if record_usage:
                usage_id = generate_id("use")
                fk_sku_id = _resolve_existing_sku_id(conn, sku_id)
                conn.execute(
                    """
                    INSERT INTO api_usage_log (
                        usage_id, week_key_kst, bucket, sku_id, role,
                        requested_model, actual_model, budget_mode, settlement_status,
                        cache_key, prompt_tokens, completion_tokens,
                        reserved_micro_usd, actual_micro_usd, latency_ms,
                        error_detail, created_at, settled_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, '', ?, ?);
                    """,
                    (
                        usage_id,
                        week_key,
                        resolved_bucket.value,
                        fk_sku_id,
                        validated_role,
                        req_model,
                        model_id,
                        BudgetMode.CACHE_HIT.value,
                        SettlementStatus.SETTLED.value,
                        matched_key,
                        now_iso,
                        now_iso,
                    ),
                )

        return CacheHit(
            cache_key=matched_key,
            role=validated_role,
            model_id=model_id,
            response=decoded,
            hit_count=new_hit_count,
            matched_via=matched_via,
            usage_id=usage_id,
        )

    def put(
        self,
        *,
        cache_key: str,
        role: str,
        model_id: str,
        response: Mapping[str, Any],
        phash: str | Sequence[str] | None = None,
        prompt: str = "",
        extra_context: Mapping[str, Any] | str | None = None,
        now: datetime | str | None = None,
    ) -> None:
        """Persist ``response`` under SHA-256 ``cache_key`` (and optional ``phash`` key)."""
        now_iso = kst_iso(self._effective_now(now))
        with self._db.write_transaction() as conn:
            self.put_in_tx(
                conn,
                cache_key=cache_key,
                role=role,
                model_id=model_id,
                response=response,
                phash=phash,
                prompt=prompt,
                extra_context=extra_context,
                created_at=now_iso,
            )

    @staticmethod
    def put_in_tx(
        conn: sqlite3.Connection,
        *,
        cache_key: str,
        role: str,
        model_id: str,
        response: Mapping[str, Any],
        phash: str | Sequence[str] | None = None,
        prompt: str = "",
        extra_context: Mapping[str, Any] | str | None = None,
        created_at: str,
    ) -> None:
        """Upsert cache entry inside an already-open ``BEGIN IMMEDIATE`` transaction."""
        validated_role = validate_role(role)
        primary_key = cache_key.strip()
        if not primary_key:
            raise ValueError("cache_key must be non-empty")

        response_json = json.dumps(dict(response), ensure_ascii=False, sort_keys=True)
        secondary_key = compute_phash_cache_key(
            role=validated_role,
            phash=phash,
            prompt=prompt,
            extra_context=extra_context,
        )

        keys_to_upsert = [primary_key]
        if secondary_key is not None and secondary_key != primary_key:
            keys_to_upsert.append(secondary_key)

        for target_key in keys_to_upsert:
            conn.execute(
                """
                INSERT INTO ai_response_cache (
                    cache_key, role, model_id, response_json,
                    hit_count, created_at, last_hit_at
                ) VALUES (?, ?, ?, ?, 0, ?, NULL)
                ON CONFLICT(cache_key) DO UPDATE SET
                    role = excluded.role,
                    model_id = excluded.model_id,
                    response_json = excluded.response_json;
                """,
                (target_key, validated_role, model_id, response_json, created_at),
            )

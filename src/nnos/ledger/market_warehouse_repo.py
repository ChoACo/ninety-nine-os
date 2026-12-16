"""Persistent, append-history marketplace listing warehouse."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from nnos.domain.entities import KST, generate_id, kst_now_iso
from nnos.ledger.connection import LedgerDatabase

MAX_WAREHOUSE_ROWS = 1_500_000
STALE_AVAILABLE_DAYS = 365
_PLATFORMS = frozenset({"bunjang", "karrot", "joongna", "fruitsfamily"})


def normalize_bucket_key(value: object) -> str:
    """Normalize brand/category to stable case-folded whitespace keys."""
    return re.sub(r"\s+", " ", str(value or "")).strip().casefold()


def normalize_listing_url(value: object) -> str:
    """Remove fragments and tracking query strings for URL-based identities."""
    raw = str(value or "").strip()
    if not raw:
        return ""
    parsed = urlsplit(raw)
    return urlunsplit(
        (parsed.scheme.casefold(), parsed.netloc.casefold(), parsed.path.rstrip("/"), "", "")
    )


def _as_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int | float):
        return value != 0
    return str(value or "").strip().casefold() in {"1", "true", "yes", "y", "kids"}


class MarketWarehouseRepository:
    """Upsert marketplace observations and preserve status/price time series."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def _remote_key(platform: str, item: Mapping[str, object]) -> str:
        remote = str(item.get("remote_key") or "").strip()
        if remote:
            return remote
        url = normalize_listing_url(item.get("listing_url") or item.get("url"))
        if url:
            return hashlib.sha256(url.encode("utf-8")).hexdigest()
        stable = "|".join(
            (
                platform,
                str(item.get("title") or "").strip().casefold(),
                str(item.get("price_krw") or item.get("price") or 0),
            )
        )
        return hashlib.sha256(stable.encode("utf-8")).hexdigest()

    def upsert_listings(
        self,
        listings: Sequence[Mapping[str, object]],
        *,
        brand_key: str = "",
        category_key: str = "",
        gender_target: str = "UNISEX",
        is_kids: bool | None = None,
        now: str | None = None,
    ) -> int:
        """Insert or update observations, returning the number of accepted rows."""
        seen_at = now or kst_now_iso()
        accepted: list[tuple[object, ...]] = []
        for item in listings:
            platform = str(item.get("platform") or "bunjang").strip().casefold()
            if platform not in _PLATFORMS:
                continue
            title = str(item.get("title") or "").strip()
            raw_price = item.get("price_krw", item.get("price", 0))
            if isinstance(raw_price, bool) or not isinstance(raw_price, int | float | str):
                continue
            try:
                price = int(raw_price)
            except (TypeError, ValueError, OverflowError):
                continue
            if not title or price < 0:
                continue
            raw_status = str(item.get("status") or "AVAILABLE").strip().upper()
            status = "SOLD" if raw_status in {"SOLD", "판매완료", "거래완료"} else "AVAILABLE"
            target = str(item.get("gender_target") or gender_target or "UNISEX").upper()
            kids = (
                bool(is_kids)
                if is_kids is not None
                else _as_bool(item.get("is_kids", target == "KIDS"))
            )
            posted = item.get("posted_at_ts", item.get("updated_at_ts"))
            posted_ts = (
                float(posted)
                if isinstance(posted, int | float) and not isinstance(posted, bool)
                else None
            )
            listing_url = normalize_listing_url(item.get("listing_url") or item.get("url"))
            remote_key = self._remote_key(platform, item)
            accepted.append(
                (
                    generate_id("mw"),
                    platform,
                    remote_key,
                    normalize_bucket_key(item.get("brand_key") or brand_key),
                    normalize_bucket_key(item.get("category_key") or category_key),
                    target,
                    int(kids),
                    title[:500],
                    price,
                    status,
                    str(item.get("thumbnail_url") or ""),
                    listing_url,
                    posted_ts,
                    seen_at,
                )
            )
        if not accepted:
            return 0
        with self.db.write_transaction() as conn:
            for row in accepted:
                (
                    db_warehouse_id,
                    db_platform,
                    db_remote_key,
                    db_brand,
                    db_category,
                    db_gender,
                    db_kids,
                    db_title,
                    db_price,
                    db_status,
                    db_thumbnail,
                    db_listing_url,
                    db_posted_ts,
                    db_observed_at,
                ) = row
                existing = conn.execute(
                    """SELECT price_krw, status, first_seen_at, price_history_json,
                              observed_sold_at, posted_at_ts
                       FROM market_warehouse_listings WHERE platform = ? AND remote_key = ?;""",
                    (db_platform, db_remote_key),
                ).fetchone()
                if existing is None:
                    history: list[dict[str, object]] = [
                        {"price_krw": db_price, "seen_at": db_observed_at}
                    ]
                    conn.execute(
                        """INSERT INTO market_warehouse_listings (
                            warehouse_id, platform, remote_key, brand_key, category_key,
                            gender_target, is_kids, title, price_krw, status,
                            thumbnail_url, listing_url, posted_at_ts, first_seen_at,
                            last_seen_at, observed_sold_at, price_history_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);""",
                        (
                            db_warehouse_id,
                            db_platform,
                            db_remote_key,
                            db_brand,
                            db_category,
                            db_gender,
                            db_kids,
                            db_title,
                            db_price,
                            db_status,
                            db_thumbnail,
                            db_listing_url,
                            db_posted_ts,
                            db_observed_at,
                            db_observed_at,
                            db_observed_at if db_status == "SOLD" else None,
                            json.dumps(history, ensure_ascii=False, separators=(",", ":")),
                        ),
                    )
                    continue
                history_value = json.loads(str(existing["price_history_json"] or "[]"))
                history = history_value if isinstance(history_value, list) else []
                previous_price = int(existing["price_krw"])
                if previous_price != db_price:
                    history.append({"price_krw": previous_price, "seen_at": db_observed_at})
                    history.append({"price_krw": db_price, "seen_at": db_observed_at})
                sold_at = existing["observed_sold_at"]
                if str(existing["status"]) == "AVAILABLE" and db_status == "SOLD":
                    sold_at = db_observed_at
                conn.execute(
                    """UPDATE market_warehouse_listings
                        SET brand_key = ?, category_key = ?, gender_target = ?, is_kids = ?,
                            title = ?, price_krw = ?, status = ?,
                            thumbnail_url = COALESCE(NULLIF(?, ''), thumbnail_url),
                           listing_url = ?, posted_at_ts = COALESCE(?, posted_at_ts),
                           last_seen_at = ?, observed_sold_at = ?, price_history_json = ?
                       WHERE platform = ? AND remote_key = ?;""",
                    (
                        db_brand,
                        db_category,
                        db_gender,
                        db_kids,
                        db_title,
                        db_price,
                        db_status,
                        db_thumbnail,
                        db_listing_url,
                        db_posted_ts,
                        db_observed_at,
                        sold_at,
                        json.dumps(history, ensure_ascii=False, separators=(",", ":")),
                        db_platform,
                        db_remote_key,
                    ),
                )
        if now is None:
            self.prune_stale_records()
        return len(accepted)

    def list_bucket(
        self,
        *,
        brand_key: str,
        category_key: str,
        is_kids: bool,
        since: datetime | None = None,
        limit: int = MAX_WAREHOUSE_ROWS,
    ) -> list[dict[str, Any]]:
        """Return recent matching observations with exact adult/kids separation."""
        cutoff = since.timestamp() if since is not None else None
        clause = """brand_key = ? AND category_key = ? AND is_kids = ?"""
        params: list[object] = [
            normalize_bucket_key(brand_key),
            normalize_bucket_key(category_key),
            int(is_kids),
        ]
        if cutoff is not None and since is not None:
            since_iso = since.astimezone(KST).isoformat()
            clause += " AND ((posted_at_ts IS NOT NULL AND posted_at_ts >= ?) "
            clause += "OR (posted_at_ts IS NULL AND first_seen_at >= ?))"
            params.extend((cutoff, since_iso))
        params.append(max(1, min(MAX_WAREHOUSE_ROWS, int(limit))))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM market_warehouse_listings WHERE {clause} "
                "ORDER BY COALESCE(posted_at_ts, 0) DESC, last_seen_at DESC LIMIT ?;",
                tuple(params),
            ).fetchall()
        return [dict(row) for row in rows]

    def prune_stale_records(
        self,
        *,
        now: datetime | None = None,
        stale_days: int = STALE_AVAILABLE_DAYS,
        max_rows: int = MAX_WAREHOUSE_ROWS,
    ) -> int:
        """Remove stale AVAILABLE rows then oldest AVAILABLE rows above capacity."""
        effective_now = now or datetime.now(UTC)
        if effective_now.tzinfo is None:
            effective_now = effective_now.replace(tzinfo=UTC)
        cutoff = (effective_now - timedelta(days=max(0, stale_days))).astimezone(KST).isoformat()
        removed = 0
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM market_warehouse_listings WHERE status = 'AVAILABLE' "
                "AND last_seen_at < ?;",
                (cutoff,),
            )
            removed += max(0, cursor.rowcount)
            count = int(
                conn.execute("SELECT COUNT(*) FROM market_warehouse_listings;").fetchone()[0]
            )
            excess = max(0, count - max(0, int(max_rows)))
            if excess:
                cursor = conn.execute(
                    """DELETE FROM market_warehouse_listings WHERE warehouse_id IN (
                           SELECT warehouse_id FROM market_warehouse_listings
                           WHERE status = 'AVAILABLE'
                           ORDER BY last_seen_at ASC, warehouse_id ASC LIMIT ?
                       );""",
                    (excess,),
                )
                removed += max(0, cursor.rowcount)
                remaining = int(
                    conn.execute("SELECT COUNT(*) FROM market_warehouse_listings;").fetchone()[0]
                )
                sold_excess = max(0, remaining - max(0, int(max_rows)))
                if sold_excess:
                    sold_cursor = conn.execute(
                        """DELETE FROM market_warehouse_listings WHERE warehouse_id IN (
                               SELECT warehouse_id FROM market_warehouse_listings
                               WHERE status = 'SOLD'
                               ORDER BY COALESCE(observed_sold_at, last_seen_at) ASC,
                                        warehouse_id ASC
                               LIMIT ?
                           );""",
                        (sold_excess,),
                    )
                    removed += max(0, sold_cursor.rowcount)
            conn.execute(
                """DELETE FROM warehouse_text_vectors
                   WHERE listing_key NOT IN (
                       SELECT platform || ':' || remote_key FROM market_warehouse_listings
                   );"""
            )
        return removed

    def summary(self) -> dict[str, int]:
        """Return row and completed-sale counts for the dashboard."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS total, SUM(status = 'SOLD') AS sold "
                "FROM market_warehouse_listings;"
            ).fetchone()
        return {"total": int(row["total"] or 0), "sold": int(row["sold"] or 0)}

    def upsert_text_vectors(self, vectors: Mapping[str, Sequence[float]], model_id: str) -> int:
        """Persist finite vectors as compact IEEE float16 blobs."""
        try:
            import numpy as np
        except ImportError:
            return 0
        now = kst_now_iso()
        rows: list[tuple[str, str, bytes, str]] = []
        for key, raw in vectors.items():
            vector = np.asarray(raw, dtype=np.float32).reshape(-1)
            norm = float(np.linalg.norm(vector))
            if not key or vector.size == 0 or not np.isfinite(vector).all() or norm <= 0:
                continue
            rows.append((key, model_id, (vector / norm).astype(np.float16).tobytes(), now))
        if not rows:
            return 0
        with self.db.write_transaction() as conn:
            conn.executemany(
                """INSERT INTO warehouse_text_vectors
                   (listing_key, model_id, vector_f16, updated_at) VALUES (?, ?, ?, ?)
                   ON CONFLICT(listing_key) DO UPDATE SET model_id=excluded.model_id,
                     vector_f16=excluded.vector_f16, updated_at=excluded.updated_at;""",
                rows,
            )
        return len(rows)

    def index_unembedded_texts(self, embedder: object, *, model_id: str, limit: int = 256) -> int:
        """Incrementally index a bounded batch so searches gradually cover history."""
        encode = getattr(embedder, "embed", None)
        if not callable(encode):
            return 0
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """SELECT w.platform, w.remote_key, w.title
                   FROM market_warehouse_listings w
                   LEFT JOIN warehouse_text_vectors v
                     ON v.listing_key = w.platform || ':' || w.remote_key
                   WHERE v.listing_key IS NULL AND w.title <> ''
                   ORDER BY w.last_seen_at DESC LIMIT ?;""",
                (max(1, min(2_000, limit)),),
            ).fetchall()
        if not rows:
            return 0
        vectors = encode([str(row["title"]) for row in rows])
        active_model_id = str(getattr(embedder, "model_id", model_id))
        return self.upsert_text_vectors(
            {
                f"{row['platform']}:{row['remote_key']}": vector
                for row, vector in zip(rows, vectors, strict=False)
            },
            active_model_id,
        )

    def search_semantic_listings(
        self,
        query: str,
        *,
        embedder: object | None = None,
        model_id: str = "BAAI/bge-m3",
        threshold: float = 0.72,
        limit: int = 80,
        brand_key: str = "",
        category_key: str = "",
    ) -> list[dict[str, Any]]:
        """Recover text variants by cosine similarity from locally indexed rows."""
        if not query.strip() or not 0.0 <= threshold <= 1.0:
            return []
        if embedder is None:
            from nnos.gpu.text_embedder import LocalDenseTextEmbedder

            embedder = LocalDenseTextEmbedder(model_id)
        encode = getattr(embedder, "embed", None)
        if not callable(encode):
            return []
        query_vectors = encode([query])
        model_id = str(getattr(embedder, "model_id", model_id))
        if getattr(query_vectors, "ndim", 0) != 2 or query_vectors.shape[0] != 1:
            return []
        query_vector = query_vectors[0]
        clauses = ["v.model_id = ?"]
        params: list[object] = [model_id]
        if brand_key:
            clauses.append("w.brand_key = ?")
            params.append(normalize_bucket_key(brand_key))
        if category_key:
            clauses.append("w.category_key = ?")
            params.append(normalize_bucket_key(category_key))
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """SELECT w.*, v.vector_f16 FROM market_warehouse_listings w
                   JOIN warehouse_text_vectors v
                     ON v.listing_key = w.platform || ':' || w.remote_key
                   WHERE """
                + " AND ".join(clauses)
                + " LIMIT ?;",
                (*params, max(1, min(10_000, limit * 125))),
            ).fetchall()
        import numpy as np

        found: list[tuple[float, dict[str, Any]]] = []
        for row in rows:
            vector = np.frombuffer(bytes(row["vector_f16"]), dtype=np.float16).astype(np.float32)
            if vector.size != query_vector.size:
                continue
            denominator = float(np.linalg.norm(vector) * np.linalg.norm(query_vector))
            score = float(np.dot(vector, query_vector) / denominator) if denominator else 0.0
            if score >= threshold:
                record = dict(row)
                record["semantic_similarity"] = score
                found.append((score, record))
        found.sort(key=lambda item: (-item[0], str(item[1].get("warehouse_id"))))
        unload = getattr(embedder, "unload", None)
        if callable(unload):
            unload()
        return [item for _score, item in found[: max(1, limit)]]


__all__ = [
    "MAX_WAREHOUSE_ROWS",
    "MarketWarehouseRepository",
    "normalize_bucket_key",
    "normalize_listing_url",
]

"""Persistence for two-month BAND market learning and price samples."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import numpy as np

from nnos.domain.entities import KST, generate_id, kst_now, kst_now_iso
from nnos.ledger.connection import LedgerDatabase

_GENDERS = frozenset({"MEN", "WOMEN", "KIDS", "UNISEX"})
_DAY = timedelta(days=1)


@dataclass(frozen=True, slots=True)
class BandMarketPost:
    """One learned BAND post, sold or unsold, with its visual fingerprint."""

    post_uid: str
    post_url: str
    posted_at: str
    band_id: str = ""
    account_id: str = ""
    is_own_post: int = 0
    body_text: str = ""
    brand: str = ""
    size: str = ""
    gender_target: str = "UNISEX"
    category: str = "기타"
    list_price_krw: int = 0
    comment_count: int = 0
    comments_summary: str = ""
    is_sold: int = 0
    sold_price_krw: int | None = None
    unsold_reason: str = ""
    thumbnail_path: str = ""
    visual_embedding: bytes | np.ndarray | None = None
    embedding_dim: int = 0
    scraped_at: str = ""
    read_count: int = 0
    author_name: str = ""
    photo_urls: tuple[str, ...] = ()
    feature_tags: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class BandLearningRun:
    """Audit row describing one read-only learning scan."""

    run_id: str
    scope: str
    total_scanned: int
    sold_count: int
    unsold_count: int
    started_at: str
    finished_at: str


def _as_text(value: object, default: str = "") -> str:
    if value is None:
        return default
    return str(value)


def _as_int(value: object, default: int = 0) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.replace(",", "").replace(".", "").strip()))
        except ValueError:
            return default
    return default


def _as_optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.replace(",", "").replace(".", "").strip()))
        except ValueError:
            return None
    return None


def _as_iso(value: object, *, default_now: bool = False) -> str:
    text = _as_text(value).strip()
    if not text:
        return kst_now_iso() if default_now else ""
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return text
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST).isoformat(timespec="seconds")


def _normalize_embedding(
    value: object,
) -> tuple[bytes | None, int]:
    if value is None:
        return None, 0
    if isinstance(value, memoryview):
        value = bytes(value)
    if isinstance(value, (bytes, bytearray)):
        blob = bytes(value)
        if len(blob) % np.dtype(np.float32).itemsize != 0:
            return None, 0
        vector = np.frombuffer(blob, dtype=np.float32)
        if vector.size == 0 or not np.isfinite(vector).all():
            return None, 0
        norm = float(np.linalg.norm(vector))
        if norm <= 0:
            return None, 0
        normalized = (vector / norm).astype(np.float32)
        return normalized.tobytes(), int(normalized.size)
    try:
        vector = np.asarray(value, dtype=np.float32).reshape(-1)
    except (TypeError, ValueError):
        return None, 0
    if vector.size == 0 or not np.isfinite(vector).all():
        return None, 0
    norm = float(np.linalg.norm(vector))
    if norm <= 0:
        return None, 0
    normalized = (vector / norm).astype(np.float32)
    return normalized.tobytes(), int(normalized.size)


def _coerce_post(item: BandMarketPost | Mapping[str, object]) -> BandMarketPost:
    if isinstance(item, BandMarketPost):
        return item
    gender = _as_text(item.get("gender_target"), "UNISEX").strip().upper()
    if gender not in _GENDERS:
        gender = "UNISEX"
    return BandMarketPost(
        post_uid=_as_text(item.get("post_uid")).strip(),
        post_url=_as_text(item.get("post_url")).strip(),
        posted_at=_as_iso(item.get("posted_at")),
        band_id=_as_text(item.get("band_id")),
        account_id=_as_text(item.get("account_id")),
        is_own_post=1 if _as_int(item.get("is_own_post")) else 0,
        body_text=_as_text(item.get("body_text")),
        brand=_as_text(item.get("brand")),
        size=_as_text(item.get("size")),
        gender_target=gender,
        category=_as_text(item.get("category"), "기타") or "기타",
        list_price_krw=max(0, _as_int(item.get("list_price_krw"))),
        comment_count=max(0, _as_int(item.get("comment_count"))),
        comments_summary=_as_text(item.get("comments_summary")),
        is_sold=1 if _as_int(item.get("is_sold")) else 0,
        sold_price_krw=_as_optional_int(item.get("sold_price_krw")),
        unsold_reason=_as_text(item.get("unsold_reason")),
        thumbnail_path=_as_text(item.get("thumbnail_path")),
        visual_embedding=item.get("visual_embedding"),  # type: ignore[arg-type]
        embedding_dim=max(0, _as_int(item.get("embedding_dim"))),
        scraped_at=_as_iso(item.get("scraped_at")),
        read_count=max(0, _as_int(item.get("read_count"))),
        author_name=_as_text(item.get("author_name")),
        photo_urls=tuple(str(value) for value in item.get("photo_urls", ()) if value),
        feature_tags=tuple(str(value) for value in item.get("feature_tags", ()) if value),
    )


def _post_from_row(row: Any) -> BandMarketPost:
    return BandMarketPost(
        post_uid=str(row["post_uid"]),
        post_url=str(row["post_url"]),
        posted_at=str(row["posted_at"]),
        band_id=str(row["band_id"]),
        account_id=str(row["account_id"]),
        is_own_post=int(row["is_own_post"]),
        body_text=str(row["body_text"]),
        brand=str(row["brand"]),
        size=str(row["size"]),
        gender_target=str(row["gender_target"]),
        category=str(row["category"]),
        list_price_krw=int(row["list_price_krw"]),
        comment_count=int(row["comment_count"]),
        comments_summary=str(row["comments_summary"]),
        is_sold=int(row["is_sold"]),
        sold_price_krw=(
            int(row["sold_price_krw"])
            if row["sold_price_krw"] is not None
            else None
        ),
        unsold_reason=str(row["unsold_reason"]),
        thumbnail_path=str(row["thumbnail_path"]),
        visual_embedding=(
            bytes(row["visual_embedding"])
            if row["visual_embedding"] is not None
            else None
        ),
        embedding_dim=int(row["embedding_dim"]),
        scraped_at=str(row["scraped_at"]),
        read_count=int(row["read_count"]),
        author_name=str(row["author_name"]),
        photo_urls=tuple(json.loads(str(row["photo_urls_json"] or "[]"))),
        feature_tags=tuple(json.loads(str(row["feature_tags_json"] or "[]"))),
    )


def _percentile_25(values: Sequence[int]) -> int | None:
    usable = sorted(int(value) for value in values if int(value) > 0)
    if not usable:
        return None
    rank = max(1, math.ceil(len(usable) * 0.25))
    return usable[min(len(usable) - 1, rank - 1)]


def _average(values: Sequence[int]) -> int:
    usable = [int(value) for value in values if int(value) > 0]
    if not usable:
        return 0
    return int(round(sum(usable) / len(usable)))


def _bucket(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    sold = [row for row in rows if int(row.get("is_sold") or 0) == 1]
    unsold = [row for row in rows if int(row.get("is_sold") or 0) != 1]
    sold_prices = [
        int(row.get("sold_price_krw") or row.get("list_price_krw") or 0)
        for row in sold
    ]
    unsold_prices = [int(row.get("list_price_krw") or 0) for row in unsold]
    return {
        "total_count": len(rows),
        "sold_count": len(sold),
        "unsold_count": len(unsold),
        "avg_sold_price_krw": _average(sold_prices),
        "resistance_ceiling_krw": _percentile_25(unsold_prices),
    }


class BandLearningRepository:
    """CRUD and aggregate statistics for :class:`BandMarketPost` rows."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def upsert_posts(
        self,
        posts: Sequence[BandMarketPost | Mapping[str, object]],
    ) -> int:
        """Insert new posts or refresh comments/sale status for known posts."""
        rows: list[tuple[object, ...]] = []
        for raw in posts:
            post = _coerce_post(raw)
            if not post.post_uid and post.post_url:
                post = replace(post, post_uid=post.post_url)
            if not post.post_uid:
                continue
            blob, dim = _normalize_embedding(post.visual_embedding)
            rows.append(
                (
                    post.post_uid,
                    post.band_id,
                    post.account_id,
                    int(post.is_own_post),
                    post.post_url,
                    post.posted_at,
                    post.body_text,
                    post.brand,
                    post.size,
                    post.gender_target,
                    post.category,
                    max(0, int(post.list_price_krw)),
                    max(0, int(post.comment_count)),
                    post.comments_summary,
                    1 if post.is_sold else 0,
                    post.sold_price_krw,
                    post.unsold_reason,
                    post.thumbnail_path,
                    blob,
                    dim if blob is not None else max(0, int(post.embedding_dim)),
                    post.scraped_at or kst_now_iso(),
                    max(0, int(post.read_count)),
                    post.author_name,
                    json.dumps(list(post.photo_urls), ensure_ascii=False),
                    json.dumps(list(post.feature_tags), ensure_ascii=False),
                )
            )
        if not rows:
            return 0
        with self.db.write_transaction() as conn:
            conn.executemany(
                """
                INSERT INTO band_market_posts (
                    post_uid, band_id, account_id, is_own_post, post_url,
                    posted_at, body_text, brand, size, gender_target, category,
                    list_price_krw, comment_count, comments_summary, is_sold,
                    sold_price_krw, unsold_reason, thumbnail_path,
                    visual_embedding, embedding_dim, scraped_at, read_count,
                    author_name, photo_urls_json, feature_tags_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(post_uid) DO UPDATE SET
                    band_id = excluded.band_id,
                    account_id = excluded.account_id,
                    is_own_post = MAX(band_market_posts.is_own_post, excluded.is_own_post),
                    post_url = excluded.post_url,
                    posted_at = COALESCE(NULLIF(excluded.posted_at, ''), posted_at),
                    body_text = excluded.body_text,
                    brand = COALESCE(NULLIF(excluded.brand, ''), brand),
                    size = COALESCE(NULLIF(excluded.size, ''), size),
                    gender_target = excluded.gender_target,
                    category = excluded.category,
                    list_price_krw = excluded.list_price_krw,
                    comment_count = excluded.comment_count,
                    comments_summary = COALESCE(
                        NULLIF(excluded.comments_summary, ''),
                        comments_summary
                    ),
                    is_sold = MAX(band_market_posts.is_sold, excluded.is_sold),
                    sold_price_krw = COALESCE(
                        excluded.sold_price_krw,
                        band_market_posts.sold_price_krw
                    ),
                    unsold_reason = CASE
                        WHEN MAX(band_market_posts.is_sold, excluded.is_sold) = 1
                        THEN ''
                        ELSE COALESCE(
                            NULLIF(excluded.unsold_reason, ''),
                            band_market_posts.unsold_reason
                        )
                    END,
                    thumbnail_path = COALESCE(
                        NULLIF(excluded.thumbnail_path, ''),
                        thumbnail_path
                    ),
                    visual_embedding = COALESCE(
                        excluded.visual_embedding,
                        band_market_posts.visual_embedding
                    ),
                    embedding_dim = CASE
                        WHEN excluded.visual_embedding IS NOT NULL
                        THEN excluded.embedding_dim
                        ELSE band_market_posts.embedding_dim
                    END,
                    scraped_at = excluded.scraped_at,
                    read_count = excluded.read_count,
                    author_name = COALESCE(NULLIF(excluded.author_name, ''), author_name),
                    photo_urls_json = COALESCE(
                        NULLIF(excluded.photo_urls_json, '[]'), photo_urls_json
                    ),
                    feature_tags_json = COALESCE(
                        NULLIF(excluded.feature_tags_json, '[]'), feature_tags_json
                    );
                """,
                rows,
            )
        return len(rows)

    def list_recent_posts(
        self,
        days: int = 60,
        *,
        only_own: bool = False,
        only_sold: bool | None = None,
        now: datetime | None = None,
    ) -> list[BandMarketPost]:
        """Return posts inside the recent window, newest first."""
        anchor = _as_kst(now or kst_now())
        cutoff = (anchor - timedelta(days=max(1, int(days)))).isoformat(
            timespec="seconds"
        )
        clauses = ["posted_at >= ?"]
        params: list[object] = [cutoff]
        if only_own:
            clauses.append("is_own_post = 1")
        if only_sold is not None:
            clauses.append("is_sold = ?")
            params.append(1 if only_sold else 0)
        where = " AND ".join(clauses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM band_market_posts WHERE {where} "
                "ORDER BY posted_at DESC, post_uid ASC;",
                tuple(params),
            ).fetchall()
        return [_post_from_row(row) for row in rows]

    def get_posts_by_uids(self, post_uids: Sequence[str]) -> dict[str, BandMarketPost]:
        """Load a bounded set of known posts for incremental de-duplication."""
        keys = list(dict.fromkeys(str(value) for value in post_uids if value))
        if not keys:
            return {}
        placeholders = ",".join("?" for _ in keys)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM band_market_posts WHERE post_uid IN ({placeholders});",
                tuple(keys),
            ).fetchall()
        return {str(row["post_uid"]): _post_from_row(row) for row in rows}

    def load_visual_index(
        self,
        days: int = 60,
        *,
        now: datetime | None = None,
    ) -> list[tuple[str, dict[str, Any], np.ndarray]]:
        """Return ``(post_uid, metadata, float32 vector)`` rows for similarity search."""
        anchor = _as_kst(now or kst_now())
        cutoff = (anchor - timedelta(days=max(1, int(days)))).isoformat(
            timespec="seconds"
        )
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT post_uid, post_url, posted_at, account_id, is_own_post,
                       body_text, brand, size, gender_target, category,
                        list_price_krw, comment_count, comments_summary, is_sold,
                        sold_price_krw, unsold_reason, thumbnail_path,
                        visual_embedding, embedding_dim, read_count,
                        author_name, photo_urls_json, feature_tags_json
                FROM band_market_posts
                WHERE posted_at >= ? AND visual_embedding IS NOT NULL
                ORDER BY posted_at DESC, post_uid ASC;
                """,
                (cutoff,),
            ).fetchall()
        index: list[tuple[str, dict[str, Any], np.ndarray]] = []
        for row in rows:
            blob = bytes(row["visual_embedding"])
            dim = int(row["embedding_dim"])
            expected = dim * np.dtype(np.float32).itemsize
            if dim <= 0 or len(blob) != expected:
                continue
            vector = np.frombuffer(blob, dtype=np.float32).astype(
                np.float32, copy=True
            )
            if vector.size == 0 or not np.isfinite(vector).all():
                continue
            norm = float(np.linalg.norm(vector))
            if norm <= 0:
                continue
            vector /= norm
            metadata = {
                key: row[key]
                for key in row.keys()
                if key not in {"visual_embedding"}
            }
            index.append((str(row["post_uid"]), dict(metadata), vector))
        return index

    def get_learning_summary(self) -> dict[str, Any]:
        """Aggregate sold/unsold counts plus gender/category price guardrails."""
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT gender_target, category, brand, list_price_krw,
                       is_sold, sold_price_krw, unsold_reason
                FROM band_market_posts;
                """
            ).fetchall()
        records = [dict(row) for row in rows]
        summary = _bucket(records)
        summary["total"] = len(records)
        by_gender: dict[str, dict[str, Any]] = {}
        by_category: dict[str, dict[str, Any]] = {}
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        reasons: dict[str, int] = {}
        for record in records:
            gender = str(record.get("gender_target") or "UNISEX")
            category = str(record.get("category") or "기타")
            by_gender.setdefault(gender, []).append(record)
            by_category.setdefault(category, []).append(record)
            groups.setdefault((gender, category), []).append(record)
            reason = str(record.get("unsold_reason") or "").strip()
            if reason:
                reasons[reason] = reasons.get(reason, 0) + 1
        summary["by_gender"] = {
            key: _bucket(value) for key, value in sorted(by_gender.items())
        }
        summary["by_category"] = {
            key: _bucket(value) for key, value in sorted(by_category.items())
        }
        summary["groups"] = [
            {"gender_target": gender, "category": category, **_bucket(value)}
            for (gender, category), value in sorted(groups.items())
        ]
        summary["unsold_reasons"] = dict(
            sorted(reasons.items(), key=lambda item: (-item[1], item[0]))
        )
        return summary

    def record_learning_run(
        self,
        *,
        scope: str,
        total_scanned: int,
        sold_count: int,
        unsold_count: int,
        started_at: str,
        finished_at: str | None = None,
        run_id: str | None = None,
    ) -> BandLearningRun:
        """Persist one read-only scan audit row."""
        normalized_scope = str(scope or "").strip().upper()
        if normalized_scope not in {"FEED_60D", "MY_POSTS_30D"}:
            raise ValueError("scope must be FEED_60D or MY_POSTS_30D")
        run = BandLearningRun(
            run_id=run_id or generate_id("bandlearn"),
            scope=normalized_scope,
            total_scanned=max(0, int(total_scanned)),
            sold_count=max(0, int(sold_count)),
            unsold_count=max(0, int(unsold_count)),
            started_at=started_at,
            finished_at=finished_at or kst_now_iso(),
        )
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO band_learning_runs (
                    run_id, scope, total_scanned, sold_count, unsold_count,
                    started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    run.run_id,
                    run.scope,
                    run.total_scanned,
                    run.sold_count,
                    run.unsold_count,
                    run.started_at,
                    run.finished_at,
                ),
            )
        return run

    def list_learning_runs(self, limit: int = 20) -> list[BandLearningRun]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM band_learning_runs "
                "ORDER BY finished_at DESC, run_id DESC LIMIT ?;",
                (max(1, int(limit)),),
            ).fetchall()
        return [
            BandLearningRun(
                run_id=str(row["run_id"]),
                scope=str(row["scope"]),
                total_scanned=int(row["total_scanned"]),
                sold_count=int(row["sold_count"]),
                unsold_count=int(row["unsold_count"]),
                started_at=str(row["started_at"]),
                finished_at=str(row["finished_at"]),
            )
            for row in rows
        ]


def _as_kst(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=KST)
    return value.astimezone(KST)


__all__ = [
    "BandLearningRepository",
    "BandLearningRun",
    "BandMarketPost",
]

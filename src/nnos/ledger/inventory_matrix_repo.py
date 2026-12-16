"""Ledger repository for inventory matrix, BAND reconciliation, and liquidation reads."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Literal

from nnos.domain.entities import KST, kst_now
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.connection import LedgerDatabase


@dataclass(frozen=True, slots=True)
class InventoryMatrixRow:
    """A SKU and its best-effort Bunjang/media projection for one virtualized row."""

    sku_id: str
    pid: str
    title: str
    brand: str
    category: str
    gender_target: str
    size: str
    market_tier: str
    visual_grade: str
    sku_state: str
    season_status: str
    price_krw: int
    ai_price_krw: int | None
    listing_status: str
    hidden: bool | None
    sync_status: str
    registered_at: str | None
    age_days: int | None
    views: int | None
    likes: int | None
    thumbnail_path: str | None
    tags: tuple[str, ...]
    lock_version: int
    band_only: bool = False
    bunjang_linked: bool = False
    band_linked: bool = False
    channel_recommendation: str = ""
    channel_recommendation_reason: str = ""

    @property
    def daily_views(self) -> float | None:
        if self.views is None or self.age_days is None:
            return None
        return self.views / max(1, self.age_days)


@dataclass(frozen=True, slots=True)
class BandScanPost:
    """One own BAND post consumed by the sold-scan tab."""

    post_uid: str
    post_url: str
    account_id: str
    body_text: str
    brand: str
    size: str
    list_price_krw: int
    comment_count: int
    comments_summary: str
    is_sold: int
    sold_price_krw: int | None
    unsold_reason: str
    posted_at: str


@dataclass(frozen=True, slots=True)
class BandScanSku:
    """One inventory SKU that a BAND post may still be matched against."""

    sku_id: str
    title: str
    brand: str
    size: str
    thumbnail_path: str = ""


@dataclass(frozen=True, slots=True)
class BandScanRows:
    """Snapshot of own BAND posts and open SKUs for the sold-scan tab."""

    posts: tuple[BandScanPost, ...]
    skus: tuple[BandScanSku, ...]


@dataclass(frozen=True, slots=True)
class InventoryMatrixFilters:
    """Supported matrix filter values; ``ALL`` disables a categorical filter."""

    search: str = ""
    visibility: str = "ALL"
    sync: str = "ALL"
    market_tier: str = "ALL"
    visual_grade: str = "ALL"
    season: str = "ALL"
    gender: str = "ALL"
    category: str = "ALL"
    age: str = "ALL"
    operating_status: str = "ALL"
    channel: str = "ALL"


PAGE_SIZE = 50
SortDirection = Literal["ASC", "DESC"]


_SORT_COLUMNS = {
    "listed_at": "COALESCE(l.published_at, s.first_listed_at, s.sourced_at)",
    "PID": "COALESCE(l.remote_listing_id, '')",
    "상품명": "s.title COLLATE NOCASE",
    "브랜드": "s.brand COLLATE NOCASE",
    "카테고리": "s.category COLLATE NOCASE",
    "성별/사이즈": "(COALESCE(s.gender_target, '') || ' ' || COALESCE(s.size, '')) COLLATE NOCASE",
    "3-Tier · 등급": (
        "upper(COALESCE(json_extract(s.attributes_json, '$.market_tier'), 'MAINSTREAM'))",
        "upper(COALESCE(json_extract(s.attributes_json, '$.visual_condition_grade'), 'A'))",
    ),
    "상품 상태": "s.state",
    "시즌": "season_status",
    "현재가": "COALESCE(NULLIF(l.listed_price_krw, 0), s.base_list_price_krw, 0)",
    "AI추천가": (
        "COALESCE(CAST(json_extract(s.attributes_json, '$.ai_recommended_price_krw') AS INTEGER), "
        "CAST(json_extract(s.attributes_json, '$.ai_suggested_price_krw') AS INTEGER), "
        "CAST(json_extract(s.attributes_json, "
        "'$.bunjang_price_evidence.recommended_krw') AS INTEGER), -1)"
    ),
    "노출": (
        "COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), "
        "json_extract(l.channel_payload_json, '$.bunjang_hidden'), "
        "CASE WHEN l.listing_status = 'DELISTED' THEN 1 ELSE 0 END)"
    ),
    "동기화": (
        "CASE WHEN COALESCE(l.error_detail, '') != '' "
        "OR l.listing_status = 'RECONCILE_REQUIRED' THEN 'ERROR' "
        "WHEN COALESCE(json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0) = 1 "
        "OR COALESCE(json_array_length(json_extract(s.attributes_json, "
        "'$.bunjang_dirty_fields')), 0) > 0 OR l.last_synced_at IS NULL THEN 'DIRTY' "
        "ELSE 'SYNCED' END"
    ),
    "등록일/경과": (
        "COALESCE(json_extract(l.channel_payload_json, '$.bunjang_registered_at'), "
        "json_extract(s.attributes_json, '$.bunjang_registered_at'), "
        "l.published_at, s.first_listed_at, s.sourced_at)"
    ),
    "조회/일평균 · 찜": (
        "CAST(COALESCE(json_extract(s.attributes_json, '$.bunjang_views'), "
        "json_extract(l.channel_payload_json, '$.bunjang_views'), -1) AS INTEGER)",
        "CAST(COALESCE(json_extract(s.attributes_json, '$.bunjang_likes'), "
        "json_extract(l.channel_payload_json, '$.bunjang_likes'), -1) AS INTEGER)",
    ),
}


def _sort_expressions(sort_by: str, today: date) -> tuple[str, ...]:
    month = today.month
    if sort_by == "시즌":
        season = (
            "upper(COALESCE(json_extract(s.attributes_json, "
            "'$.garment_season'), 'ALL_SEASON'))"
        )
        return (
            "CASE "
            f"WHEN ({season} = 'WINTER' AND {month} IN (12, 1, 2)) "
            f"OR ({season} = 'SUMMER' AND {month} IN (6, 7, 8)) "
            f"OR ({season} = 'SPRING_FALL' AND {month} IN (3, 4, 9, 10)) THEN 'PEAK' "
            f"WHEN ({season} = 'WINTER' AND {month} IN (3, 11)) "
            f"OR ({season} = 'SUMMER' AND {month} IN (5, 9)) "
            f"OR ({season} = 'SPRING_FALL' AND {month} IN (2, 5, 8, 11)) THEN 'SHOULDER' "
            f"WHEN {season} IN ('WINTER', 'SUMMER', 'SPRING_FALL') THEN 'OFF_SEASON' "
            "ELSE 'SHOULDER' END",
        )
    if sort_by == "등록일/경과":
        return (f"julianday({_SORT_COLUMNS[sort_by]})",)
    if sort_by == "조회/일평균 · 찜":
        views = (
            "CAST(COALESCE(json_extract(s.attributes_json, '$.bunjang_views'), "
            "json_extract(l.channel_payload_json, '$.bunjang_views'), -1) AS REAL)"
        )
        likes = (
            "CAST(COALESCE(json_extract(s.attributes_json, '$.bunjang_likes'), "
            "json_extract(l.channel_payload_json, '$.bunjang_likes'), -1) AS INTEGER)"
        )
        registered_at = _SORT_COLUMNS["등록일/경과"]
        daily_views = (
            f"CASE WHEN {views} < 0 THEN -1 ELSE {views} / "
            f"MAX(1.0, julianday('{today.isoformat()}') - "
            f"julianday({registered_at})) END"
        )
        return (views, daily_views, likes)
    expressions = _SORT_COLUMNS.get(sort_by)
    if expressions is None:
        raise ValueError(f"지원하지 않는 정렬 컬럼: {sort_by}")
    if isinstance(expressions, str):
        return (expressions,)
    return tuple(expressions)


def band_post_url_key(post_url: object) -> str:
    """Normalize a BAND post URL so stored sold references and scan rows match."""
    return str(post_url or "").strip().split("#", 1)[0].rstrip("/")


def _as_object(value: object) -> dict[str, Any]:
    try:
        decoded = json.loads(str(value or "{}"))
    except (TypeError, ValueError):
        return {}
    return decoded if isinstance(decoded, dict) else {}


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if not isinstance(value, (int, float, str)):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if number >= 0 else None


def _date_value(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST).date()


class InventoryMatrixRepository:
    """Fetch matrix projections and BAND reconciliation data without per-SKU lookups."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._db = db

    def list_rows(
        self,
        filters: InventoryMatrixFilters | None = None,
        *,
        now: datetime | None = None,
        include_terminal: bool = False,
        sku_ids: Sequence[str] | None = None,
        page: int | None = None,
        page_size: int = PAGE_SIZE,
        sort_by: str = "listed_at",
        sort_dir: SortDirection = "DESC",
    ) -> list[InventoryMatrixRow]:
        rows, _total = self.list_page(
            filters,
            now=now,
            include_terminal=include_terminal,
            sku_ids=sku_ids,
            page=page,
            page_size=page_size,
            sort_by=sort_by,
            sort_dir=sort_dir,
        )
        return rows

    def list_page(
        self,
        filters: InventoryMatrixFilters | None = None,
        *,
        now: datetime | None = None,
        include_terminal: bool = False,
        sku_ids: Sequence[str] | None = None,
        page: int | None = 1,
        page_size: int = PAGE_SIZE,
        sort_by: str = "listed_at",
        sort_dir: SortDirection = "DESC",
    ) -> tuple[list[InventoryMatrixRow], int]:
        """Return one database-paginated page and the matching total row count."""
        options = filters or InventoryMatrixFilters()
        if page is not None and page < 1:
            raise ValueError("page must be >= 1")
        if page_size < 1:
            raise ValueError("page_size must be >= 1")
        if sort_dir not in {"ASC", "DESC"}:
            raise ValueError(f"지원하지 않는 정렬 방향: {sort_dir}")
        captured = now or kst_now()
        if captured.tzinfo is None:
            captured = captured.replace(tzinfo=KST)
        today = captured.astimezone(KST).date()
        bunjang_linked_expr = (
            "(l.channel_code = 'bunjang' AND ("
            "COALESCE(l.remote_listing_id, '') != '' "
            "OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE') "
            "OR (s.state = 'SOLD' AND l.listing_id IS NOT NULL)))"
        )
        channel_mode = str(options.channel or "ALL").upper()
        if channel_mode == "BUNJANG":
            clauses = [bunjang_linked_expr]
        elif channel_mode == "BAND":
            clauses = ["b.sku_id IS NOT NULL"]
        elif channel_mode == "UNLINKED":
            clauses = ["l.listing_id IS NULL", "b.sku_id IS NULL"]
        else:
            clauses = [f"({bunjang_linked_expr} OR b.sku_id IS NOT NULL)"]
        if not include_terminal:
            clauses.append("s.state != 'LIQUIDATED'")
        search = options.search.strip()
        params: list[object] = []
        if sku_ids is not None:
            requested = tuple(
                dict.fromkeys(str(sku_id) for sku_id in sku_ids if str(sku_id))
            )
            if not requested:
                return [], 0
            placeholders = ",".join("?" for _ in requested)
            clauses.append(f"s.sku_id IN ({placeholders})")
            params.extend(requested)
        if search:
            like = f"%{search}%"
            clauses.append(
                "(s.title LIKE ? COLLATE NOCASE OR s.brand LIKE ? COLLATE NOCASE "
                "OR COALESCE(l.remote_listing_id, '') LIKE ? COLLATE NOCASE "
                "OR COALESCE(json_extract(s.attributes_json, '$.hashtags'), '') "
                "LIKE ? COLLATE NOCASE)"
            )
            params.extend((like, like, like, like))
        for option, expression in (
            (
                options.market_tier,
                "upper(COALESCE(json_extract(s.attributes_json, '$.market_tier'), 'MAINSTREAM'))",
            ),
            (
                options.visual_grade,
                "upper(COALESCE(json_extract(s.attributes_json, '$.visual_condition_grade'), 'A'))",
            ),
            (options.gender, "s.gender_target"),
            (options.category, "s.category"),
        ):
            if option != "ALL":
                clauses.append(f"{expression} = ?")
                params.append(
                    option.upper()
                    if option in {options.market_tier, options.visual_grade, options.gender}
                    else option
                )
        if options.visibility == "VISIBLE":
            clauses.append(
                "COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), "
                "json_extract(l.channel_payload_json, '$.bunjang_hidden'), 0) = 0 "
                "AND l.listing_status = 'ACTIVE'"
            )
        elif options.visibility == "HIDDEN":
            clauses.append(
                "(COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), "
                "json_extract(l.channel_payload_json, '$.bunjang_hidden'), 0) = 1 "
                "OR l.listing_status = 'DELISTED')"
            )
        if options.sync == "SYNCED":
            clauses.append(
                "l.last_synced_at IS NOT NULL AND l.error_detail = '' "
                "AND COALESCE(json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0) = 0 "
                "AND COALESCE(json_array_length(json_extract(s.attributes_json, "
                "'$.bunjang_dirty_fields')), 0) = 0"
            )
        elif options.sync == "DIRTY":
            clauses.append(
                "(COALESCE(json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0) = 1 "
                "OR COALESCE(json_array_length(json_extract(s.attributes_json, "
                "'$.bunjang_dirty_fields')), 0) > 0 OR l.last_synced_at IS NULL) "
                "AND COALESCE(l.error_detail, '') = ''"
            )
        elif options.sync == "ERROR":
            clauses.append(
                "(COALESCE(l.error_detail, '') != '' OR l.listing_status = 'RECONCILE_REQUIRED')"
            )

        if options.operating_status == "ACTIVE_ONLY":
            clauses.append("s.state != 'SOLD' AND COALESCE(l.listing_status, '') != 'SOLD_HERE'")
        elif options.operating_status == "VISIBLE":
            clauses.append(
                "l.listing_status = 'ACTIVE' AND COALESCE("
                "json_extract(s.attributes_json, '$.bunjang_hidden'), "
                "json_extract(l.channel_payload_json, '$.bunjang_hidden'), 0) = 0"
            )
        elif options.operating_status == "HIDDEN":
            clauses.append(
                "(l.listing_status = 'DELISTED' OR COALESCE("
                "json_extract(s.attributes_json, '$.bunjang_hidden'), "
                "json_extract(l.channel_payload_json, '$.bunjang_hidden'), 0) = 1)"
            )
        elif options.operating_status == "DIRTY":
            clauses.append(
                "(COALESCE(json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0) = 1 "
                "OR COALESCE(json_array_length(json_extract(s.attributes_json, "
                "'$.bunjang_dirty_fields')), 0) > 0 OR l.last_synced_at IS NULL) "
                "AND COALESCE(l.error_detail, '') = '' "
                "AND l.listing_status != 'RECONCILE_REQUIRED'"
            )
        elif options.operating_status == "SOLD":
            if channel_mode == "BUNJANG":
                clauses.append(
                    "(l.listing_status = 'SOLD_HERE' "
                    "OR (s.state = 'SOLD' AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'))"
                )
            elif channel_mode == "BAND":
                clauses.append(
                    "(s.state = 'SOLD' AND LOWER(COALESCE(s.sold_channel, '')) = 'band')"
                )
            else:
                clauses.append("(s.state = 'SOLD' OR l.listing_status = 'SOLD_HERE')")

        if options.season != "ALL":
            month = today.month
            season_expr = (
                "CASE "
                f"WHEN (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'WINTER' AND {month} IN (12, 1, 2)) "
                f"OR (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'SUMMER' AND {month} IN (6, 7, 8)) "
                f"OR (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'SPRING_FALL' AND {month} IN (3, 4, 9, 10)) "
                "THEN 'PEAK' "
                f"WHEN (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'WINTER' AND {month} IN (3, 11)) "
                f"OR (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'SUMMER' AND {month} IN (5, 9)) "
                f"OR (upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                f"'ALL_SEASON')) = 'SPRING_FALL' AND {month} IN (2, 5, 8, 11)) "
                "THEN 'SHOULDER' "
                "WHEN upper(COALESCE(json_extract(s.attributes_json, '$.garment_season'), "
                "'ALL_SEASON')) IN ('WINTER', 'SUMMER', 'SPRING_FALL') "
                "THEN 'OFF_SEASON' ELSE 'SHOULDER' END"
            )
            clauses.append(f"({season_expr}) = ?")
            params.append(options.season.upper())
        if options.age != "ALL":
            thresholds = {"7+": 7, "14+": 14, "30+": 30}
            minimum_days = thresholds.get(options.age)
            if minimum_days is None:
                raise ValueError(f"지원하지 않는 경과일 필터: {options.age}")
            registered_expr = (
                "COALESCE(json_extract(l.channel_payload_json, '$.bunjang_registered_at'), "
                "json_extract(s.attributes_json, '$.bunjang_registered_at'), "
                "l.published_at, s.first_listed_at, s.sourced_at)"
            )
            clauses.append(f"julianday(?) - julianday({registered_expr}) >= ?")
            params.extend((today.isoformat(), minimum_days))

        sort_expressions = _sort_expressions(sort_by, today)
        ordering = ", ".join(
            f"{expression} {sort_dir}" for expression in sort_expressions
        )
        ordering += ", s.sku_code ASC, s.sku_id ASC"

        sql = f"""
            WITH ranked_listing AS (
                SELECT l.*,
                       ROW_NUMBER() OVER (
                           PARTITION BY l.sku_id
                           ORDER BY CASE l.listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                                    l.updated_at DESC, l.listing_id
                       ) AS row_number
                FROM channel_listings AS l
                WHERE l.channel_code = 'bunjang'
            ), band_links AS (
                SELECT DISTINCT sku_id
                FROM channel_listings
                WHERE channel_code = 'band' AND COALESCE(sku_id, '') != ''
                UNION
                SELECT DISTINCT sku_id
                FROM band_market_posts
                WHERE COALESCE(sku_id, '') != ''
                UNION
                SELECT DISTINCT sku_id
                FROM cross_channel_links
                WHERE channel_code = 'band' AND match_status != 'UNLINKED'
            ), ranked_media AS (
                SELECT m.sku_id,
                       COALESCE(m.studio_path, m.original_path) AS thumbnail_path,
                       ROW_NUMBER() OVER (
                           PARTITION BY m.sku_id
                           ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id
                       ) AS row_number
                FROM sku_media AS m
                WHERE m.storage_tier != 'PURGED_VECTOR_KEPT'
            )
            SELECT s.sku_id, s.title, s.brand, s.category, s.gender_target, s.size,
                   s.state, s.base_list_price_krw, s.lock_version, s.attributes_json,
                   s.first_listed_at, s.sourced_at,
                   l.listing_id AS bunjang_listing_id,
                   l.remote_listing_id, l.listed_price_krw, l.listing_status,
                   l.last_synced_at, l.error_detail, l.channel_payload_json, l.published_at,
                   CASE WHEN b.sku_id IS NOT NULL THEN 1 ELSE 0 END AS has_band_link,
                   m.thumbnail_path
            FROM skus AS s
             LEFT JOIN ranked_listing AS l ON l.sku_id = s.sku_id AND l.row_number = 1
             LEFT JOIN band_links AS b ON b.sku_id = s.sku_id
             LEFT JOIN ranked_media AS m ON m.sku_id = s.sku_id AND m.row_number = 1
             WHERE {" AND ".join(clauses)}
              ORDER BY {ordering}
              {"LIMIT ? OFFSET ?" if page is not None else ""};
        """
        with self._db.read_connection() as conn:
            owns_snapshot = not conn.in_transaction
            if owns_snapshot:
                conn.execute("BEGIN;")
            count_sql = f"""
                WITH ranked_listing AS (
                    SELECT l.*, ROW_NUMBER() OVER (
                        PARTITION BY l.sku_id
                        ORDER BY CASE l.listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                                 l.updated_at DESC, l.listing_id
                    ) AS row_number
                    FROM channel_listings AS l WHERE l.channel_code = 'bunjang'
                ), band_links AS (
                    SELECT DISTINCT sku_id
                    FROM channel_listings
                    WHERE channel_code = 'band' AND COALESCE(sku_id, '') != ''
                    UNION
                    SELECT DISTINCT sku_id
                    FROM band_market_posts
                    WHERE COALESCE(sku_id, '') != ''
                    UNION
                    SELECT DISTINCT sku_id
                    FROM cross_channel_links
                    WHERE channel_code = 'band' AND match_status != 'UNLINKED'
                )
                SELECT COUNT(*) AS total
                FROM skus AS s
                LEFT JOIN ranked_listing AS l ON l.sku_id = s.sku_id AND l.row_number = 1
                LEFT JOIN band_links AS b ON b.sku_id = s.sku_id
                WHERE {" AND ".join(clauses)};
            """
            try:
                total = int(conn.execute(count_sql, params).fetchone()["total"])
                query_params = list(params)
                if page is not None:
                    query_params.extend((page_size, (page - 1) * page_size))
                rows = conn.execute(sql, query_params).fetchall()
            except Exception:
                if owns_snapshot:
                    conn.execute("ROLLBACK;")
                raise
            else:
                if owns_snapshot:
                    conn.execute("COMMIT;")
        result: list[InventoryMatrixRow] = []
        for row in rows:
            attributes = _as_object(row["attributes_json"])
            payload = _as_object(row["channel_payload_json"])
            registered_value = (
                payload.get("bunjang_registered_at")
                or attributes.get("bunjang_registered_at")
                or row["published_at"]
                or row["first_listed_at"]
            )
            registered_date = _date_value(registered_value)
            age_days = max(0, (today - registered_date).days) if registered_date else None
            tags_value = attributes.get("hashtags", [])
            if isinstance(tags_value, str):
                tags = tuple(
                    tag.strip().removeprefix("#") for tag in tags_value.split(",") if tag.strip()
                )
            elif isinstance(tags_value, list):
                tags = tuple(
                    str(tag).strip().removeprefix("#") for tag in tags_value if str(tag).strip()
                )
            else:
                tags = ()
            dirty_fields = attributes.get("bunjang_dirty_fields")
            dirty = attributes.get("bunjang_sync_dirty") is True or bool(
                dirty_fields if isinstance(dirty_fields, list) else []
            )
            error_detail = str(row["error_detail"] or "")
            sync_status = (
                "ERROR"
                if error_detail or row["listing_status"] == "RECONCILE_REQUIRED"
                else "DIRTY"
                if dirty or row["last_synced_at"] is None
                else "SYNCED"
            )
            hidden_value = attributes.get("bunjang_hidden", payload.get("bunjang_hidden"))
            hidden = (
                hidden_value
                if isinstance(hidden_value, bool)
                else (row["listing_status"] == "DELISTED" if row["listing_status"] else None)
            )
            views = _non_negative_int(attributes.get("bunjang_views", payload.get("bunjang_views")))
            likes = _non_negative_int(attributes.get("bunjang_likes", payload.get("bunjang_likes")))
            price = _non_negative_int(row["listed_price_krw"])
            ai_price = _non_negative_int(
                attributes.get("ai_recommended_price_krw", attributes.get("ai_suggested_price_krw"))
            )
            if ai_price is None and isinstance(attributes.get("bunjang_price_evidence"), dict):
                ai_price = _non_negative_int(
                    attributes["bunjang_price_evidence"].get("recommended_krw")
                )
            garment_season = str(attributes.get("garment_season") or "ALL_SEASON").upper()
            current_season_status = season_status_for_month(garment_season, today.month)
            result.append(
                InventoryMatrixRow(
                    sku_id=str(row["sku_id"]),
                    pid=str(row["remote_listing_id"] or ""),
                    title=str(row["title"] or ""),
                    brand=str(row["brand"] or ""),
                    category=str(row["category"] or ""),
                    gender_target=str(row["gender_target"] or ""),
                    size=str(row["size"] or ""),
                    market_tier=str(attributes.get("market_tier") or "MAINSTREAM").upper(),
                    visual_grade=str(attributes.get("visual_condition_grade") or "A").upper(),
                    sku_state=str(row["state"]),
                    season_status=current_season_status,
                    price_krw=price or _non_negative_int(row["base_list_price_krw"]) or 0,
                    ai_price_krw=ai_price,
                    listing_status=str(row["listing_status"] or "DRAFT"),
                    hidden=hidden,
                    sync_status=sync_status,
                    registered_at=str(registered_value) if registered_value else None,
                    age_days=age_days,
                    views=views,
                    likes=likes,
                    thumbnail_path=str(row["thumbnail_path"]) if row["thumbnail_path"] else None,
                    tags=tags,
                    lock_version=int(row["lock_version"]),
                    band_only=attributes.get("band_only") is True,
                    bunjang_linked=bool(row["bunjang_listing_id"] or row["remote_listing_id"]),
                    band_linked=bool(row["has_band_link"]),
                )
            )
        return result, total


    def summarize_bunjang_hub(self) -> dict[str, int]:
        """Return live Bunjang channel summary counts for the operations hub."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                """
                WITH ranked_listing AS (
                    SELECT l.*,
                           ROW_NUMBER() OVER (
                               PARTITION BY l.sku_id
                               ORDER BY CASE l.listing_status WHEN 'ACTIVE' THEN 0 ELSE 1 END,
                                        l.updated_at DESC, l.listing_id
                           ) AS row_number
                    FROM channel_listings AS l
                    WHERE l.channel_code = 'bunjang'
                )
                SELECT
                    COUNT(*) AS total,
                    SUM(CASE WHEN l.listing_status = 'ACTIVE'
                             AND COALESCE(
                                 json_extract(s.attributes_json, '$.bunjang_hidden'),
                                 json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                 0
                             ) = 0
                             THEN 1 ELSE 0 END) AS visible,
                    SUM(CASE WHEN l.listing_status = 'DELISTED'
                             OR COALESCE(
                                 json_extract(s.attributes_json, '$.bunjang_hidden'),
                                 json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                 0
                             ) = 1
                             THEN 1 ELSE 0 END) AS hidden,
                    SUM(CASE WHEN COALESCE(
                                 json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0
                             ) = 1
                             OR COALESCE(
                                 json_array_length(
                                     json_extract(s.attributes_json, '$.bunjang_dirty_fields')
                                 ), 0
                             ) > 0
                             THEN 1 ELSE 0 END) AS dirty,
                    SUM(CASE WHEN length(trim(COALESCE(s.title, ''))) > 40
                             OR COALESCE(s.base_list_price_krw, 0) < 1000
                             OR (COALESCE(s.base_list_price_krw, 0) % 100) != 0
                             THEN 1 ELSE 0 END) AS validation_warnings
                FROM skus AS s
                JOIN ranked_listing AS l ON l.sku_id = s.sku_id AND l.row_number = 1
                WHERE s.state NOT IN ('SOLD', 'LIQUIDATED')
                  AND (COALESCE(l.remote_listing_id, '') != ''
                       OR l.listing_status IN ('ACTIVE', 'DELISTED'));
                """
            ).fetchone()
            today_iso = datetime.now(KST).date().isoformat()
            sold_row = conn.execute(
                """
                WITH bunjang_sales AS (
                    SELECT final_sold_price_krw AS price_krw, sold_at
                    FROM sale_outcomes
                    WHERE UPPER(channel_code) = 'BUNJANG'
                      AND date(sold_at) >= date(?, '-30 day')
                    UNION ALL
                    SELECT sold_price_krw AS price_krw, sold_at
                    FROM historical_sale_records
                    WHERE UPPER(channel_code) = 'BUNJANG'
                      AND date(sold_at) >= date(?, '-30 day')
                )
                SELECT COUNT(*) AS sold_30d, COALESCE(SUM(price_krw), 0) AS rev
                FROM bunjang_sales;
                """,
                (today_iso, today_iso),
            ).fetchone()
            try:
                link_row = conn.execute(
                    """
                    SELECT COUNT(DISTINCT cl.sku_id) AS linked
                    FROM cross_channel_links AS cl
                    JOIN channel_listings AS b
                      ON b.sku_id = cl.sku_id AND b.channel_code = 'bunjang'
                    WHERE cl.channel_code = 'band'
                      AND cl.match_status != 'UNLINKED'
                      AND COALESCE(cl.sku_id, '') != '';
                    """
                ).fetchone()
                band_linked = int(link_row["linked"] or 0) if link_row else 0
            except Exception:
                band_linked = 0
        return {
            "total": int(row["total"] or 0) if row else 0,
            "visible": int(row["visible"] or 0) if row else 0,
            "hidden": int(row["hidden"] or 0) if row else 0,
            "dirty": int(row["dirty"] or 0) if row else 0,
            "validation_warnings": int(row["validation_warnings"] or 0) if row else 0,
            "sold_30d": int(sold_row["sold_30d"] or 0) if sold_row else 0,
            "sold_30d_revenue_krw": int(sold_row["rev"] or 0) if sold_row else 0,
            "band_linked_1to1": band_linked,
        }

    def get_band_daily_last_succeeded_at(self) -> str:
        """Return the cashflow HUD's last Band daily-sync success timestamp."""
        with self._db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_succeeded_at FROM scheduler_checkpoints WHERE task_key = ?;",
                ("band_daily_sync_2130",),
            ).fetchone()
        return str(row["last_succeeded_at"] or "") if row else ""

    def load_band_sold_brand_counts(self) -> dict[str, int]:
        """Return brand counts for confirmed, priced BAND sales in the market ledger."""
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT TRIM(brand) AS brand, COUNT(*) AS sold_count
                FROM band_market_posts
                WHERE is_sold = 1
                  AND sold_price_krw IS NOT NULL
                  AND sold_price_krw > 0
                  AND TRIM(COALESCE(brand, '')) != ''
                GROUP BY TRIM(brand) COLLATE NOCASE;
                """
            ).fetchall()
        return {str(row["brand"]): int(row["sold_count"]) for row in rows}

    def list_sold_reconcile_rows(self) -> list[dict[str, Any]]:
        """Return terminal/hidden SKUs plus confirmed Band-only sales for reconciliation."""
        with self._db.read_connection() as conn:
            sku_rows = conn.execute(
                """
                WITH ranked_media AS (
                    SELECT m.sku_id,
                           COALESCE(NULLIF(m.studio_path, ''), NULLIF(m.original_path, ''))
                               AS thumbnail_path,
                           ROW_NUMBER() OVER (
                               PARTITION BY m.sku_id
                               ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id ASC
                           ) AS row_number
                    FROM sku_media AS m
                )
                SELECT s.sku_id, s.title, s.brand, s.state, s.sold_channel,
                       s.final_sold_price, s.sold_at, s.attributes_json,
                       media.thumbnail_path,
                       EXISTS (
                           SELECT 1
                           FROM channel_listings AS hidden_listing
                           WHERE hidden_listing.sku_id = s.sku_id
                             AND hidden_listing.channel_code = 'bunjang'
                             AND hidden_listing.listing_status = 'DELISTED'
                       ) AS has_bunjang_hidden
                FROM skus AS s
                LEFT JOIN ranked_media AS media
                  ON media.sku_id = s.sku_id AND media.row_number = 1
                WHERE s.state IN ('SOLD', 'LIQUIDATED')
                   OR EXISTS (
                       SELECT 1
                       FROM channel_listings AS hidden_listing
                       WHERE hidden_listing.sku_id = s.sku_id
                         AND hidden_listing.channel_code = 'bunjang'
                         AND hidden_listing.listing_status = 'DELISTED'
                   );
                """
            ).fetchall()
            listing_rows = conn.execute(
                """
                SELECT sku_id, remote_listing_id, listing_status,
                       listed_price_krw, updated_at, listing_id
                FROM channel_listings
                WHERE channel_code = 'bunjang'
                ORDER BY sku_id ASC, updated_at DESC, listing_id DESC;
                """
            ).fetchall()
            band_only_rows = conn.execute(
                """
                SELECT post_url, body_text, brand, list_price_krw,
                       sold_price_krw, posted_at
                FROM band_market_posts
                WHERE is_own_post = 1
                  AND unsold_reason = 'CONFIRMED_BAND_ONLY'
                ORDER BY posted_at DESC, post_url ASC;
                """
            ).fetchall()
            has_band_ledger = conn.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'band_ledger_posts' LIMIT 1;"
            ).fetchone()
            band_ledger_sold_rows = (
                conn.execute(
                    """
                    SELECT bp.band_pid, bp.post_url, bp.title, bp.brand,
                           bp.list_price_krw, bp.sold_price_krw, bp.posted_at,
                           bp.thumbnail_path, cl.sku_id AS linked_sku_id
                    FROM band_ledger_posts AS bp
                    LEFT JOIN cross_channel_links AS cl
                      ON cl.remote_pid = bp.band_pid
                     AND LOWER(cl.channel_code) = 'band'
                     AND cl.match_status != 'UNLINKED'
                    WHERE bp.post_status = 'SOLD'
                    ORDER BY bp.posted_at DESC, bp.band_pid DESC;
                    """
                ).fetchall()
                if has_band_ledger is not None
                else []
            )

        latest_listing: dict[str, Any] = {}
        for listing in listing_rows:
            latest_listing.setdefault(str(listing["sku_id"]), listing)

        band_sold_by_sku: dict[str, Any] = {}
        band_ledger_unlinked_sold: list[Any] = []
        for brow in band_ledger_sold_rows:
            linked_id = str(brow["linked_sku_id"] or "").strip()
            if linked_id:
                band_sold_by_sku.setdefault(linked_id, brow)
            else:
                band_ledger_unlinked_sold.append(brow)

        result: list[dict[str, Any]] = []
        for row in sku_rows:
            sku_id = str(row["sku_id"] or "")
            state = str(row["state"] or "")
            sold_channel = str(row["sold_channel"] or "").casefold()
            band_sold_row = band_sold_by_sku.get(sku_id)
            is_sold = state in {"SOLD", "LIQUIDATED"} or band_sold_row is not None
            if band_sold_row is not None and not sold_channel:
                sold_channel = "band"
            listing = latest_listing.get(sku_id)
            listing_status = str(listing["listing_status"] or "") if listing else ""
            remote_listing_id = str(listing["remote_listing_id"] or "") if listing else ""
            listed_price = listing["listed_price_krw"] if listing else None
            attributes = _as_object(row["attributes_json"])
            bunjang_pid = remote_listing_id or str(attributes.get("bunjang_pid") or "")

            non_bj_channel_labels = {
                "band": "밴드",
                "karrot": "당근",
                "direct_chat": "직거래",
                "fruits": "후르츠",
                "other": "기타",
            }
            if is_sold:
                if sold_channel in non_bj_channel_labels and listing_status == "ACTIVE":
                    reconcile_code = "BAND_SOLD_BJ_ACTIVE"
                    short = non_bj_channel_labels[sold_channel]
                    reconcile_label = (
                        "⚠️ 번장 숨김 필요"
                        if sold_channel == "band"
                        else f"⚠️ 번장 숨김 필요 ({short}판매)"
                    )
                elif sold_channel in non_bj_channel_labels and listing_status == "DELISTED":
                    reconcile_code = "OK_BAND_HIDDEN"
                    short = non_bj_channel_labels[sold_channel]
                    reconcile_label = f"정상 ({short}판매·번장숨김)"
                elif sold_channel == "bunjang":
                    reconcile_code = "OK_BJ_SOLD"
                    reconcile_label = "정상 (번장 판매)"
                elif not listing_status:
                    reconcile_code = "OK_NO_BJ"
                    reconcile_label = "정상 (번장 미등록)"
                else:
                    reconcile_code = "OK_OTHER"
                    reconcile_label = "정상 (판매완료)"
            else:
                reconcile_code = "BJ_HIDDEN_UNSOLD"
                reconcile_label = "⚠️ 판매기록 없는 숨김"

            double_sale_warning = attributes.get("double_sale_warning") is True
            if is_sold and double_sale_warning:
                reconcile_code = "DOUBLE_SALE_WARNING"
                reconcile_label = str(
                    attributes.get("double_sale_warning_label") or "⚠️ 경고: 이중판매"
                )

            if sold_channel == "band":
                sales_platform_key = "band"
                sales_platform = "네이버밴드"
            elif sold_channel == "bunjang":
                sales_platform_key = "bunjang"
                sales_platform = "번개장터"
            elif sold_channel == "karrot":
                sales_platform_key = "karrot"
                sales_platform = "🥕 당근마켓"
            elif sold_channel == "direct_chat":
                sales_platform_key = "other"
                sales_platform = "직거래·기타"
            else:
                sales_platform_key = "other"
                sales_platform = "기타·미판매"

            result.append(
                {
                    "sku_id": sku_id,
                    "title": str(row["title"] or ""),
                    "brand": str(row["brand"] or ""),
                    "thumbnail_path": str(row["thumbnail_path"] or ""),
                    "state": state,
                    "is_sold": is_sold,
                    "sold_channel": sold_channel,
                    "sales_platform_key": sales_platform_key,
                    "sales_platform": sales_platform,
                    "final_sold_price": (
                        row["final_sold_price"]
                        if row["final_sold_price"] is not None
                        else (
                            band_sold_row["sold_price_krw"] or band_sold_row["list_price_krw"]
                            if band_sold_row is not None
                            else None
                        )
                    ),
                    "sold_at": str(
                        row["sold_at"]
                        or (band_sold_row["posted_at"] if band_sold_row is not None else "")
                        or ""
                    ),
                    "bunjang_pid": bunjang_pid,
                    "bunjang_status": listing_status,
                    "bunjang_listed_price_krw": listed_price,
                    "bunjang_hidden": bool(row["has_bunjang_hidden"]),
                    "double_sale_warning": double_sale_warning,
                    "reconcile_code": reconcile_code,
                    "reconcile_label": reconcile_label,
                }
            )
        seen_band_urls: set[str] = set()
        for row in band_only_rows:
            seen_band_urls.add(str(row["post_url"] or "").strip())
            body_text = str(row["body_text"] or "")
            title = next(
                (line.strip() for line in body_text.splitlines() if line.strip()),
                "",
            )
            result.append(
                {
                    "sku_id": "",
                    "title": title,
                    "brand": str(row["brand"] or ""),
                    "thumbnail_path": "",
                    "state": "SOLD",
                    "is_sold": True,
                    "sold_channel": "band",
                    "sales_platform_key": "band",
                    "sales_platform": "네이버밴드 (단독)",
                    "final_sold_price": row["sold_price_krw"]
                    if row["sold_price_krw"] is not None
                    else row["list_price_krw"],
                    "sold_at": str(row["posted_at"] or ""),
                    "bunjang_pid": "",
                    "bunjang_status": "미등록",
                    "bunjang_listed_price_krw": None,
                    "bunjang_hidden": False,
                    "reconcile_code": "OK_BAND_ONLY",
                    "reconcile_label": "정상 (밴드 단독)",
                    "post_url": str(row["post_url"] or ""),
                }
            )
        for brow in band_ledger_unlinked_sold:
            url = str(brow["post_url"] or "").strip()
            if url and url in seen_band_urls:
                continue
            if url:
                seen_band_urls.add(url)
            price = brow["sold_price_krw"] or brow["list_price_krw"]
            result.append(
                {
                    "sku_id": "",
                    "title": str(brow["title"] or ""),
                    "brand": str(brow["brand"] or ""),
                    "thumbnail_path": str(brow["thumbnail_path"] or ""),
                    "state": "SOLD",
                    "is_sold": True,
                    "sold_channel": "band",
                    "sales_platform_key": "band",
                    "sales_platform": "네이버밴드",
                    "final_sold_price": int(price) if price else None,
                    "sold_at": str(brow["posted_at"] or ""),
                    "bunjang_pid": "",
                    "bunjang_status": "미등록",
                    "bunjang_listed_price_krw": None,
                    "bunjang_hidden": False,
                    "double_sale_warning": False,
                    "reconcile_code": "OK_BAND_ONLY",
                    "reconcile_label": "정상 (밴드 단독 판매)",
                    "post_url": url,
                }
            )
        return result

    def load_sold_reconcile_rows(self) -> list[dict[str, Any]]:
        """Compatibility-named loader for the sold reconciliation projection."""
        return self.list_sold_reconcile_rows()

    def confirmed_band_sales_by_url(self) -> dict[str, dict[str, Any]]:
        """Load permanent BAND sold-URL-to-SKU mappings from the ledger."""
        confirmed: dict[str, dict[str, Any]] = {}
        try:
            with self._db.read_connection() as conn:
                sold_rows = conn.execute(
                    """
                    WITH ranked_media AS (
                        SELECT m.sku_id,
                               COALESCE(NULLIF(m.studio_path, ''), NULLIF(m.original_path, ''))
                                   AS thumbnail_path,
                               ROW_NUMBER() OVER (
                                   PARTITION BY m.sku_id
                                   ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id ASC
                               ) AS row_number
                        FROM sku_media AS m
                    )
                    SELECT s.sku_id, s.title, s.final_sold_price,
                           s.sold_reference_url, s.sold_at, media.thumbnail_path
                    FROM skus AS s
                    LEFT JOIN ranked_media AS media
                      ON media.sku_id = s.sku_id AND media.row_number = 1
                    WHERE s.state IN ('SOLD', 'LIQUIDATED')
                      AND LOWER(COALESCE(s.sold_channel, '')) = 'band'
                      AND COALESCE(s.sold_reference_url, '') != '';
                    """
                ).fetchall()
                listing_rows = conn.execute(
                    """
                    WITH ranked_media AS (
                        SELECT m.sku_id,
                               COALESCE(NULLIF(m.studio_path, ''), NULLIF(m.original_path, ''))
                                   AS thumbnail_path,
                               ROW_NUMBER() OVER (
                                   PARTITION BY m.sku_id
                                   ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id ASC
                               ) AS row_number
                        FROM sku_media AS m
                    )
                    SELECT s.sku_id, s.title, s.final_sold_price,
                           l.remote_url AS sold_reference_url, s.sold_at,
                           media.thumbnail_path
                    FROM channel_listings AS l
                    JOIN skus AS s ON s.sku_id = l.sku_id
                    LEFT JOIN ranked_media AS media
                      ON media.sku_id = s.sku_id AND media.row_number = 1
                    WHERE l.channel_code = 'band'
                      AND l.listing_status = 'SOLD_HERE'
                      AND COALESCE(l.remote_url, '') != '';
                    """
                ).fetchall()
        except Exception:
            return confirmed

        for row in sold_rows:
            url = band_post_url_key(row["sold_reference_url"])
            if url:
                confirmed[url] = {
                    "sku_id": str(row["sku_id"] or ""),
                    "title": str(row["title"] or ""),
                    "final_sold_price": row["final_sold_price"],
                    "sold_reference_url": str(row["sold_reference_url"] or ""),
                    "sold_at": str(row["sold_at"] or ""),
                    **(
                        {"thumbnail_path": str(row["thumbnail_path"])}
                        if row["thumbnail_path"]
                        else {}
                    ),
                }
        for row in listing_rows:
            url = band_post_url_key(row["sold_reference_url"])
            if url:
                confirmed.setdefault(
                    url,
                    {
                        "sku_id": str(row["sku_id"] or ""),
                        "title": str(row["title"] or ""),
                        "final_sold_price": row["final_sold_price"],
                        "sold_reference_url": str(row["sold_reference_url"] or ""),
                        "sold_at": str(row["sold_at"] or ""),
                        **(
                            {"thumbnail_path": str(row["thumbnail_path"])}
                            if row["thumbnail_path"]
                            else {}
                        ),
                    },
                )
        return confirmed

    def load_band_scan_rows(
        self,
        *,
        post_limit: int = 500,
        sku_limit: int = 3000,
    ) -> BandScanRows:
        """Return own BAND posts and open SKUs used by the sold-scan tab."""
        with self._db.read_connection() as conn:
            posts = conn.execute(
                """
                SELECT post_uid, post_url, account_id, body_text, brand, size,
                       list_price_krw, comment_count, comments_summary,
                       is_sold, sold_price_krw, unsold_reason, posted_at
                FROM band_market_posts
                WHERE is_own_post = 1
                ORDER BY posted_at DESC, post_uid ASC
                LIMIT ?;
                """,
                (int(post_limit),),
            ).fetchall()
            sku_rows = conn.execute(
                """
                WITH ranked_media AS (
                    SELECT m.sku_id,
                           COALESCE(NULLIF(m.studio_path, ''), NULLIF(m.original_path, ''))
                               AS thumbnail_path,
                           ROW_NUMBER() OVER (
                               PARTITION BY m.sku_id
                               ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id ASC
                           ) AS row_number
                    FROM sku_media AS m
                )
                SELECT s.sku_id, s.title, s.brand, s.size, media.thumbnail_path
                FROM skus AS s
                LEFT JOIN ranked_media AS media
                  ON media.sku_id = s.sku_id AND media.row_number = 1
                WHERE s.state NOT IN ('SOLD', 'LIQUIDATED')
                ORDER BY s.updated_at DESC
                LIMIT ?;
                """,
                (int(sku_limit),),
            ).fetchall()
        return BandScanRows(
            posts=tuple(_band_scan_post_from_row(row) for row in posts),
            skus=tuple(_band_scan_sku_from_row(row) for row in sku_rows),
        )

    def confirm_band_solo_sales(self, entries: Sequence[tuple[str, int]]) -> int:
        """Persist Band-only sale confirmations and return the number applied."""
        values = [
            (int(sold_price), str(post_url)) for post_url, sold_price in entries
        ]
        if not values:
            return 0
        with self._db.write_transaction() as conn:
            for sold_price, post_url in values:
                conn.execute(
                    """
                    UPDATE band_market_posts
                    SET is_sold = 1,
                        sold_price_krw = COALESCE(NULLIF(?, 0), list_price_krw),
                        unsold_reason = 'CONFIRMED_BAND_ONLY'
                    WHERE post_url = ? AND is_own_post = 1;
                    """,
                    (sold_price, post_url),
                )
        return len(values)


def _band_scan_post_from_row(row: Any) -> BandScanPost:
    return BandScanPost(
        post_uid=str(row["post_uid"] or ""),
        post_url=str(row["post_url"] or ""),
        account_id=str(row["account_id"] or ""),
        body_text=str(row["body_text"] or ""),
        brand=str(row["brand"] or ""),
        size=str(row["size"] or ""),
        list_price_krw=int(row["list_price_krw"] or 0),
        comment_count=int(row["comment_count"] or 0),
        comments_summary=str(row["comments_summary"] or ""),
        is_sold=int(row["is_sold"] or 0),
        sold_price_krw=(
            int(row["sold_price_krw"]) if row["sold_price_krw"] is not None else None
        ),
        unsold_reason=str(row["unsold_reason"] or ""),
        posted_at=str(row["posted_at"] or ""),
    )


def _band_scan_sku_from_row(row: Any) -> BandScanSku:
    return BandScanSku(
        sku_id=str(row["sku_id"] or ""),
        title=str(row["title"] or ""),
        brand=str(row["brand"] or ""),
        size=str(row["size"] or ""),
        thumbnail_path=str(row["thumbnail_path"] or ""),
    )


__all__ = [
    "PAGE_SIZE",
    "SortDirection",
    "BandScanPost",
    "BandScanRows",
    "BandScanSku",
    "InventoryMatrixFilters",
    "InventoryMatrixRepository",
    "InventoryMatrixRow",
    "band_post_url_key",
]

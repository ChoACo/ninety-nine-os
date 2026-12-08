"""Paginated read model for Bunjang inventory management."""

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

    @property
    def daily_views(self) -> float | None:
        if self.views is None or self.age_days is None:
            return None
        return self.views / max(1, self.age_days)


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
    """Fetch filtered matrix pages and total counts without per-SKU lookups."""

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
        clauses = [
            "l.channel_code = 'bunjang'",
            "(COALESCE(l.remote_listing_id, '') != '' "
            "OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE') "
            "OR (s.state = 'SOLD' AND l.listing_id IS NOT NULL))",
        ]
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

        if options.operating_status == "VISIBLE":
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
                   l.remote_listing_id, l.listed_price_krw, l.listing_status,
                   l.last_synced_at, l.error_detail, l.channel_payload_json, l.published_at,
                   m.thumbnail_path
            FROM skus AS s
             LEFT JOIN ranked_listing AS l ON l.sku_id = s.sku_id AND l.row_number = 1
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
                )
                SELECT COUNT(*) AS total
                FROM skus AS s
                JOIN ranked_listing AS l ON l.sku_id = s.sku_id AND l.row_number = 1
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
                )
            )
        return result, total


__all__ = [
    "PAGE_SIZE",
    "SortDirection",
    "InventoryMatrixFilters",
    "InventoryMatrixRepository",
    "InventoryMatrixRow",
]

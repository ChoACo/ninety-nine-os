"""Zero-Qt SQLite repository for bidirectional Main PC <-> Laptop Hub sync (PR-94)."""

from __future__ import annotations

import json
import logging
import sqlite3
from typing import Any

from nnos.domain.entities import kst_now

logger = logging.getLogger(__name__)

_SKU_COLUMNS = (
    "sku_id",
    "sku_code",
    "content_uid",
    "state",
    "title",
    "seo_title",
    "brand",
    "size",
    "category",
    "gender_target",
    "color",
    "material",
    "condition_grade",
    "condition_notes",
    "description",
    "measurements_json",
    "attributes_json",
    "sourcing_cost_krw",
    "base_list_price_krw",
    "band_list_price_krw",
    "final_sold_price",
    "sold_channel",
    "sold_account_id",
    "sold_reference_url",
    "sourced_at",
    "first_listed_at",
    "sold_at",
    "liquidated_at",
    "updated_at",
)


def _json_str(val: Any, default: str = "{}") -> str:
    if val is None:
        return default
    if isinstance(val, str):
        return val or default
    return json.dumps(val, ensure_ascii=False)


def upsert_sku_from_workstation(
    db: Any,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Upsert a SKU (and optional channel_listings) pushed from the Main PC workstation."""
    sku_id = str(payload.get("sku_id") or "").strip()
    sku_code = str(payload.get("sku_code") or "").strip()
    if not sku_id or not sku_code:
        raise ValueError("sku_id and sku_code are required")

    now_iso = kst_now().isoformat()
    content_uid = str(payload.get("content_uid") or f"uid:{sku_id}").strip()
    state = str(payload.get("state") or "SOURCED").strip().upper()
    updated_at = str(payload.get("updated_at") or now_iso).strip()
    sourced_at = str(payload.get("sourced_at") or now_iso).strip()

    final_sold_price = payload.get("final_sold_price")
    if final_sold_price is not None:
        final_sold_price = int(final_sold_price)
    sold_channel = payload.get("sold_channel")
    if sold_channel is not None:
        sold_channel = str(sold_channel).strip().lower() or None

    values = (
        sku_id,
        sku_code,
        content_uid,
        state,
        str(payload.get("title") or ""),
        str(payload.get("seo_title") or ""),
        str(payload.get("brand") or ""),
        str(payload.get("size") or "Free"),
        str(payload.get("category") or "기타"),
        str(payload.get("gender_target") or "MEN").upper(),
        str(payload.get("color") or ""),
        str(payload.get("material") or ""),
        str(payload.get("condition_grade") or "사용감 적음"),
        str(payload.get("condition_notes") or ""),
        str(payload.get("description") or ""),
        _json_str(payload.get("measurements_json"), "{}"),
        _json_str(payload.get("attributes_json"), "{}"),
        max(0, int(payload.get("sourcing_cost_krw") or 0)),
        max(0, int(payload.get("base_list_price_krw") or 0)),
        max(0, int(payload.get("band_list_price_krw") or 0)),
        final_sold_price,
        sold_channel,
        payload.get("sold_account_id"),
        payload.get("sold_reference_url"),
        sourced_at,
        payload.get("first_listed_at"),
        payload.get("sold_at"),
        payload.get("liquidated_at"),
        updated_at,
    )

    cols_sql = ", ".join(_SKU_COLUMNS)
    placeholders = ", ".join("?" for _ in _SKU_COLUMNS)
    update_clause = ", ".join(
        f"{col} = excluded.{col}" for col in _SKU_COLUMNS if col != "sku_id"
    )

    listings_upserted = 0
    raw_listings = payload.get("listings")
    listings = raw_listings if isinstance(raw_listings, list) else []

    with db.write_connection() as conn:
        conn.execute(
            f"""
            INSERT INTO skus ({cols_sql})
            VALUES ({placeholders})
            ON CONFLICT(sku_id) DO UPDATE SET
                {update_clause},
                lock_version = skus.lock_version + 1;
            """,
            values,
        )

        for lst in listings:
            if not isinstance(lst, dict):
                continue
            listing_id = str(lst.get("listing_id") or "").strip()
            channel_code = str(lst.get("channel_code") or "").strip().lower()
            if not listing_id or not channel_code:
                continue
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id,
                    remote_listing_id, remote_url, listed_price_krw,
                    listing_status, channel_payload_json, last_synced_at,
                    published_at, delisted_at, error_detail, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(listing_id) DO UPDATE SET
                    remote_listing_id = excluded.remote_listing_id,
                    remote_url = excluded.remote_url,
                    listed_price_krw = excluded.listed_price_krw,
                    listing_status = excluded.listing_status,
                    channel_payload_json = excluded.channel_payload_json,
                    last_synced_at = excluded.last_synced_at,
                    published_at = excluded.published_at,
                    delisted_at = excluded.delisted_at,
                    error_detail = excluded.error_detail,
                    updated_at = excluded.updated_at;
                """,
                (
                    listing_id,
                    sku_id,
                    channel_code,
                    str(lst.get("account_id") or "default"),
                    lst.get("remote_listing_id"),
                    lst.get("remote_url"),
                    max(0, int(lst.get("listed_price_krw") or 0)),
                    str(lst.get("listing_status") or "DRAFT").upper(),
                    _json_str(lst.get("channel_payload_json"), "{}"),
                    lst.get("last_synced_at"),
                    lst.get("published_at"),
                    lst.get("delisted_at"),
                    str(lst.get("error_detail") or ""),
                    str(lst.get("updated_at") or updated_at),
                ),
            )
            listings_upserted += 1

    return {
        "sku_id": sku_id,
        "sku_code": sku_code,
        "state": state,
        "updated_at": updated_at,
        "listings_upserted": listings_upserted,
    }


def register_synced_media(
    db: Any,
    *,
    sku_id: str,
    media_id: str,
    file_path: str,
    sha256_hex: str,
    sort_order: int = 0,
    shot_type: str = "FRONT",
    media_role: str = "STUDIO_SHADOW",
    is_primary: bool = True,
) -> dict[str, Any]:
    """Register an uploaded workstation photo in ``sku_media``."""
    now_iso = kst_now().isoformat()
    norm_role = str(media_role or "STUDIO_SHADOW").strip().upper()
    if norm_role not in {"ORIGINAL", "STUDIO_SHADOW", "STUDIO_VTON"}:
        norm_role = "STUDIO_SHADOW"
    norm_shot = str(shot_type or "FRONT").strip().upper()
    if norm_shot not in {
        "FRONT",
        "BACK",
        "UPPER",
        "DETAIL",
        "DEFECT",
        "TAG",
        "CARE_LABEL",
        "ETC",
        "UNKNOWN",
    }:
        norm_shot = "ETC"

    studio_path = file_path if norm_role != "ORIGINAL" else None
    studio_sha = sha256_hex if norm_role != "ORIGINAL" else None

    with db.write_connection() as conn:
        sku_exists = conn.execute(
            "SELECT 1 FROM skus WHERE sku_id = ? LIMIT 1;",
            (sku_id,),
        ).fetchone()
        if sku_exists is None:
            return {
                "sku_id": sku_id,
                "media_id": media_id,
                "file_path": file_path,
                "sha256_hex": sha256_hex,
                "deferred_fk": True,
            }
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, sort_order, shot_type, media_role,
                original_path, original_sha256, studio_path, studio_sha256,
                is_primary, storage_tier, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'HOT_SSD', ?)
            ON CONFLICT(sku_id, media_role, original_sha256) DO UPDATE SET
                sort_order = excluded.sort_order,
                shot_type = excluded.shot_type,
                original_path = excluded.original_path,
                studio_path = excluded.studio_path,
                studio_sha256 = excluded.studio_sha256,
                is_primary = excluded.is_primary;
            """,
            (
                media_id,
                sku_id,
                int(sort_order),
                norm_shot,
                norm_role,
                file_path,
                sha256_hex,
                studio_path,
                studio_sha,
                1 if is_primary else 0,
                now_iso,
            ),
        )
    return {
        "media_id": media_id,
        "sku_id": sku_id,
        "file_path": file_path,
        "sha256": sha256_hex,
        "sort_order": int(sort_order),
        "is_primary": bool(is_primary),
        "created_at": now_iso,
    }


def read_sync_delta(
    db: Any,
    *,
    since_iso: str = "",
    limit: int = 200,
) -> dict[str, Any]:
    """Read incremental ledger changes since ``since_iso`` for Main PC real-time sync."""
    since = str(since_iso or "").strip()
    cap = max(1, min(1000, int(limit)))
    server_time = kst_now().isoformat()

    with db.read_connection() as conn:
        sku_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM skus
                WHERE (? = '' OR updated_at >= ?)
                ORDER BY updated_at ASC
                LIMIT ?;
                """,
                (since, since, cap),
            ).fetchall()
        ]
        listing_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM channel_listings
                WHERE (? = '' OR updated_at >= ?)
                ORDER BY updated_at ASC
                LIMIT ?;
                """,
                (since, since, cap),
            ).fetchall()
        ]
        try:
            pickup_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT channel_code, item_key, picked_up, updated_at
                    FROM mobile_pickup_marks
                    WHERE (? = '' OR updated_at >= ?)
                    ORDER BY updated_at ASC
                    LIMIT ?;
                    """,
                    (since, since, cap),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            pickup_rows = []

        try:
            band_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT band_pid, post_uid, post_url, account_id, title, brand, size,
                           list_price_krw, sold_price_krw, post_status, comment_count,
                           buyer_name, winning_comment, comments_summary,
                           thumbnail_path, photo_urls_json,
                           posted_at, last_synced_at, updated_at
                    FROM band_ledger_posts
                    WHERE (? = '' OR updated_at >= ?)
                    ORDER BY updated_at ASC
                    LIMIT ?;
                    """,
                    (since, since, cap),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            band_rows = []

        try:
            outcome_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT outcome_id, sku_id, channel_code, brand, category, size,
                           gender_target, market_tier, visual_condition_grade,
                           garment_season, initial_list_price_krw, final_sold_price_krw,
                           days_to_sell, views_at_sale, likes_at_sale, sold_at, source, notes
                    FROM sale_outcomes
                    WHERE (? = '' OR sold_at >= ?)
                    ORDER BY sold_at ASC
                    LIMIT ?;
                    """,
                    (since, since, cap),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            outcome_rows = []

    has_more = any(
        len(rows) >= cap
        for rows in (sku_rows, listing_rows, pickup_rows, band_rows, outcome_rows)
    )
    all_ts = [
        str(r.get("updated_at") or r.get("sold_at") or "")
        for rows in (sku_rows, listing_rows, pickup_rows, band_rows, outcome_rows)
        for r in rows
        if r.get("updated_at") or r.get("sold_at")
    ]
    next_cursor = max(all_ts) if (has_more and all_ts) else server_time

    return {
        "since": since,
        "server_time": server_time,
        "next_cursor": next_cursor,
        "has_more": has_more,
        "skus": sku_rows,
        "listings": listing_rows,
        "pickup_marks": pickup_rows,
        "band_posts": band_rows,
        "sale_outcomes": outcome_rows,
        "counts": {
            "skus": len(sku_rows),
            "listings": len(listing_rows),
            "pickup_marks": len(pickup_rows),
            "band_posts": len(band_rows),
            "sale_outcomes": len(outcome_rows),
        },
    }


def apply_sync_delta(db: Any, delta: dict[str, Any]) -> dict[str, int]:
    """Merge a hub sync delta into a local workstation SQLite database (last-write-wins)."""
    applied = {
        "skus": 0,
        "listings": 0,
        "pickup_marks": 0,
        "band_posts": 0,
        "sale_outcomes": 0,
    }

    for sku in delta.get("skus") or ():
        if isinstance(sku, dict) and sku.get("sku_id") and sku.get("sku_code"):
            upsert_sku_from_workstation(db, sku)
            applied["skus"] += 1

    with db.write_connection() as conn:
        for lst in delta.get("listings") or ():
            if not isinstance(lst, dict) or not lst.get("listing_id") or not lst.get("sku_id"):
                continue
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id,
                    remote_listing_id, remote_url, listed_price_krw,
                    listing_status, channel_payload_json, last_synced_at,
                    published_at, delisted_at, error_detail, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(listing_id) DO UPDATE SET
                    remote_listing_id = excluded.remote_listing_id,
                    remote_url = excluded.remote_url,
                    listed_price_krw = excluded.listed_price_krw,
                    listing_status = excluded.listing_status,
                    channel_payload_json = excluded.channel_payload_json,
                    last_synced_at = excluded.last_synced_at,
                    published_at = excluded.published_at,
                    delisted_at = excluded.delisted_at,
                    error_detail = excluded.error_detail,
                    updated_at = excluded.updated_at
                WHERE excluded.updated_at >= channel_listings.updated_at;
                """,
                (
                    str(lst["listing_id"]),
                    str(lst["sku_id"]),
                    str(lst.get("channel_code") or "bunjang").lower(),
                    str(lst.get("account_id") or "default"),
                    lst.get("remote_listing_id"),
                    lst.get("remote_url"),
                    max(0, int(lst.get("listed_price_krw") or 0)),
                    str(lst.get("listing_status") or "DRAFT").upper(),
                    _json_str(lst.get("channel_payload_json"), "{}"),
                    lst.get("last_synced_at"),
                    lst.get("published_at"),
                    lst.get("delisted_at"),
                    str(lst.get("error_detail") or ""),
                    str(lst.get("updated_at") or kst_now().isoformat()),
                ),
            )
            applied["listings"] += 1

        for mark in delta.get("pickup_marks") or ():
            if not isinstance(mark, dict) or not mark.get("item_key"):
                continue
            try:
                conn.execute(
                    """
                    INSERT INTO mobile_pickup_marks (channel_code, item_key, picked_up, updated_at)
                    VALUES (?, ?, ?, ?)
                    ON CONFLICT(channel_code, item_key) DO UPDATE SET
                        picked_up = excluded.picked_up,
                        updated_at = excluded.updated_at
                    WHERE excluded.updated_at >= mobile_pickup_marks.updated_at;
                    """,
                    (
                        str(mark.get("channel_code") or "band").lower(),
                        str(mark["item_key"]),
                        1 if mark.get("picked_up") else 0,
                        str(mark.get("updated_at") or kst_now().isoformat()),
                    ),
                )
                applied["pickup_marks"] += 1
            except sqlite3.OperationalError as exc:
                logger.debug("Ignored %s in apply_sync_delta: %s", type(exc).__name__, exc)

        for bp in delta.get("band_posts") or ():
            if not isinstance(bp, dict) or not bp.get("band_pid") or not bp.get("post_url"):
                continue
            try:
                conn.execute(
                    """
                    INSERT INTO band_ledger_posts (
                        band_pid, post_uid, post_url, account_id, title, brand, size,
                        list_price_krw, sold_price_krw, post_status, comment_count,
                        buyer_name, winning_comment, comments_summary,
                        thumbnail_path, photo_urls_json,
                        posted_at, last_synced_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(band_pid) DO UPDATE SET
                        title = excluded.title,
                        brand = excluded.brand,
                        size = excluded.size,
                        list_price_krw = excluded.list_price_krw,
                        sold_price_krw = excluded.sold_price_krw,
                        post_status = excluded.post_status,
                        comment_count = excluded.comment_count,
                        buyer_name = excluded.buyer_name,
                        winning_comment = excluded.winning_comment,
                        comments_summary = excluded.comments_summary,
                        thumbnail_path = CASE
                            WHEN excluded.thumbnail_path != '' THEN excluded.thumbnail_path
                            ELSE band_ledger_posts.thumbnail_path
                        END,
                        photo_urls_json = CASE
                            WHEN excluded.photo_urls_json NOT IN ('', '[]')
                            THEN excluded.photo_urls_json
                            ELSE band_ledger_posts.photo_urls_json
                        END,
                        posted_at = CASE
                            WHEN excluded.posted_at != '' THEN excluded.posted_at
                            ELSE band_ledger_posts.posted_at
                        END,
                        last_synced_at = excluded.last_synced_at,
                        updated_at = excluded.updated_at
                    WHERE excluded.updated_at >= band_ledger_posts.updated_at;
                    """,
                    (
                        str(bp["band_pid"]),
                        str(bp.get("post_uid") or ""),
                        str(bp["post_url"]),
                        str(bp.get("account_id") or "default"),
                        str(bp.get("title") or ""),
                        str(bp.get("brand") or ""),
                        str(bp.get("size") or "Free"),
                        max(0, int(bp.get("list_price_krw") or 0)),
                        bp.get("sold_price_krw"),
                        str(bp.get("post_status") or "ACTIVE").upper(),
                        max(0, int(bp.get("comment_count") or 0)),
                        str(bp.get("buyer_name") or ""),
                        str(bp.get("winning_comment") or ""),
                        str(bp.get("comments_summary") or ""),
                        str(bp.get("thumbnail_path") or ""),
                        str(bp.get("photo_urls_json") or "[]"),
                        str(bp.get("posted_at") or ""),
                        str(bp.get("last_synced_at") or ""),
                        str(bp.get("updated_at") or kst_now().isoformat()),
                    ),
                )
                applied["band_posts"] += 1
            except sqlite3.OperationalError as exc:
                logger.debug("Ignored %s in apply_sync_delta: %s", type(exc).__name__, exc)

        for so in delta.get("sale_outcomes") or ():
            if not isinstance(so, dict) or not so.get("sku_id") or not so.get("outcome_id"):
                continue
            try:
                conn.execute(
                    """
                    INSERT INTO sale_outcomes (
                        outcome_id, sku_id, channel_code, brand, category, size,
                        gender_target, market_tier, visual_condition_grade,
                        garment_season, initial_list_price_krw, final_sold_price_krw,
                        days_to_sell, views_at_sale, likes_at_sale, sold_at, source, notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(sku_id) DO UPDATE SET
                        channel_code = excluded.channel_code,
                        final_sold_price_krw = excluded.final_sold_price_krw,
                        sold_at = excluded.sold_at,
                        source = excluded.source,
                        notes = excluded.notes;
                    """,
                    (
                        str(so["outcome_id"]),
                        str(so["sku_id"]),
                        str(so.get("channel_code") or "OTHER").upper(),
                        str(so.get("brand") or ""),
                        str(so.get("category") or ""),
                        str(so.get("size") or ""),
                        str(so.get("gender_target") or ""),
                        str(so.get("market_tier") or "MAINSTREAM"),
                        str(so.get("visual_condition_grade") or "A"),
                        str(so.get("garment_season") or "ALL_SEASON"),
                        int(so.get("initial_list_price_krw") or 0),
                        int(so.get("final_sold_price_krw") or 0),
                        so.get("days_to_sell"),
                        so.get("views_at_sale"),
                        so.get("likes_at_sale"),
                        str(so.get("sold_at") or kst_now().isoformat()),
                        str(so.get("source") or "MANUAL_CONFIRM"),
                        str(so.get("notes") or ""),
                    ),
                )
                applied["sale_outcomes"] += 1
            except sqlite3.Error as exc:
                logger.debug(
                    "Ignored %s in apply_sync_delta(sale_outcomes): %s",
                    type(exc).__name__,
                    exc,
                )

    return applied




def read_local_outbound_changes(
    db: Any,
    *,
    since_iso: str = "",
    limit: int = 100,
) -> dict[str, Any]:
    """Read locally modified SKUs (with listings) and media strictly newer than ``since_iso``."""
    since = str(since_iso or "").strip()
    cap = max(1, min(500, int(limit)))
    server_time = kst_now().isoformat()

    with db.read_connection() as conn:
        sku_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM skus
                WHERE (? = '' OR updated_at > ?)
                ORDER BY updated_at ASC
                LIMIT ?;
                """,
                (since, since, cap),
            ).fetchall()
        ]
        for sku in sku_rows:
            sid = str(sku.get("sku_id") or "")
            if not sid:
                sku["listings"] = []
                continue
            sku["listings"] = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT * FROM channel_listings
                    WHERE sku_id = ?
                    ORDER BY updated_at ASC;
                    """,
                    (sid,),
                ).fetchall()
            ]

        try:
            media_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT media_id, sku_id, sort_order, shot_type, media_role,
                           original_path, studio_path, is_primary, created_at
                    FROM sku_media
                    WHERE (? = '' OR created_at > ?)
                    ORDER BY created_at ASC
                    LIMIT ?;
                    """,
                    (since, since, cap),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            media_rows = []

        try:
            band_rows = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT band_pid, post_uid, post_url, account_id, title, brand, size,
                           list_price_krw, sold_price_krw, post_status, comment_count,
                           buyer_name, winning_comment, comments_summary,
                           thumbnail_path, photo_urls_json,
                           posted_at, last_synced_at, updated_at
                    FROM band_ledger_posts
                    WHERE (? = '' OR updated_at > ?)
                    ORDER BY updated_at ASC
                    LIMIT ?;
                    """,
                    (since, since, cap),
                ).fetchall()
            ]
        except sqlite3.OperationalError:
            band_rows = []

    return {
        "since": since,
        "server_time": server_time,
        "skus": sku_rows,
        "media": media_rows,
        "band_posts": band_rows,
    }


def upsert_band_posts_from_workstation(
    db: Any,
    band_posts: list[dict[str, Any]],
) -> dict[str, int]:
    """Merge band_ledger_posts pushed from the Main PC into the Hub DB (last-write-wins)."""
    applied = 0
    if not band_posts:
        return {"applied": 0}
    with db.write_connection() as conn:
        for bp in band_posts:
            if not isinstance(bp, dict) or not bp.get("band_pid"):
                continue
            try:
                conn.execute(
                    """
                    INSERT INTO band_ledger_posts (
                        band_pid, post_uid, post_url, account_id, title, brand, size,
                        list_price_krw, sold_price_krw, post_status, comment_count,
                        buyer_name, winning_comment, comments_summary,
                        thumbnail_path, photo_urls_json,
                        posted_at, last_synced_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(band_pid) DO UPDATE SET
                        post_uid = CASE
                            WHEN excluded.post_uid <> '' THEN excluded.post_uid
                            ELSE band_ledger_posts.post_uid END,
                        post_url = CASE
                            WHEN excluded.post_url <> '' THEN excluded.post_url
                            ELSE band_ledger_posts.post_url END,
                        account_id = CASE
                            WHEN excluded.account_id <> '' THEN excluded.account_id
                            ELSE band_ledger_posts.account_id END,
                        title = CASE
                            WHEN excluded.title <> '' THEN excluded.title
                            ELSE band_ledger_posts.title END,
                        brand = CASE
                            WHEN excluded.brand <> '' THEN excluded.brand
                            ELSE band_ledger_posts.brand END,
                        size = CASE
                            WHEN excluded.size <> '' THEN excluded.size
                            ELSE band_ledger_posts.size END,
                        list_price_krw = CASE
                            WHEN excluded.list_price_krw > 0 THEN excluded.list_price_krw
                            ELSE band_ledger_posts.list_price_krw END,
                        sold_price_krw = CASE
                            WHEN excluded.sold_price_krw > 0 THEN excluded.sold_price_krw
                            ELSE band_ledger_posts.sold_price_krw END,
                        post_status = excluded.post_status,
                        comment_count = excluded.comment_count,
                        buyer_name = CASE
                            WHEN excluded.buyer_name <> '' THEN excluded.buyer_name
                            ELSE band_ledger_posts.buyer_name END,
                        winning_comment = CASE
                            WHEN excluded.winning_comment <> '' THEN excluded.winning_comment
                            ELSE band_ledger_posts.winning_comment END,
                        comments_summary = CASE
                            WHEN excluded.comments_summary <> '' THEN excluded.comments_summary
                            ELSE band_ledger_posts.comments_summary END,
                        thumbnail_path = CASE
                            WHEN excluded.thumbnail_path <> '' THEN excluded.thumbnail_path
                            ELSE band_ledger_posts.thumbnail_path END,
                        photo_urls_json = CASE
                            WHEN excluded.photo_urls_json NOT IN ('', '[]')
                            THEN excluded.photo_urls_json
                            ELSE band_ledger_posts.photo_urls_json END,
                        posted_at = CASE
                            WHEN excluded.posted_at <> '' THEN excluded.posted_at
                            ELSE band_ledger_posts.posted_at END,
                        last_synced_at = excluded.last_synced_at,
                        updated_at = excluded.updated_at
                    WHERE excluded.updated_at >= band_ledger_posts.updated_at;
                    """,
                    (
                        str(bp.get("band_pid") or ""),
                        str(bp.get("post_uid") or ""),
                        str(bp.get("post_url") or ""),
                        str(bp.get("account_id") or "default"),
                        str(bp.get("title") or ""),
                        str(bp.get("brand") or ""),
                        str(bp.get("size") or ""),
                        int(bp.get("list_price_krw") or 0),
                        (
                            int(bp["sold_price_krw"])
                            if bp.get("sold_price_krw") is not None
                            else None
                        ),
                        str(bp.get("post_status") or "ACTIVE").upper(),
                        int(bp.get("comment_count") or 0),
                        str(bp.get("buyer_name") or ""),
                        str(bp.get("winning_comment") or ""),
                        str(bp.get("comments_summary") or ""),
                        str(bp.get("thumbnail_path") or ""),
                        str(bp.get("photo_urls_json") or "[]"),
                        str(bp.get("posted_at") or ""),
                        str(bp.get("last_synced_at") or ""),
                        str(bp.get("updated_at") or kst_now().isoformat()),
                    ),
                )
                applied += 1
            except sqlite3.OperationalError as exc:
                logger.debug(
                    "Ignored %s in upsert_band_posts_from_workstation: %s",
                    type(exc).__name__,
                    exc,
                )
    return {"applied": applied}




def cleanup_ghost_bunjang_sold_skus(db: Any) -> int:
    """Migrate photo-less unregistered BUNJANG_SYNC ghost SKUs to historical_sale_records."""
    cleaned = 0
    try:
        with db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id, s.title, s.brand, s.category, s.size,
                       s.final_sold_price, s.base_list_price_krw, s.sold_at,
                       s.attributes_json,
                       l.listing_id, l.remote_listing_id, l.channel_payload_json,
                       so.final_sold_price_krw AS so_price, so.sold_at AS so_sold_at
                FROM skus AS s
                JOIN channel_listings AS l
                  ON l.sku_id = s.sku_id AND LOWER(l.channel_code) = 'bunjang'
                JOIN sale_outcomes AS so
                  ON so.sku_id = s.sku_id AND UPPER(so.channel_code) = 'BUNJANG'
                WHERE s.state = 'SOLD'
                  AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'
                  AND UPPER(COALESCE(so.source, '')) = 'BUNJANG_SYNC'
                  AND COALESCE(json_extract(s.attributes_json, '$.bunjang_registered_at'), '') = ''
                  AND COALESCE(
                      json_extract(l.channel_payload_json, '$.bunjang_registered_at'), ''
                  ) = ''
                  AND NOT EXISTS (
                      SELECT 1 FROM sku_media AS m WHERE m.sku_id = s.sku_id
                  );
                """
            ).fetchall()
            if not rows:
                return 0
            now_iso = kst_now().isoformat(timespec="seconds")
            for row in rows:
                sku_id = str(row["sku_id"] or "")
                pid = str(row["remote_listing_id"] or "").strip()
                title = str(row["title"] or "").strip() or f"번개 판매상품 {pid}"
                price_krw = int(
                    row["so_price"] or row["final_sold_price"] or row["base_list_price_krw"] or 0
                )
                sold_at = str(row["so_sold_at"] or row["sold_at"] or now_iso)
                sold_month = (
                    int(sold_at[5:7]) if len(sold_at) >= 7 and sold_at[5:7].isdigit() else 1
                )
                ext_id = f"ghost-pid-{pid or sku_id}"
                rec_id = f"bj-hist-{pid or sku_id}"[:64]
                already_in_hist = (
                    bool(pid)
                    and conn.execute(
                        "SELECT 1 FROM historical_sale_records "
                        "WHERE UPPER(channel_code) = 'BUNJANG' AND remote_listing_id = ? LIMIT 1;",
                        (pid,),
                    ).fetchone()
                    is not None
                )
                if price_krw > 0 and not already_in_hist:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO historical_sale_records (
                            record_id, external_order_id, remote_listing_id,
                            channel_code, raw_title, brand, category, size,
                            market_tier, garment_season, sold_price_krw,
                            sold_at, sold_month, source, imported_at
                        ) VALUES (
                            ?, ?, ?, 'BUNJANG', ?, ?, ?, ?,
                            'MAINSTREAM', 'ALL_SEASON', ?, ?, ?, 'BUNJANG_SYNC_MIGRATED', ?
                        );
                        """,
                        (
                            rec_id,
                            ext_id,
                            pid,
                            title,
                            str(row["brand"] or ""),
                            str(row["category"] or ""),
                            str(row["size"] or ""),
                            price_krw,
                            sold_at,
                            sold_month,
                            now_iso,
                        ),
                    )
                conn.execute(
                    "UPDATE band_market_posts SET sku_id = NULL WHERE sku_id = ?;",
                    (sku_id,),
                )
                conn.execute("DELETE FROM outbox_jobs WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM band_rotation_state WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM sku_embeddings WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM sale_outcomes WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM channel_listings WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM cross_channel_links WHERE sku_id = ?;", (sku_id,))
                conn.execute("UPDATE skus SET state = 'LIQUIDATED' WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM sku_events WHERE sku_id = ?;", (sku_id,))
                conn.execute("DELETE FROM skus WHERE sku_id = ?;", (sku_id,))
                cleaned += 1
    except Exception:
        logger.warning("cleanup_ghost_bunjang_sold_skus failed", exc_info=True)
        return cleaned
    return cleaned




def backfill_band_ledger_photos_from_market_posts(db: Any) -> int:
    """Restore missing Band photo fields in band_ledger_posts from band_market_posts."""
    updated = 0
    try:
        with db.write_transaction() as conn:
            missing = conn.execute(
                """
                SELECT band_pid, post_url, thumbnail_path, photo_urls_json
                FROM band_ledger_posts
                WHERE COALESCE(thumbnail_path, '') = ''
                  AND (COALESCE(photo_urls_json, '') = '' OR photo_urls_json = '[]');
                """
            ).fetchall()
            if not missing:
                return 0
            market_rows = conn.execute(
                """
                SELECT post_uid, post_url, thumbnail_path, photo_urls_json
                FROM band_market_posts
                WHERE COALESCE(thumbnail_path, '') != ''
                   OR (COALESCE(photo_urls_json, '') != '' AND photo_urls_json != '[]');
                """
            ).fetchall()
            by_url: dict[str, tuple[str, str]] = {}
            by_pid: dict[str, tuple[str, str]] = {}
            for mr in market_rows:
                tp = str(mr["thumbnail_path"] or "").strip()
                pu = str(mr["photo_urls_json"] or "[]").strip() or "[]"
                url = str(mr["post_url"] or "").strip().rstrip("/")
                if url:
                    by_url[url] = (tp, pu)
                    tail = url.rsplit("/", 1)[-1]
                    if tail:
                        by_pid[tail] = (tp, pu)
                uid = str(mr["post_uid"] or "").strip()
                if uid:
                    by_pid[uid] = (tp, pu)
            for row in missing:
                bpid = str(row["band_pid"] or "").strip()
                url = str(row["post_url"] or "").strip().rstrip("/")
                hit = by_url.get(url) or by_pid.get(bpid)
                if hit is None and url:
                    hit = by_pid.get(url.rsplit("/", 1)[-1])
                if hit is None:
                    continue
                tp, pu = hit
                if not tp and (not pu or pu == "[]"):
                    continue
                conn.execute(
                    """
                    UPDATE band_ledger_posts
                    SET thumbnail_path = CASE WHEN COALESCE(thumbnail_path, '') = ''
                                              THEN ? ELSE thumbnail_path END,
                        photo_urls_json = CASE WHEN COALESCE(photo_urls_json, '') IN ('', '[]')
                                               THEN ? ELSE photo_urls_json END
                    WHERE band_pid = ?;
                    """,
                    (tp, pu, bpid),
                )
                updated += 1
    except Exception:
        return updated
    return updated




def deduplicate_historical_sale_records(db: Any) -> int:
    """Remove duplicate historical_sale_records sharing (channel_code, remote_listing_id)."""
    removed = 0
    try:
        with db.write_transaction() as conn:
            dup_groups = conn.execute(
                """
                SELECT UPPER(channel_code) AS ch, remote_listing_id
                FROM historical_sale_records
                WHERE COALESCE(remote_listing_id, '') != ''
                GROUP BY UPPER(channel_code), remote_listing_id
                HAVING COUNT(*) > 1;
                """
            ).fetchall()
            for grp in dup_groups:
                ch = str(grp["ch"])
                pid = str(grp["remote_listing_id"])
                rows = conn.execute(
                    """
                    SELECT record_id, source
                    FROM historical_sale_records
                    WHERE UPPER(channel_code) = ? AND remote_listing_id = ?
                    ORDER BY CASE WHEN UPPER(COALESCE(source, '')) = 'BUNJANG_SYNC_MIGRATED'
                                  THEN 1 ELSE 0 END ASC,
                             rowid ASC;
                    """,
                    (ch, pid),
                ).fetchall()
                for extra in rows[1:]:
                    conn.execute(
                        "DELETE FROM historical_sale_records WHERE record_id = ?;",
                        (str(extra["record_id"]),),
                    )
                    removed += 1
    except Exception:
        return removed
    return removed


__all__ = [
    "apply_sync_delta",
    "read_local_outbound_changes",
    "read_sync_delta",
    "register_synced_media",
    "backfill_band_ledger_photos_from_market_posts",
    "cleanup_ghost_bunjang_sold_skus",
    "deduplicate_historical_sale_records",
    "upsert_sku_from_workstation",
]

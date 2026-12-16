"""Zero-Qt SQLite repository for Mobile Web Band Status Monitor (PR-91)."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, time, timedelta
from typing import Any

from nnos.domain.entities import kst_now
from nnos.ledger.mobile_pickup_repo import (
    _build_band_photo_entries,
    _build_sku_photo_entries,
    _load_sku_media_map,
    _load_title_to_sku_id_map,
    _resolve_title_fallback_sku_id,
    _split_band_paths,
    is_non_product_band_notice,
)
from nnos.services.band_settlement_service import extract_winner_nickname

_DAMINE_LOCKOUT_WINDOWS: tuple[tuple[time, time], ...] = (
    (time(20, 57, 30), time(21, 1, 30)),
    (time(21, 27, 30), time(21, 31, 30)),
)


def is_damine_lockout_now(store_id: str, now: datetime | None = None) -> bool:
    """Return True when Damine's 21:00/21:30 Band permission window is active."""
    if str(store_id or "").strip().lower() != "damine":
        return False
    current = now or kst_now()
    now_t = current.time().replace(tzinfo=None)
    return any(start <= now_t <= end for start, end in _DAMINE_LOCKOUT_WINDOWS)


def _safe_json_dict(raw: Any) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _extract_scheduled_at(payload: dict[str, Any], fallback_a: str, fallback_b: str) -> str:
    for key in (
        "scheduled_at",
        "scheduled_kst",
        "publish_at",
        "reserve_at",
        "slot_time",
        "planned_at",
    ):
        val = str(payload.get(key) or "").strip()
        if val:
            return val
    return str(fallback_a or fallback_b or "")


def _read_damine_closing_status(
    conn: sqlite3.Connection,
    store_id: str,
    now: datetime,
) -> dict[str, Any]:
    is_damine = str(store_id or "").strip().lower() == "damine"
    lockout_active = is_damine_lockout_now(store_id, now)
    now_t = now.time().replace(tzinfo=None)

    if not is_damine:
        window_label = "상시 운영 (나인티나인)"
    elif lockout_active:
        if now_t < time(21, 15):
            window_label = "21:00 마감 락아웃 보호 중"
        else:
            window_label = "21:30 재개·정산 락아웃 보호 중"
    elif now_t < time(20, 57, 30):
        window_label = "21:00 마감 대기 중"
    elif now_t < time(21, 27, 30):
        window_label = "21:00 마감 완료 · 21:30 정산 대기"
    else:
        window_label = "오늘 마감·정산 완료 구간"

    checkpoints: list[dict[str, Any]] = []
    try:
        rows = conn.execute(
            """
            SELECT task_key, last_planned_for_date, last_started_at,
                   last_succeeded_at, status, detail_json, updated_at
            FROM scheduler_checkpoints
            WHERE LOWER(task_key) LIKE '%band%'
               OR LOWER(task_key) LIKE '%damine%'
               OR LOWER(task_key) LIKE '%closing%'
            ORDER BY updated_at DESC
            LIMIT 8;
            """
        ).fetchall()
        for row in rows:
            checkpoints.append(
                {
                    "task_key": str(row["task_key"] or ""),
                    "planned_date": str(row["last_planned_for_date"] or ""),
                    "status": str(row["status"] or "IDLE"),
                    "last_started_at": str(row["last_started_at"] or ""),
                    "last_succeeded_at": str(row["last_succeeded_at"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                    "detail": _safe_json_dict(row["detail_json"]),
                }
            )
    except sqlite3.OperationalError:
        checkpoints = []

    latest = checkpoints[0] if checkpoints else {}
    return {
        "is_damine": is_damine,
        "lockout_active": lockout_active,
        "window_label": window_label,
        "last_task_key": str(latest.get("task_key") or ""),
        "last_status": str(latest.get("status") or "IDLE"),
        "last_planned_date": str(latest.get("planned_date") or ""),
        "last_succeeded_at": str(latest.get("last_succeeded_at") or ""),
        "checkpoints": checkpoints,
    }


def read_band_monitor_snapshot(
    db: Any,
    *,
    store_id: str,
    captured_at: datetime | None = None,
    limit_per_bucket: int = 40,
) -> dict[str, Any]:
    """Return active Band posts, reserved queue, recent confirmed sales, and Damine 9pm status."""
    now = captured_at or kst_now()
    limit = max(1, min(120, int(limit_per_bucket)))
    sold_start = (now.date() - timedelta(days=13)).isoformat()

    with db.read_connection() as conn:
        active_rows: list[sqlite3.Row] = []
        sold_rows: list[sqlite3.Row] = []
        reserved_rows: list[sqlite3.Row] = []

        try:
            active_rows = list(
                conn.execute(
                    """
                    SELECT bp.band_pid,
                           bp.post_url,
                           bp.account_id,
                           bp.title,
                           bp.brand,
                           bp.size,
                           bp.list_price_krw,
                           bp.sold_price_krw,
                           bp.post_status,
                           bp.comment_count,
                           bp.comments_summary,
                           bp.thumbnail_path,
                           bp.photo_urls_json,
                           COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at) AS posted_at,
                           ccl.sku_id AS linked_sku_id,
                           COALESCE(s.sku_code, '') AS sku_code,
                           COALESCE(s.title, '') AS sku_title,
                           COALESCE(s.brand, '') AS sku_brand,
                           COALESCE(s.size, '') AS sku_size
                    FROM band_ledger_posts AS bp
                    LEFT JOIN cross_channel_links AS ccl
                      ON ccl.remote_pid = bp.band_pid
                     AND UPPER(ccl.channel_code) = 'BAND'
                    LEFT JOIN skus AS s
                      ON s.sku_id = ccl.sku_id
                    WHERE UPPER(bp.post_status) IN ('ACTIVE', 'BIDDING', 'BID_CANDIDATE')
                    ORDER BY CASE WHEN UPPER(bp.post_status) IN ('BIDDING', 'BID_CANDIDATE')
                                  THEN 0 ELSE 1 END,
                             posted_at DESC;
                    """
                ).fetchall()
            )
            active_rows = [
                r
                for r in active_rows
                if not is_non_product_band_notice(
                    str(r["title"] or ""),
                    list_price_krw=int(r["list_price_krw"] or 0),
                    sold_price_krw=int(r["sold_price_krw"] or 0),
                    linked_sku_id=str(r["linked_sku_id"] or ""),
                )
            ]
            total_active_count = len(active_rows)
            active_rows = active_rows[:limit]

            sold_rows = list(
                conn.execute(
                    """
                    SELECT bp.band_pid,
                           bp.post_url,
                           bp.account_id,
                           bp.title,
                           bp.brand,
                           bp.size,
                           bp.list_price_krw,
                           bp.sold_price_krw,
                           bp.buyer_name,
                           bp.winning_comment,
                           bp.comments_summary,
                           bp.thumbnail_path,
                           bp.photo_urls_json,
                           CASE
                               WHEN NULLIF(bp.updated_at, '') IS NOT NULL
                                AND bp.updated_at > COALESCE(bp.posted_at, '')
                               THEN bp.updated_at
                               ELSE COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at)
                           END AS sold_at,
                           ccl.sku_id AS linked_sku_id,
                           COALESCE(s.sku_code, '') AS sku_code,
                           COALESCE(s.title, '') AS sku_title,
                           COALESCE(s.brand, '') AS sku_brand,
                           COALESCE(s.size, '') AS sku_size
                    FROM band_ledger_posts AS bp
                    LEFT JOIN cross_channel_links AS ccl
                      ON ccl.remote_pid = bp.band_pid
                     AND UPPER(ccl.channel_code) = 'BAND'
                    LEFT JOIN skus AS s
                      ON s.sku_id = ccl.sku_id
                    WHERE UPPER(bp.post_status) = 'SOLD'
                      AND (
                          date(substr(COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at), 1, 10))
                              >= date(?)
                          OR date(substr(COALESCE(NULLIF(bp.updated_at, ''), bp.posted_at), 1, 10))
                              >= date(?)
                      )
                      AND NOT EXISTS (
                          SELECT 1 FROM cross_channel_links AS c2
                          JOIN skus AS s2 ON s2.sku_id = c2.sku_id
                          WHERE c2.remote_pid = bp.band_pid
                            AND UPPER(c2.channel_code) = 'BAND'
                            AND LOWER(COALESCE(s2.sold_channel, '')) = 'bunjang'
                      )
                    ORDER BY sold_at DESC;
                    """,
                    (sold_start, sold_start),
                ).fetchall()
            )
            sold_rows = [
                r
                for r in sold_rows
                if not is_non_product_band_notice(
                    str(r["title"] or ""),
                    list_price_krw=int(r["list_price_krw"] or 0),
                    sold_price_krw=int(r["sold_price_krw"] or 0),
                    linked_sku_id=str(r["linked_sku_id"] or ""),
                )
            ]
            total_sold_14d_count = len(sold_rows)
            sold_rows = sold_rows[:limit]
        except sqlite3.OperationalError:
            active_rows = []
            sold_rows = []
            total_active_count = 0
            total_sold_14d_count = 0

        try:
            reserved_rows = list(
                conn.execute(
                    """
                    SELECT cl.listing_id,
                           cl.sku_id,
                           cl.account_id,
                           cl.listed_price_krw,
                           cl.remote_url,
                           cl.channel_payload_json,
                           cl.published_at,
                           cl.updated_at,
                           COALESCE(s.sku_code, '') AS sku_code,
                           COALESCE(s.title, '') AS title,
                           COALESCE(s.brand, '') AS brand,
                           COALESCE(s.size, 'Free') AS size,
                           COALESCE(brs.rotation_status, '') AS rotation_status
                    FROM channel_listings AS cl
                    JOIN skus AS s ON s.sku_id = cl.sku_id
                    LEFT JOIN band_rotation_state AS brs ON brs.sku_id = cl.sku_id
                    WHERE LOWER(cl.channel_code) = 'band'
                      AND cl.listing_status = 'RESERVED'
                    ORDER BY cl.updated_at DESC
                    LIMIT ?;
                    """,
                    (limit,),
                ).fetchall()
            )
            total_scheduled_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) AS cnt
                    FROM channel_listings
                    WHERE LOWER(channel_code) = 'band'
                      AND listing_status = 'RESERVED';
                    """
                ).fetchone()["cnt"]
            )
        except sqlite3.OperationalError:
            reserved_rows = []
            total_scheduled_count = 0

        sku_ids: list[str] = []
        for r in active_rows:
            if r["linked_sku_id"]:
                sku_ids.append(str(r["linked_sku_id"]))
        for r in sold_rows:
            if r["linked_sku_id"]:
                sku_ids.append(str(r["linked_sku_id"]))
        for r in reserved_rows:
            if r["sku_id"]:
                sku_ids.append(str(r["sku_id"]))
        unlinked_titles = [
            str(r["title"] or "")
            for r in (*active_rows, *sold_rows)
            if not str(r["linked_sku_id"] or "").strip()
        ]
        title_to_sku_id = _load_title_to_sku_id_map(conn, unlinked_titles)
        for sid_m in title_to_sku_id.values():
            sku_ids.append(sid_m)
        sku_media_map = _load_sku_media_map(conn, list(dict.fromkeys(sku_ids)))

        damine_closing = _read_damine_closing_status(conn, store_id, now)

    active_items: list[dict[str, Any]] = []
    bidding_count = 0
    for row in active_rows:
        band_pid = str(row["band_pid"])
        sku_id = str(row["linked_sku_id"] or "").strip() or _resolve_title_fallback_sku_id(
            str(row["title"] or ""), title_to_sku_id
        )
        status = str(row["post_status"] or "ACTIVE").upper()
        if status in {"BIDDING", "BID_CANDIDATE"}:
            bidding_count += 1
        sku_photos = sku_media_map.get(sku_id, []) if sku_id else []
        if sku_photos:
            photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        else:
            local_p, remote_u = _split_band_paths(
                str(row["thumbnail_path"] or ""),
                row["photo_urls_json"],
            )
            photos = _build_band_photo_entries(store_id, band_pid, local_p, remote_u)
        active_items.append(
            {
                "band_pid": band_pid,
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "account_id": str(row["account_id"] or "default"),
                "title": str(row["title"] or row["sku_title"] or "상품명 미상"),
                "brand": str(row["brand"] or row["sku_brand"] or ""),
                "size": str(row["size"] or row["sku_size"] or "Free"),
                "list_price_krw": int(row["list_price_krw"] or 0),
                "post_status": status,
                "comment_count": int(row["comment_count"] or 0),
                "posted_at": str(row["posted_at"] or ""),
                "post_url": str(row["post_url"] or ""),
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    scheduled_items: list[dict[str, Any]] = []
    for row in reserved_rows:
        sku_id = str(row["sku_id"] or "")
        payload = _safe_json_dict(row["channel_payload_json"])
        sku_photos = sku_media_map.get(sku_id, [])
        photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        scheduled_items.append(
            {
                "listing_id": str(row["listing_id"] or ""),
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "account_id": str(row["account_id"] or "default"),
                "title": str(row["title"] or "상품명 미상"),
                "brand": str(row["brand"] or ""),
                "size": str(row["size"] or "Free"),
                "listed_price_krw": int(row["listed_price_krw"] or 0),
                "scheduled_at": _extract_scheduled_at(
                    payload,
                    str(row["published_at"] or ""),
                    str(row["updated_at"] or ""),
                ),
                "rotation_status": str(row["rotation_status"] or "SCHEDULED"),
                "post_url": str(row["remote_url"] or ""),
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    sold_items: list[dict[str, Any]] = []
    sold_revenue = 0
    for row in sold_rows:
        band_pid = str(row["band_pid"])
        sku_id = str(row["linked_sku_id"] or "").strip() or _resolve_title_fallback_sku_id(
            str(row["title"] or ""), title_to_sku_id
        )
        sold_price = int(row["sold_price_krw"] or row["list_price_krw"] or 0)
        sold_revenue += sold_price
        buyer = extract_winner_nickname(
            str(row["comments_summary"] or row["winning_comment"] or ""),
            sold_price if sold_price > 0 else None,
            str(row["buyer_name"] or ""),
        )
        sku_photos = sku_media_map.get(sku_id, []) if sku_id else []
        if sku_photos:
            photos = _build_sku_photo_entries(store_id, sku_id, len(sku_photos))
        else:
            local_p, remote_u = _split_band_paths(
                str(row["thumbnail_path"] or ""),
                row["photo_urls_json"],
            )
            photos = _build_band_photo_entries(store_id, band_pid, local_p, remote_u)
        sold_items.append(
            {
                "band_pid": band_pid,
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "account_id": str(row["account_id"] or "default"),
                "title": str(row["title"] or row["sku_title"] or "상품명 미상"),
                "brand": str(row["brand"] or row["sku_brand"] or ""),
                "size": str(row["size"] or row["sku_size"] or "Free"),
                "sold_price_krw": sold_price,
                "buyer_nickname": buyer,
                "sold_at": str(row["sold_at"] or ""),
                "post_url": str(row["post_url"] or ""),
                "thumbnail_url": photos[0]["thumb_url"] if photos else "",
                "photo_count": len(photos),
                "photos": photos,
            }
        )

    return {
        "store_id": store_id,
        "captured_at": now.isoformat(),
        "counts": {
            "active": max(total_active_count, len(active_items)),
            "bidding": bidding_count,
            "scheduled": max(total_scheduled_count, len(scheduled_items)),
            "sold_14d": max(total_sold_14d_count, len(sold_items)),
            "sold_14d_revenue_krw": sold_revenue,
        },
        "damine_closing": damine_closing,
        "active_posts": active_items,
        "scheduled_queue": scheduled_items,
        "sold_posts": sold_items,
    }


__all__ = [
    "is_damine_lockout_now",
    "read_band_monitor_snapshot",
]

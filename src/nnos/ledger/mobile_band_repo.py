"""Zero-Qt SQLite repository for Mobile Web Band Status Monitor (PR-91)."""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, time, timedelta
from typing import Any

from nnos.domain.band_nickname import extract_winner_nickname
from nnos.domain.damine_lockout import is_damine_lockout_window_kst
from nnos.domain.entities import kst_now, kst_now_iso
from nnos.ledger.mobile_pickup_repo import (
    _build_band_photo_entries,
    _build_sku_photo_entries,
    _load_sku_media_map,
    _load_title_to_sku_info_map,
    _resolve_title_fallback_sku_info,
    _split_band_paths,
    is_non_product_band_notice,
)

_NOISE_NICKNAME_TOKENS = frozenset(
    {
        "답글",
        "좋아요",
        "삭제",
        "수정",
        "신고",
        "저요",
        "구매",
        "구매합니다",
        "입찰",
        "마감",
        "완료",
        "취소",
        "예약",
        "나인티나인",
        "다미네",
        "다미네옷가게",
        "방금",
        "오전",
        "오후",
    }
)
_COMMENT_NOISE_TAIL_RE = re.compile(
    r"(?:\d{1,2}월\s*\d{1,2}일|\d{4}[.-]\d{1,2}[.-]\d{1,2}|"
    r"오[전후]\s*\d{1,2}:\d{2}|\d+\s*(?:초|분|시간|일)\s*전|답글|좋아요).*$"
)


def extract_last_commenter_nickname(
    comments_summary: str,
    *,
    explicit_buyer: str = "",
) -> str:
    """Extract the last commenter's nickname even when no @mention exists."""
    explicit = str(explicit_buyer or "").strip().lstrip("@").strip()
    if explicit and explicit != "미확인 낙찰자":
        return explicit

    mentioned = extract_winner_nickname(comments_summary, explicit_buyer="")
    if mentioned and mentioned != "미확인 낙찰자":
        return mentioned

    raw = str(comments_summary or "").strip()
    if not raw:
        return ""

    lines = [ln.strip() for ln in re.split(r"[\r\n|]+", raw) if ln.strip()]
    last_line = lines[-1] if lines else raw
    colon_match = re.match(r"^\s*([^\s:：,]{1,24})\s*[:：]\s*.+$", last_line)
    if colon_match:
        cand = colon_match.group(1).strip().lstrip("@")
        if cand and cand not in _NOISE_NICKNAME_TOKENS and not re.fullmatch(r"[\d,]+원?", cand):
            return cand

    cleaned = _COMMENT_NOISE_TAIL_RE.sub("", last_line).strip()
    tokens = [tok.strip(",:：()[]") for tok in cleaned.split() if tok.strip(",:：()[]")]
    if len(tokens) >= 2:
        first = tokens[0].lstrip("@")
        if (
            first
            and first not in _NOISE_NICKNAME_TOKENS
            and not re.fullmatch(r"[\d,]+(?:천|만)?원?", first)
            and len(first) <= 20
        ):
            return first
    return ""


_LIVE_ACTIVE_BAND_POSTS_SQL = """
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
LEFT JOIN skus AS s ON s.sku_id = ccl.sku_id
WHERE UPPER(bp.post_status) IN ('ACTIVE', 'BIDDING')
  AND (s.sku_id IS NULL OR UPPER(COALESCE(s.state, '')) NOT IN ('SOLD', 'LIQUIDATED'))
  AND (
      ccl.sku_id IS NULL
      OR NOT EXISTS (
          SELECT 1
          FROM cross_channel_links AS newer_link
          JOIN band_ledger_posts AS newer_post
            ON newer_post.band_pid = newer_link.remote_pid
          WHERE newer_link.sku_id = ccl.sku_id
            AND UPPER(newer_link.channel_code) = 'BAND'
            AND UPPER(newer_post.post_status) IN ('ACTIVE', 'BIDDING')
            AND (
                COALESCE(NULLIF(newer_post.posted_at, ''), newer_post.updated_at)
                    > COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at)
                OR (
                    COALESCE(NULLIF(newer_post.posted_at, ''), newer_post.updated_at)
                        = COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at)
                    AND newer_post.band_pid > bp.band_pid
                )
            )
      )
  )
ORDER BY CASE WHEN UPPER(bp.post_status) = 'BIDDING' THEN 0 ELSE 1 END,
         posted_at DESC;
"""


def read_live_active_band_posts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Return the canonical, deduplicated live Band product posts (ACTIVE + BIDDING)."""
    rows = conn.execute(_LIVE_ACTIVE_BAND_POSTS_SQL).fetchall()
    return [
        row
        for row in rows
        if not is_non_product_band_notice(
            str(row["title"] or ""),
            list_price_krw=int(row["list_price_krw"] or 0),
            sold_price_krw=int(row["sold_price_krw"] or 0),
            linked_sku_id=str(row["linked_sku_id"] or ""),
        )
    ]


def read_live_active_band_metrics(conn: sqlite3.Connection) -> tuple[int, int]:
    """Return canonical live Band post count and listed-value sum for dashboard KPIs."""
    rows = read_live_active_band_posts(conn)
    return len(rows), sum(max(0, int(row["list_price_krw"] or 0)) for row in rows)


def count_today_unconfirmed_band_sold(conn: sqlite3.Connection, today: str) -> int | None:
    """Return today's canonical SOLD rows without a buyer; None means schema unavailable."""
    tables = {
        str(row[0])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table';").fetchall()
    }
    if "band_ledger_posts" not in tables:
        return None
    columns = {
        str(row[1]) for row in conn.execute("PRAGMA table_info(band_ledger_posts);").fetchall()
    }
    if not {"post_status", "updated_at", "posted_at", "buyer_name"}.issubset(columns):
        return None
    exclude_bunjang_sold = (
        "AND NOT EXISTS ("
        "SELECT 1 FROM cross_channel_links AS ccl "
        "JOIN skus AS s ON s.sku_id = ccl.sku_id "
        "WHERE ccl.remote_pid = bp.band_pid "
        "AND UPPER(ccl.channel_code) = 'BAND' "
        "AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang')"
        if {"cross_channel_links", "skus"}.issubset(tables)
        else ""
    )
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM band_ledger_posts AS bp "
        "WHERE UPPER(COALESCE(bp.post_status, '')) = 'SOLD' "
        "AND substr(COALESCE(NULLIF(bp.updated_at, ''), bp.posted_at, ''), 1, 10) = ? "
        "AND COALESCE(bp.buyer_name, '') IN ('', '미확인 낙찰자') "
        + exclude_bunjang_sold
        + ";",
        (today,),
    ).fetchone()
    return int(row["cnt"] or 0) if row else 0

def is_damine_lockout_now(store_id: str, now: datetime | None = None) -> bool:
    """Return True when Damine's 21:00/22:00 Band permission window is active."""
    if str(store_id or "").strip().lower() != "damine":
        return False
    return is_damine_lockout_window_kst(now)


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
        "scheduled_for_kst",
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
            window_label = "22:00 비상 재오픈 락아웃 보호 중"
    elif now_t < time(20, 55, 0):
        window_label = "21:00 마감 대기 중"
    elif now_t < time(21, 55, 0):
        window_label = "21:00 마감 완료 · 21:05 멘션/재오픈 구간"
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
            raw_detail = _safe_json_dict(row["detail_json"])
            if "details" in raw_detail and isinstance(raw_detail["details"], list):
                raw_detail = {
                    k: v
                    for k, v in raw_detail.items()
                    if k not in {"details", "uploader_summaries"}
                }
            checkpoints.append(
                {
                    "task_key": str(row["task_key"] or ""),
                    "planned_date": str(row["last_planned_for_date"] or ""),
                    "status": str(row["status"] or "IDLE"),
                    "last_started_at": str(row["last_started_at"] or ""),
                    "last_succeeded_at": str(row["last_succeeded_at"] or ""),
                    "updated_at": str(row["updated_at"] or ""),
                    "detail": raw_detail,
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
    limit = max(1, min(500, int(limit_per_bucket)))
    sold_start = (now.date() - timedelta(days=13)).isoformat()

    with db.read_connection() as conn:
        active_rows: list[sqlite3.Row] = []
        unconfirmed_rows: list[sqlite3.Row] = []
        sold_rows: list[sqlite3.Row] = []
        reserved_rows: list[sqlite3.Row] = []
        total_unconfirmed_count = 0

        try:
            active_rows = read_live_active_band_posts(conn)
            total_active_count = len(active_rows)
            active_rows = active_rows[:limit]

            unconfirmed_rows = list(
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
                           bp.winning_comment,
                           bp.buyer_name,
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
                    WHERE UPPER(bp.post_status) = 'BID_CANDIDATE'
                    ORDER BY posted_at DESC;
                    """
                ).fetchall()
            )
            unconfirmed_rows = [
                r
                for r in unconfirmed_rows
                if not is_non_product_band_notice(
                    str(r["title"] or ""),
                    list_price_krw=int(r["list_price_krw"] or 0),
                    sold_price_krw=int(r["sold_price_krw"] or 0),
                    linked_sku_id=str(r["linked_sku_id"] or ""),
                )
            ]
            total_unconfirmed_count = len(unconfirmed_rows)
            unconfirmed_rows = unconfirmed_rows[:limit]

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
        for r in unconfirmed_rows:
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
            for r in (*active_rows, *unconfirmed_rows, *sold_rows)
            if not str(r["linked_sku_id"] or "").strip()
        ]
        title_to_sku_info = _load_title_to_sku_info_map(conn, unlinked_titles)
        for sid_m, _ in title_to_sku_info.values():
            sku_ids.append(sid_m)
        sku_media_map = _load_sku_media_map(conn, list(dict.fromkeys(sku_ids)))

        damine_closing = _read_damine_closing_status(conn, store_id, now)

    active_items: list[dict[str, Any]] = []
    bidding_count = 0
    for row in active_rows:
        band_pid = str(row["band_pid"])
        sku_id = str(row["linked_sku_id"] or "").strip()
        sku_code = str(row["sku_code"] or "").strip()
        if not sku_id:
            sku_id, fb_code = _resolve_title_fallback_sku_info(
                str(row["title"] or ""), title_to_sku_info
            )
            if not sku_code and fb_code:
                sku_code = fb_code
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
                "sku_code": sku_code,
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
        sku_id, _fb_code = (
            (str(row["linked_sku_id"] or "").strip(), "")
            if str(row["linked_sku_id"] or "").strip()
            else _resolve_title_fallback_sku_info(str(row["title"] or ""), title_to_sku_info)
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

    unconfirmed_items: list[dict[str, Any]] = []
    for row in unconfirmed_rows:
        band_pid = str(row["band_pid"])
        sku_id, _fb_code = (
            (str(row["linked_sku_id"] or "").strip(), "")
            if str(row["linked_sku_id"] or "").strip()
            else _resolve_title_fallback_sku_info(str(row["title"] or ""), title_to_sku_info)
        )
        est_price = int(row["sold_price_krw"] or row["list_price_krw"] or 0)
        buyer = extract_last_commenter_nickname(
            str(row["comments_summary"] or row["winning_comment"] or ""),
            explicit_buyer=str(row["buyer_name"] or ""),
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
        unconfirmed_items.append(
            {
                "band_pid": band_pid,
                "sku_id": sku_id,
                "sku_code": str(row["sku_code"] or ""),
                "account_id": str(row["account_id"] or "default"),
                "title": str(row["title"] or row["sku_title"] or "상품명 미상"),
                "brand": str(row["brand"] or row["sku_brand"] or ""),
                "size": str(row["size"] or row["sku_size"] or "Free"),
                "list_price_krw": int(row["list_price_krw"] or 0),
                "sold_price_krw": est_price,
                "post_status": "BID_CANDIDATE",
                "comment_count": int(row["comment_count"] or 0),
                "winning_comment": str(row["winning_comment"] or ""),
                "comments_summary": str(row["comments_summary"] or ""),
                "buyer_nickname": buyer,
                "posted_at": str(row["posted_at"] or ""),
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
            "unconfirmed": max(total_unconfirmed_count, len(unconfirmed_items)),
            "scheduled": max(total_scheduled_count, len(scheduled_items)),
            "sold_14d": max(total_sold_14d_count, len(sold_items)),
            "sold_14d_revenue_krw": sold_revenue,
        },
        "damine_closing": damine_closing,
        "active_posts": active_items,
        "unconfirmed_posts": unconfirmed_items,
        "scheduled_queue": scheduled_items,
        "sold_posts": sold_items,
    }


def resolve_unconfirmed_band_post(
    db: Any,
    *,
    band_pid: str,
    action: str,
    buyer_nickname: str = "",
    sold_price_krw: int | None = None,
) -> dict[str, Any]:
    """Promote an unconfirmed Band post directly to SOLD ledger (no comment) or dismiss it."""
    norm_pid = str(band_pid or "").strip()
    if not norm_pid:
        raise ValueError("band_pid is required")
    norm_action = str(action or "").strip().lower()
    if norm_action not in {"confirm", "cancel"}:
        raise ValueError(f"Unsupported action: {action!r}")

    now_iso = kst_now_iso()
    with db.write_transaction() as conn:
        row = conn.execute(
            """
            SELECT band_pid, post_status, list_price_krw, sold_price_krw,
                   buyer_name, winning_comment, comments_summary
            FROM band_ledger_posts
            WHERE band_pid = ?
            LIMIT 1;
            """,
            (norm_pid,),
        ).fetchone()
        if row is None:
            raise KeyError(f"Band post not found: {norm_pid}")

        if norm_action == "cancel":
            conn.execute(
                """
                UPDATE band_ledger_posts
                SET post_status = 'DISMISSED',
                    updated_at = ?
                WHERE band_pid = ?;
                """,
                (now_iso, norm_pid),
            )
            return {
                "ok": True,
                "band_pid": norm_pid,
                "action": "cancel",
                "post_status": "DISMISSED",
                "comment_posted": False,
                "updated_at": now_iso,
            }

        resolved_buyer = extract_last_commenter_nickname(
            str(row["comments_summary"] or row["winning_comment"] or ""),
            explicit_buyer=str(buyer_nickname or row["buyer_name"] or ""),
        )
        if not resolved_buyer:
            raise ValueError("구매자 닉네임을 입력해 주세요 (멘션 없는 댓글 분류 필수).")

        if sold_price_krw is not None and int(sold_price_krw) > 0:
            resolved_price = int(sold_price_krw)
        elif row["sold_price_krw"] is not None and int(row["sold_price_krw"]) > 0:
            resolved_price = int(row["sold_price_krw"])
        else:
            resolved_price = max(0, int(row["list_price_krw"] or 0))

        conn.execute(
            """
            UPDATE band_ledger_posts
            SET post_status = 'SOLD',
                buyer_name = ?,
                sold_price_krw = ?,
                winning_comment = CASE
                    WHEN COALESCE(winning_comment, '') != '' THEN winning_comment
                    ELSE ?
                END,
                updated_at = ?
            WHERE band_pid = ?;
            """,
            (
                resolved_buyer,
                resolved_price,
                f"{resolved_buyer} (원장 수동확정)",
                now_iso,
                norm_pid,
            ),
        )
        return {
            "ok": True,
            "band_pid": norm_pid,
            "action": "confirm",
            "post_status": "SOLD",
            "buyer_nickname": resolved_buyer,
            "sold_price_krw": resolved_price,
            "comment_posted": False,
            "updated_at": now_iso,
        }


__all__ = [
    "extract_last_commenter_nickname",
    "is_damine_lockout_now",
    "read_band_monitor_snapshot",
    "resolve_unconfirmed_band_post",
]

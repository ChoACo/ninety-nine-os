"""PR-73 / PR-85: Read-only SQLite telemetry repository shared by HUD and Hub."""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from nnos.domain.band_rotation_planner import parse_kst_datetime
from nnos.domain.entities import KST

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class PlatformStatusSnapshot:
    """Concise per-platform inventory & 30-day sales summary for Dashboard v3."""

    channel_code: str
    active_count: int = 0
    hidden_or_reserved_count: int = 0
    dirty_or_linked_count: int = 0
    sold_30d_count: int = 0
    sold_30d_revenue_krw: int = 0
    inventory_value_krw: int = 0
    last_synced_at: str = ""


@dataclass(frozen=True, slots=True)
class DailyPlatformSalesRow:
    """Single-day per-platform sales volume and realized revenue breakdown."""

    sale_date: str
    bunjang_count: int = 0
    bunjang_revenue_krw: int = 0
    band_count: int = 0
    band_revenue_krw: int = 0
    other_count: int = 0
    other_revenue_krw: int = 0

    @property
    def total_count(self) -> int:
        return self.bunjang_count + self.band_count + self.other_count

    @property
    def total_revenue_krw(self) -> int:
        return self.bunjang_revenue_krw + self.band_revenue_krw + self.other_revenue_krw


def _read_bunjang_status(
    conn: sqlite3.Connection,
    captured_date: str,
) -> PlatformStatusSnapshot:
    inv_row = conn.execute(
        """
        WITH listing_state AS (
            SELECT l.sku_id,
                   MAX(CASE WHEN COALESCE(l.remote_listing_id, '') != ''
                                 OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE')
                            THEN 1 ELSE 0 END) AS registered,
                   MAX(CASE WHEN l.listing_status = 'ACTIVE'
                                 AND COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'),
                                    json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                              json_extract(l.channel_payload_json, '$.hidden'),
                                              0) = 0
                            THEN 1 ELSE 0 END) AS selling,
                   MAX(CASE WHEN l.listing_status = 'DELISTED'
                                 OR COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'),
                                    json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                             json_extract(l.channel_payload_json, '$.hidden'),
                                             0) = 1
                            THEN 1 ELSE 0 END) AS hidden,
                   MAX(COALESCE(l.last_synced_at, '')) AS last_synced_at
            FROM channel_listings AS l
            JOIN skus AS s ON s.sku_id = l.sku_id
            WHERE LOWER(l.channel_code) = 'bunjang'
            GROUP BY l.sku_id
        )
        SELECT
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                                   AND ls.selling = 1 AND ls.hidden = 0
                              THEN 1 ELSE 0 END), 0) AS active_count,
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                                   AND ls.hidden = 1
                              THEN 1 ELSE 0 END), 0) AS hidden_count,
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                                   AND (COALESCE(json_extract(s.attributes_json,
                                            '$.bunjang_sync_dirty'), 0) = 1
                                        OR COALESCE(json_array_length(json_extract(
                                            s.attributes_json, '$.bunjang_dirty_fields')), 0) > 0)
                              THEN 1 ELSE 0 END), 0) AS dirty_count,
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                              THEN s.base_list_price_krw ELSE 0 END), 0) AS inventory_value_krw,
            COALESCE(MAX(ls.last_synced_at), '') AS last_synced_at
        FROM skus AS s
        JOIN listing_state AS ls ON ls.sku_id = s.sku_id;
        """
    ).fetchone()

    sold_row = conn.execute(
        """
        WITH bunjang_sales AS (
            SELECT final_sold_price_krw AS price_krw, sold_at
            FROM sale_outcomes
            WHERE UPPER(channel_code) = 'BUNJANG'
              AND date(substr(sold_at, 1, 10)) >= date(?, 'start of month')
            UNION ALL
            SELECT h.sold_price_krw AS price_krw, h.sold_at
            FROM historical_sale_records AS h
            WHERE UPPER(h.channel_code) = 'BUNJANG'
              AND date(substr(h.sold_at, 1, 10)) >= date(?, 'start of month')
              AND NOT EXISTS (
                  SELECT 1 FROM channel_listings AS cl
                  JOIN sale_outcomes AS so ON so.sku_id = cl.sku_id
                  WHERE LOWER(cl.channel_code) = 'bunjang'
                    AND COALESCE(h.remote_listing_id, '') != ''
                    AND cl.remote_listing_id = h.remote_listing_id
              )
        )
        SELECT COUNT(*) AS cnt, COALESCE(SUM(price_krw), 0) AS rev
        FROM bunjang_sales;
        """,
        (captured_date, captured_date),
    ).fetchone()

    return PlatformStatusSnapshot(
        channel_code="bunjang",
        active_count=int(inv_row["active_count"] or 0) if inv_row is not None else 0,
        hidden_or_reserved_count=int(inv_row["hidden_count"] or 0) if inv_row is not None else 0,
        dirty_or_linked_count=int(inv_row["dirty_count"] or 0) if inv_row is not None else 0,
        sold_30d_count=int(sold_row["cnt"] or 0) if sold_row is not None else 0,
        sold_30d_revenue_krw=int(sold_row["rev"] or 0) if sold_row is not None else 0,
        inventory_value_krw=int(inv_row["inventory_value_krw"] or 0) if inv_row is not None else 0,
        last_synced_at=str(inv_row["last_synced_at"] or "") if inv_row is not None else "",
    )


def _is_live_future_band_reservation(
    payload_json: str,
    remote_listing_id: str,
    updated_at: str,
    now_kst: datetime,
) -> bool:
    try:
        payload = json.loads(payload_json or "{}")
    except (TypeError, ValueError):
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    scheduled_dt = parse_kst_datetime(payload.get("scheduled_for_kst"))
    if scheduled_dt is not None:
        return scheduled_dt > now_kst
    updated_dt = parse_kst_datetime(updated_at)
    return bool(
        str(remote_listing_id or "").strip()
        and updated_dt is not None
        and (now_kst - updated_dt) < timedelta(hours=18)
    )


def _read_band_status(
    conn: sqlite3.Connection,
    captured_at: datetime,
) -> PlatformStatusSnapshot:
    captured_date = captured_at.date().isoformat()
    now_kst = (
        captured_at.replace(tzinfo=KST)
        if captured_at.tzinfo is None
        else captured_at.astimezone(KST)
    )
    active_count = 0
    sold_30d_count = 0
    sold_30d_revenue_krw = 0
    inventory_value_krw = 0
    last_synced_at = ""
    try:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'ACTIVE'
                                       AND (posted_at = ''
                                            OR date(substr(posted_at, 1, 10)) >= date(?, '-30 day'))
                                  THEN 1 ELSE 0 END), 0) AS active_count,
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'ACTIVE'
                                       AND (posted_at = ''
                                            OR date(substr(posted_at, 1, 10)) >= date(?, '-30 day'))
                                  THEN COALESCE(list_price_krw, 0) ELSE 0 END), 0) AS inv_value,
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'SOLD'
                                       AND date(substr(COALESCE(NULLIF(posted_at, ''), updated_at),
                                                       1, 10)) >= date(?, 'start of month')
                                       AND NOT EXISTS (
                                           SELECT 1 FROM cross_channel_links AS ccl
                                           JOIN skus AS s ON s.sku_id = ccl.sku_id
                                           WHERE ccl.remote_pid = band_ledger_posts.band_pid
                                             AND UPPER(ccl.channel_code) = 'BAND'
                                             AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'
                                       )
                                  THEN 1 ELSE 0 END), 0) AS sold_cnt,
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'SOLD'
                                       AND date(substr(COALESCE(NULLIF(posted_at, ''), updated_at),
                                                       1, 10)) >= date(?, 'start of month')
                                       AND NOT EXISTS (
                                           SELECT 1 FROM cross_channel_links AS ccl
                                           JOIN skus AS s ON s.sku_id = ccl.sku_id
                                           WHERE ccl.remote_pid = band_ledger_posts.band_pid
                                             AND UPPER(ccl.channel_code) = 'BAND'
                                             AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'
                                       )
                                  THEN COALESCE(NULLIF(sold_price_krw, 0), list_price_krw, 0)
                                  ELSE 0 END), 0) AS sold_rev,
                COALESCE(MAX(last_synced_at), '') AS last_synced_at
            FROM band_ledger_posts;
            """,
            (captured_date, captured_date, captured_date, captured_date),
        ).fetchone()
        if row is not None:
            active_count = int(row["active_count"] or 0)
            inventory_value_krw = int(row["inv_value"] or 0)
            sold_30d_count = int(row["sold_cnt"] or 0)
            sold_30d_revenue_krw = int(row["sold_rev"] or 0)
            last_synced_at = str(row["last_synced_at"] or "")
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in _read_band_status: %s", type(exc).__name__, exc)

    reserved_count = 0
    try:
        res_rows = conn.execute(
            """
            SELECT l.sku_id, l.remote_listing_id, l.channel_payload_json, l.updated_at
            FROM channel_listings AS l
            JOIN skus AS s ON s.sku_id = l.sku_id
            WHERE LOWER(l.channel_code) = 'band'
              AND l.listing_status = 'RESERVED'
              AND s.state NOT IN ('SOLD', 'LIQUIDATED');
            """
        ).fetchall()
        live_reserved_skus = {
            str(r["sku_id"])
            for r in res_rows
            if _is_live_future_band_reservation(
                str(r["channel_payload_json"] or "{}"),
                str(r["remote_listing_id"] or ""),
                str(r["updated_at"] or ""),
                now_kst,
            )
        }
        reserved_count = len(live_reserved_skus)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in _read_band_status: %s", type(exc).__name__, exc)

    linked_count = 0
    try:
        link_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM cross_channel_links
            WHERE UPPER(channel_code) = 'BAND';
            """
        ).fetchone()
        if link_row is not None:
            linked_count = int(link_row["cnt"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in _read_band_status: %s", type(exc).__name__, exc)

    return PlatformStatusSnapshot(
        channel_code="band",
        active_count=active_count,
        hidden_or_reserved_count=reserved_count,
        dirty_or_linked_count=linked_count,
        sold_30d_count=sold_30d_count,
        sold_30d_revenue_krw=sold_30d_revenue_krw,
        inventory_value_krw=inventory_value_krw,
        last_synced_at=last_synced_at,
    )


def read_platform_status_snapshots(
    conn: sqlite3.Connection,
    captured_at: datetime,
) -> tuple[PlatformStatusSnapshot, PlatformStatusSnapshot]:
    """Return `(bunjang_status, band_status)` snapshots from the WAL database."""
    captured_date = captured_at.date().isoformat()
    return (
        _read_bunjang_status(conn, captured_date),
        _read_band_status(conn, captured_at),
    )


def read_daily_platform_sales(
    conn: sqlite3.Connection,
    captured_at: datetime,
    *,
    days: int = 14,
) -> tuple[DailyPlatformSalesRow, ...]:
    """Aggregate daily per-platform sales counts and realized revenue without double-counting."""
    captured_date = captured_at.date().isoformat()
    lookback = f"-{max(1, int(days)) - 1} day"
    buckets: dict[str, dict[str, int]] = {}

    def _add(date_str: str, platform: str, count: int, revenue: int) -> None:
        day = str(date_str or "").strip()[:10]
        if len(day) != 10:
            return
        entry = buckets.setdefault(
            day,
            {
                "bunjang_cnt": 0,
                "bunjang_rev": 0,
                "band_cnt": 0,
                "band_rev": 0,
                "other_cnt": 0,
                "other_rev": 0,
            },
        )
        entry[f"{platform}_cnt"] += int(count)
        entry[f"{platform}_rev"] += int(revenue)

    # 1. Bunjang & other channels from sale_outcomes + historical_sale_records.
    outcome_rows = conn.execute(
        """
        WITH all_non_band AS (
            SELECT substr(sold_at, 1, 10) AS sale_date,
                   UPPER(channel_code) AS ch,
                   final_sold_price_krw AS price_krw
            FROM sale_outcomes
            WHERE UPPER(channel_code) != 'BAND'
              AND date(substr(sold_at, 1, 10)) >= date(?, ?)
            UNION ALL
            SELECT substr(h.sold_at, 1, 10) AS sale_date,
                   UPPER(h.channel_code) AS ch,
                   h.sold_price_krw AS price_krw
            FROM historical_sale_records AS h
            WHERE UPPER(h.channel_code) != 'BAND'
              AND date(substr(h.sold_at, 1, 10)) >= date(?, ?)
              AND NOT EXISTS (
                  SELECT 1 FROM channel_listings AS cl
                  JOIN sale_outcomes AS so ON so.sku_id = cl.sku_id
                  WHERE LOWER(cl.channel_code) = LOWER(h.channel_code)
                    AND COALESCE(h.remote_listing_id, '') != ''
                    AND cl.remote_listing_id = h.remote_listing_id
              )
        )
        SELECT sale_date, ch, COUNT(*) AS cnt, COALESCE(SUM(price_krw), 0) AS rev
        FROM all_non_band
        GROUP BY sale_date, ch;
        """,
        (captured_date, lookback, captured_date, lookback),
    ).fetchall()
    for row in outcome_rows:
        platform = "bunjang" if str(row["ch"]) == "BUNJANG" else "other"
        _add(str(row["sale_date"]), platform, int(row["cnt"] or 0), int(row["rev"] or 0))

    # 2. Naver Band sold posts from standalone band_ledger_posts (primary Band SSOT).
    has_band_ledger = False
    try:
        band_rows = conn.execute(
            """
            SELECT substr(COALESCE(NULLIF(posted_at, ''), updated_at), 1, 10) AS sale_date,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(COALESCE(NULLIF(sold_price_krw, 0), list_price_krw, 0)), 0) AS rev
            FROM band_ledger_posts
            WHERE UPPER(post_status) = 'SOLD'
              AND date(substr(COALESCE(NULLIF(posted_at, ''), updated_at), 1, 10)) >= date(?, ?)
              AND NOT EXISTS (
                  SELECT 1 FROM cross_channel_links AS ccl
                  JOIN skus AS s ON s.sku_id = ccl.sku_id
                  WHERE ccl.remote_pid = band_ledger_posts.band_pid
                    AND UPPER(ccl.channel_code) = 'BAND'
                    AND LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'
              )
            GROUP BY sale_date;
            """,
            (captured_date, lookback),
        ).fetchall()
        has_band_ledger = True
        for row in band_rows:
            _add(str(row["sale_date"]), "band", int(row["cnt"] or 0), int(row["rev"] or 0))
    except sqlite3.OperationalError:
        has_band_ledger = False

    # 3. Band sale_outcomes not already present in band_ledger_posts via cross_channel_links.
    if has_band_ledger:
        extra_band_rows = conn.execute(
            """
            SELECT substr(so.sold_at, 1, 10) AS sale_date,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(so.final_sold_price_krw), 0) AS rev
            FROM sale_outcomes AS so
            WHERE UPPER(so.channel_code) = 'BAND'
              AND date(substr(so.sold_at, 1, 10)) >= date(?, ?)
              AND NOT EXISTS (
                  SELECT 1
                  FROM cross_channel_links AS ccl
                  JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
                  WHERE ccl.sku_id = so.sku_id
                    AND UPPER(ccl.channel_code) = 'BAND'
                    AND UPPER(bp.post_status) = 'SOLD'
              )
            GROUP BY sale_date;
            """,
            (captured_date, lookback),
        ).fetchall()
    else:
        extra_band_rows = conn.execute(
            """
            SELECT substr(sold_at, 1, 10) AS sale_date,
                   COUNT(*) AS cnt,
                   COALESCE(SUM(final_sold_price_krw), 0) AS rev
            FROM sale_outcomes
            WHERE UPPER(channel_code) = 'BAND'
              AND date(substr(sold_at, 1, 10)) >= date(?, ?)
            GROUP BY sale_date;
            """,
            (captured_date, lookback),
        ).fetchall()
    for row in extra_band_rows:
        _add(str(row["sale_date"]), "band", int(row["cnt"] or 0), int(row["rev"] or 0))

    result = [
        DailyPlatformSalesRow(
            sale_date=day,
            bunjang_count=vals["bunjang_cnt"],
            bunjang_revenue_krw=vals["bunjang_rev"],
            band_count=vals["band_cnt"],
            band_revenue_krw=vals["band_rev"],
            other_count=vals["other_cnt"],
            other_revenue_krw=vals["other_rev"],
        )
        for day, vals in sorted(buckets.items(), reverse=True)
    ]
    return tuple(result)




def read_other_channel_month_sales(
    conn: sqlite3.Connection,
    captured_date: str,
) -> tuple[int, int]:
    """Return (count, revenue_krw) for this-month non-Bunjang/non-Band sales (Karrot/Direct)."""
    cnt = 0
    rev = 0
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(final_sold_price_krw), 0) AS rev
            FROM sale_outcomes
            WHERE UPPER(COALESCE(channel_code, '')) NOT IN ('', 'BUNJANG', 'BAND')
              AND date(substr(sold_at, 1, 10)) >= date(?, 'start of month');
            """,
            (captured_date,),
        ).fetchone()
        if row is not None:
            cnt += int(row["cnt"] or 0)
            rev += int(row["rev"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in read_other_channel_month_sales: %s", type(exc).__name__, exc)
    try:
        fb = conn.execute(
            """
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(COALESCE(s.final_sold_price, s.base_list_price_krw, 0)), 0) AS rev
            FROM skus AS s
            WHERE s.state IN ('SOLD', 'LIQUIDATED')
              AND UPPER(COALESCE(s.sold_channel, '')) NOT IN ('', 'BUNJANG', 'BAND')
              AND date(substr(COALESCE(NULLIF(s.sold_at, ''), s.updated_at), 1, 10))
                  >= date(?, 'start of month')
              AND NOT EXISTS (
                  SELECT 1 FROM sale_outcomes AS so WHERE so.sku_id = s.sku_id
              );
            """,
            (captured_date,),
        ).fetchone()
        if fb is not None:
            cnt += int(fb["cnt"] or 0)
            rev += int(fb["rev"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug(
            "Ignored %s in read_other_channel_month_sales(skus): %s",
            type(exc).__name__,
            exc,
        )
    return cnt, rev


def read_karrot_month_sales(
    conn: sqlite3.Connection,
    captured_date: str,
) -> tuple[int, int]:
    """Return (count, revenue_krw) specifically for this-month Karrot (당근) sales."""
    cnt = 0
    rev = 0
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(final_sold_price_krw), 0) AS rev
            FROM sale_outcomes
            WHERE UPPER(COALESCE(channel_code, '')) = 'KARROT'
              AND date(substr(sold_at, 1, 10)) >= date(?, 'start of month');
            """,
            (captured_date,),
        ).fetchone()
        if row is not None:
            cnt += int(row["cnt"] or 0)
            rev += int(row["rev"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in read_karrot_month_sales: %s", type(exc).__name__, exc)
    try:
        fb = conn.execute(
            """
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(COALESCE(s.final_sold_price, s.base_list_price_krw, 0)), 0) AS rev
            FROM skus AS s
            WHERE s.state IN ('SOLD', 'LIQUIDATED')
              AND UPPER(COALESCE(s.sold_channel, '')) = 'KARROT'
              AND date(substr(COALESCE(NULLIF(s.sold_at, ''), s.updated_at), 1, 10))
                  >= date(?, 'start of month')
              AND NOT EXISTS (
                  SELECT 1 FROM sale_outcomes AS so WHERE so.sku_id = s.sku_id
              );
            """,
            (captured_date,),
        ).fetchone()
        if fb is not None:
            cnt += int(fb["cnt"] or 0)
            rev += int(fb["rev"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in read_karrot_month_sales(skus): %s", type(exc).__name__, exc)
    return cnt, rev


def read_ops_health_summary(
    conn: sqlite3.Connection,
    captured_date: str,
) -> dict[str, int]:
    """Return compact operational anomaly counts for Dashboard v3 right-bottom card."""
    need_hide = 0
    double_warn = 0
    grace_7d = 0
    try:
        row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN s.state IN ('SOLD', 'LIQUIDATED')
                                       AND LOWER(COALESCE(s.sold_channel, ''))
                                           NOT IN ('', 'bunjang')
                                       AND EXISTS (
                                           SELECT 1 FROM channel_listings AS l
                                           WHERE l.sku_id = s.sku_id
                                             AND LOWER(l.channel_code) = 'bunjang'
                                             AND l.listing_status = 'ACTIVE'
                                       )
                                  THEN 1 ELSE 0 END), 0) AS need_hide,
                COALESCE(SUM(CASE WHEN s.state IN ('SOLD', 'LIQUIDATED')
                                       AND json_extract(
                                           s.attributes_json, '$.double_sale_warning') = 1
                                  THEN 1 ELSE 0 END), 0) AS double_warn,
                COALESCE(SUM(CASE WHEN s.state IN ('SOLD', 'LIQUIDATED')
                                       AND LOWER(COALESCE(s.sold_channel, ''))
                                           NOT IN ('', 'bunjang')
                                       AND COALESCE(json_extract(
                                           s.attributes_json,
                                           '$.bunjang_deleted_after_3d'), 0) = 0
                                       AND date(substr(COALESCE(
                                           NULLIF(json_extract(
                                               s.attributes_json, '$.band_sold_at'), ''),
                                           s.sold_at,
                                           ''
                                       ), 1, 10)) <= date(?, '-7 day')
                                       AND EXISTS (
                                           SELECT 1 FROM channel_listings AS l
                                           WHERE l.sku_id = s.sku_id
                                             AND LOWER(l.channel_code) = 'bunjang'
                                             AND l.listing_status != 'DELISTED'
                                       )
                                  THEN 1 ELSE 0 END), 0) AS grace_7d
            FROM skus AS s;
            """,
            (captured_date,),
        ).fetchone()
        if row is not None:
            need_hide = int(row["need_hide"] or 0)
            double_warn = int(row["double_warn"] or 0)
            grace_7d = int(row["grace_7d"] or 0)
    except sqlite3.OperationalError as exc:
        logger.debug("Ignored %s in read_ops_health_summary: %s", type(exc).__name__, exc)
    return {
        "need_hide_count": need_hide,
        "double_sale_warning_count": double_warn,
        "grace_7d_ready_count": grace_7d,
    }


__all__ = [
    "DailyPlatformSalesRow",
    "PlatformStatusSnapshot",
    "read_daily_platform_sales",
    "read_ops_health_summary",
    "read_other_channel_month_sales",
    "read_platform_status_snapshots",
]

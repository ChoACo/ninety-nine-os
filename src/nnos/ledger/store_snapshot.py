"""Single-source-of-truth (Read SSOT) store snapshot shared across all v3 Hub tabs."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

_KST = timezone(timedelta(hours=9))


@dataclass(frozen=True)
class StoreLedgerSnapshot:
    """Authoritative store-wide SKU, Bunjang, Band, and channel-linkage counts."""

    total_skus: int = 0
    active_skus: int = 0
    sold_skus: int = 0
    karrot_sold_skus: int = 0
    channel_all: int = 0
    both: int = 0
    bunjang_only: int = 0
    band_only: int = 0
    unlisted: int = 0
    bunjang_active: int = 0
    bunjang_hidden: int = 0
    bunjang_sold: int = 0
    bunjang_dirty: int = 0
    bunjang_inventory_value_krw: int = 0
    bunjang_last_synced_at: str = ""
    band_active: int = 0
    band_reserved: int = 0
    band_sold: int = 0
    band_last_synced_at: str = ""


def existing_table_names(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table';"
        ).fetchall()
    )


def has_bunjang_sql(alias: str = "s") -> str:
    """Canonical SQL predicate for whether a SKU is linked/active on Bunjang."""
    return f"""(
        EXISTS (
            SELECT 1 FROM channel_listings AS cl
            WHERE cl.sku_id = {alias}.sku_id
              AND LOWER(cl.channel_code) = 'bunjang'
              AND cl.listing_status = 'ACTIVE'
        )
        OR EXISTS (
            SELECT 1 FROM channel_listings AS cl2
            WHERE cl2.sku_id = {alias}.sku_id
              AND LOWER(cl2.channel_code) = 'bunjang'
              AND COALESCE(cl2.remote_listing_id, '') != ''
              AND cl2.listing_status NOT IN ('DELISTED', 'DRAFT')
        )
    )"""


def has_band_ledger_sql(
    alias: str = "s",
    existing_tables: frozenset[str] | set[str] = frozenset(),
) -> str:
    if not {"cross_channel_links", "band_ledger_posts"}.issubset(existing_tables):
        return "0"
    return (
        f"EXISTS (SELECT 1 FROM cross_channel_links AS ccl "
        f"JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid "
        f"WHERE ccl.sku_id = {alias}.sku_id AND UPPER(ccl.channel_code) = 'BAND' "
        f"AND UPPER(COALESCE(bp.post_status, '')) NOT IN "
        f"('SOLD', 'DELETED', 'ENDED', 'CANCELLED', 'DISMISSED', 'NOTICE'))"
    )


def has_band_sql(
    alias: str = "s",
    existing_tables: frozenset[str] | set[str] = frozenset(),
) -> str:
    """Canonical SQL predicate for whether a SKU is linked/active on Naver Band."""
    return f"""(
        EXISTS (
            SELECT 1 FROM channel_listings AS clb
            WHERE clb.sku_id = {alias}.sku_id
              AND LOWER(clb.channel_code) = 'band'
              AND clb.listing_status IN ('ACTIVE', 'RESERVED')
        )
        OR {has_band_ledger_sql(alias, existing_tables)}
    )"""


def read_store_snapshot(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    state_filter: str = "ALL",
    query: str = "",
    existing_tables: frozenset[str] | set[str] | None = None,
) -> StoreLedgerSnapshot:
    """Read authoritative SKU, Bunjang, Band, and channel counts in one place."""
    tables = existing_table_names(conn) if existing_tables is None else frozenset(existing_tables)
    ref_now = now if now is not None else datetime.now(_KST)
    captured_date = ref_now.date().isoformat()

    counts_row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            SUM(CASE WHEN state = 'SOLD' THEN 1 ELSE 0 END) AS sold,
            SUM(CASE WHEN state != 'SOLD' AND state != 'LIQUIDATED' THEN 1 ELSE 0 END) AS active,
            SUM(CASE WHEN state = 'SOLD' AND LOWER(COALESCE(sold_channel, '')) = 'karrot'
                THEN 1 ELSE 0 END) AS karrot_sold
        FROM skus
        WHERE state != 'LIQUIDATED';
        """
    ).fetchone()

    st = str(state_filter or "ALL").strip().upper()
    q = str(query or "").strip()
    where_clauses = ["s.state != 'LIQUIDATED'"]
    params: list[Any] = []
    if st == "ACTIVE":
        where_clauses.append(
            "s.state IN ('ANALYZED', 'LISTED', 'ROTATING', 'DRAFT', 'SOURCED', 'PHOTOGRAPHED')"
        )
    elif st == "SOLD":
        where_clauses.append("s.state = 'SOLD'")
    if q:
        like = f"%{q}%"
        where_clauses.append(
            "(s.title LIKE ? OR s.brand LIKE ? OR s.sku_code LIKE ? "
            "OR s.category LIKE ? OR s.size LIKE ?)"
        )
        params.extend([like, like, like, like, like])
    where_sql = " AND ".join(where_clauses)

    ch_row = conn.execute(
        f"""
        WITH scoped AS (
            SELECT s.sku_id,
                   s.state,
                   {has_bunjang_sql("s")} AS has_bunjang,
                   {has_band_sql("s", tables)} AS has_band
            FROM skus AS s
            WHERE {where_sql}
        )
        SELECT
            COUNT(*) AS channel_all,
            SUM(
                CASE WHEN state != 'SOLD' AND has_bunjang AND has_band THEN 1 ELSE 0 END
            ) AS both_cnt,
            SUM(
                CASE WHEN state != 'SOLD' AND has_bunjang AND NOT has_band THEN 1 ELSE 0 END
            ) AS bj_only_cnt,
            SUM(
                CASE WHEN state != 'SOLD' AND NOT has_bunjang AND has_band THEN 1 ELSE 0 END
            ) AS band_only_cnt,
            SUM(
                CASE WHEN state != 'SOLD' AND NOT has_bunjang AND NOT has_band THEN 1 ELSE 0 END
            ) AS unlisted_cnt
        FROM scoped;
        """,
        tuple(params),
    ).fetchone()

    bj_row = conn.execute(
        """
        WITH listing_state AS (
            SELECT l.sku_id,
                   MAX(CASE WHEN COALESCE(l.remote_listing_id, '') != ''
                                 OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE')
                            THEN 1 ELSE 0 END) AS registered,
                   MAX(
                       CASE WHEN l.listing_status = 'ACTIVE'
                                 AND COALESCE(
                                     json_extract(s.attributes_json, '$.bunjang_hidden'),
                                     json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                     json_extract(l.channel_payload_json, '$.hidden'),
                                     0
                                 ) = 0
                            THEN 1 ELSE 0 END
                   ) AS selling,
                   MAX(
                       CASE WHEN l.listing_status = 'DELISTED'
                                 OR COALESCE(
                                     json_extract(s.attributes_json, '$.bunjang_hidden'),
                                     json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                     json_extract(l.channel_payload_json, '$.hidden'),
                                     0
                                 ) = 1
                            THEN 1 ELSE 0 END
                   ) AS hidden,
                   MAX(CASE WHEN l.listing_status = 'SOLD_HERE' THEN 1 ELSE 0 END) AS sold_here,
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
                                   AND s.state != 'LIQUIDATED'
                                   AND ls.hidden = 1
                              THEN 1 ELSE 0 END), 0) AS hidden_count,
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND (s.state = 'SOLD' OR ls.sold_here = 1)
                              THEN 1 ELSE 0 END), 0) AS sold_count,
            COALESCE(
                SUM(
                    CASE WHEN ls.registered = 1
                              AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                              AND (
                                  COALESCE(
                                      json_extract(s.attributes_json, '$.bunjang_sync_dirty'), 0
                                  ) = 1
                                  OR COALESCE(
                                      json_array_length(
                                          json_extract(s.attributes_json, '$.bunjang_dirty_fields')
                                      ),
                                      0
                                  ) > 0
                              )
                         THEN 1 ELSE 0 END
                ),
                0
            ) AS dirty_count,
            COALESCE(SUM(CASE WHEN ls.registered = 1
                                   AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                              THEN s.base_list_price_krw ELSE 0 END), 0) AS inventory_value_krw,
            COALESCE(MAX(ls.last_synced_at), '') AS last_synced_at
        FROM skus AS s
        JOIN listing_state AS ls ON ls.sku_id = s.sku_id;
        """
    ).fetchone()

    band_active = 0
    band_reserved = 0
    band_sold = 0
    band_last_synced = ""
    if "band_ledger_posts" in tables:
        bd_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'ACTIVE'
                                       AND (posted_at = ''
                                            OR date(substr(posted_at, 1, 10)) >= date(?, '-30 day'))
                                  THEN 1 ELSE 0 END), 0) AS active_cnt,
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'SOLD'
                                       AND date(substr(
                                           COALESCE(NULLIF(posted_at, ''), updated_at), 1, 10
                                       )) >= date(?, 'start of month')
                                  THEN 1 ELSE 0 END), 0) AS sold_cnt,
                COALESCE(MAX(COALESCE(last_synced_at, updated_at, '')), '') AS last_synced
            FROM band_ledger_posts;
            """,
            (captured_date, captured_date),
        ).fetchone()
        if bd_row is not None:
            band_active = int(bd_row["active_cnt"] or 0)
            band_sold = int(bd_row["sold_cnt"] or 0)
            band_last_synced = str(bd_row["last_synced"] or "")

    res_row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM channel_listings
        WHERE LOWER(channel_code) = 'band' AND listing_status = 'RESERVED';
        """
    ).fetchone()
    if res_row is not None:
        band_reserved = int(res_row["cnt"] or 0)

    return StoreLedgerSnapshot(
        total_skus=int((counts_row["total"] if counts_row else 0) or 0),
        active_skus=int((counts_row["active"] if counts_row else 0) or 0),
        sold_skus=int((counts_row["sold"] if counts_row else 0) or 0),
        karrot_sold_skus=int((counts_row["karrot_sold"] if counts_row else 0) or 0),
        channel_all=int((ch_row["channel_all"] if ch_row else 0) or 0),
        both=int((ch_row["both_cnt"] if ch_row else 0) or 0),
        bunjang_only=int((ch_row["bj_only_cnt"] if ch_row else 0) or 0),
        band_only=int((ch_row["band_only_cnt"] if ch_row else 0) or 0),
        unlisted=int((ch_row["unlisted_cnt"] if ch_row else 0) or 0),
        bunjang_active=int((bj_row["active_count"] if bj_row else 0) or 0),
        bunjang_hidden=int((bj_row["hidden_count"] if bj_row else 0) or 0),
        bunjang_sold=int((bj_row["sold_count"] if bj_row else 0) or 0),
        bunjang_dirty=int((bj_row["dirty_count"] if bj_row else 0) or 0),
        bunjang_inventory_value_krw=int((bj_row["inventory_value_krw"] if bj_row else 0) or 0),
        bunjang_last_synced_at=str((bj_row["last_synced_at"] if bj_row else "") or ""),
        band_active=band_active,
        band_reserved=band_reserved,
        band_sold=band_sold,
        band_last_synced_at=band_last_synced,
    )

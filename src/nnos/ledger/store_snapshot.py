"""Single-source-of-truth (Read SSOT) store snapshot shared across all v3 Hub tabs.

All counts are derived strictly from the 3 canonical genealogy heads:
- ``sku_head`` (Root SKU lifecycle)
- ``bunjang_head`` (Bunjang 1:1 listing & live/hidden/absent state)
- ``band_head`` (Naver Band posts, live reservations & deduplication)
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from nnos.ledger.band_head import (
    has_band_ledger_sql,
    has_band_sql,
    read_band_head_metrics,
)
from nnos.ledger.bunjang_head import (
    has_bunjang_sql,
    read_bunjang_head_metrics,
)
from nnos.ledger.sku_head import read_sku_lifecycle_counts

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
    unlinked_band_posts: int = 0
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
    band_reserved_synced_at: str = ""


def existing_table_names(conn: sqlite3.Connection) -> frozenset[str]:
    return frozenset(
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table';"
        ).fetchall()
    )


def read_store_snapshot(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    state_filter: str = "ALL",
    query: str = "",
    existing_tables: frozenset[str] | set[str] | None = None,
) -> StoreLedgerSnapshot:
    """Read authoritative SKU, Bunjang, Band, and channel counts from canonical heads."""
    tables = existing_table_names(conn) if existing_tables is None else frozenset(existing_tables)
    ref_now = now if now is not None else datetime.now(_KST)

    sku_counts = read_sku_lifecycle_counts(conn)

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

    bj = read_bunjang_head_metrics(conn)
    bd = read_band_head_metrics(conn, now=ref_now, existing_tables=tables)
    unlinked_band_posts = 0
    if {"band_ledger_posts", "cross_channel_links"}.issubset(tables):
        try:
            u_row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM band_ledger_posts AS bp
                LEFT JOIN cross_channel_links AS ccl
                  ON ccl.remote_pid = bp.band_pid
                 AND UPPER(ccl.channel_code) = 'BAND'
                 AND ccl.match_status != 'UNLINKED'
                WHERE UPPER(COALESCE(bp.post_status, '')) NOT IN (
                    'NOTICE', 'DELETED', 'ENDED', 'CANCELLED', 'DISMISSED', 'SUPERSEDED'
                )
                  AND COALESCE(ccl.sku_id, '') = ''
                  AND date(substr(COALESCE(NULLIF(bp.posted_at, ''), bp.created_at), 1, 10)) >= date('now', '-14 days');
                """
            ).fetchone()
            unlinked_band_posts = int(u_row["cnt"] or 0) if u_row is not None else 0
        except sqlite3.OperationalError:
            unlinked_band_posts = 0

    return StoreLedgerSnapshot(
        total_skus=sku_counts["total"],
        active_skus=sku_counts["active"],
        sold_skus=sku_counts["sold"],
        karrot_sold_skus=sku_counts["karrot_sold"],
        channel_all=int((ch_row["channel_all"] if ch_row else 0) or 0),
        both=int((ch_row["both_cnt"] if ch_row else 0) or 0),
        bunjang_only=int((ch_row["bj_only_cnt"] if ch_row else 0) or 0),
        band_only=0,
        unlinked_band_posts=unlinked_band_posts,
        unlisted=int((ch_row["unlisted_cnt"] if ch_row else 0) or 0),
        bunjang_active=int(bj["active"]),
        bunjang_hidden=int(bj["hidden"]),
        bunjang_sold=int(bj["sold"]),
        bunjang_dirty=int(bj["dirty"]),
        bunjang_inventory_value_krw=int(bj["inventory_value_krw"]),
        bunjang_last_synced_at=str(bj["last_synced_at"]),
        band_active=int(bd["active"]),
        band_reserved=int(bd["reserved"]),
        band_sold=int(bd["sold"]),
        band_last_synced_at=str(bd["last_synced_at"]),
        band_reserved_synced_at=str(bd["reserved_synced_at"]),
    )


__all__ = [
    "StoreLedgerSnapshot",
    "existing_table_names",
    "has_band_ledger_sql",
    "has_band_sql",
    "has_bunjang_sql",
    "read_store_snapshot",
]

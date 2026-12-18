"""Canonical Root Head for SKU identity, lifecycle invariants, and counts."""

from __future__ import annotations

import sqlite3

from nnos.domain.entities import kst_now_iso


def reconcile_sku_state_invariants(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
) -> dict[str, int]:
    """Heal SKU lifecycle contradictions against channel heads (never deletes SOLD)."""
    ts = now_iso or kst_now_iso()

    # 1) Any non-SOLD/non-LIQUIDATED SKU that has a confirmed SOLD_HERE Bunjang listing
    #    must be promoted to SOLD so active_skus and bunjang_active never diverge.
    cur_bj_sold = conn.execute(
        """
        UPDATE skus
        SET state = 'SOLD',
            sold_channel = COALESCE(NULLIF(sold_channel, ''), 'bunjang'),
            final_sold_price = COALESCE(final_sold_price, base_list_price_krw, 0),
            sold_at = COALESCE(NULLIF(sold_at, ''), ?),
            updated_at = ?
        WHERE state NOT IN ('SOLD', 'LIQUIDATED')
          AND EXISTS (
              SELECT 1 FROM channel_listings AS cl
              WHERE cl.sku_id = skus.sku_id
                AND LOWER(cl.channel_code) = 'bunjang'
                AND cl.listing_status = 'SOLD_HERE'
          )
          AND NOT EXISTS (
              SELECT 1 FROM channel_listings AS cl_act
              WHERE cl_act.sku_id = skus.sku_id
                AND LOWER(cl_act.channel_code) = 'bunjang'
                AND cl_act.listing_status = 'ACTIVE'
          );
        """,
        (ts, ts),
    )
    promoted_sold = int(cur_bj_sold.rowcount or 0)

    # 2) Any ANALYZED/SOURCED/PHOTOGRAPHED SKU that has an ACTIVE Bunjang listing
    #    should be in LISTED state.
    cur_listed = conn.execute(
        """
        UPDATE skus
        SET state = 'LISTED',
            updated_at = ?
        WHERE state IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED')
          AND EXISTS (
              SELECT 1 FROM channel_listings AS cl
              WHERE cl.sku_id = skus.sku_id
                AND LOWER(cl.channel_code) = 'bunjang'
                AND cl.listing_status = 'ACTIVE'
                AND COALESCE(cl.remote_listing_id, '') != ''
          );
        """,
        (ts,),
    )
    promoted_listed = int(cur_listed.rowcount or 0)

    return {
        "promoted_sold": promoted_sold,
        "promoted_listed": promoted_listed,
        "total_healed": promoted_sold + promoted_listed,
    }


def read_sku_lifecycle_counts(conn: sqlite3.Connection) -> dict[str, int]:
    """Single canonical SKU lifecycle count (guarantees total == active + sold)."""
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total,
            COALESCE(SUM(CASE WHEN state = 'SOLD' THEN 1 ELSE 0 END), 0) AS sold,
            COALESCE(
                SUM(CASE WHEN state != 'SOLD' AND state != 'LIQUIDATED' THEN 1 ELSE 0 END),
                0
            ) AS active,
            COALESCE(
                SUM(
                    CASE WHEN state = 'SOLD' AND LOWER(COALESCE(sold_channel, '')) = 'karrot'
                         THEN 1 ELSE 0 END
                ),
                0
            ) AS karrot_sold
        FROM skus
        WHERE state != 'LIQUIDATED';
        """
    ).fetchone()
    if row is None:
        return {"total": 0, "active": 0, "sold": 0, "karrot_sold": 0}
    return {
        "total": int(row["total"] or 0),
        "active": int(row["active"] or 0),
        "sold": int(row["sold"] or 0),
        "karrot_sold": int(row["karrot_sold"] or 0),
    }


def count_sku_state_mismatches(conn: sqlite3.Connection) -> int:
    """Count SKUs whose state contradicts their Bunjang listing status."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM skus AS s
        WHERE (
            s.state NOT IN ('SOLD', 'LIQUIDATED')
            AND EXISTS (
                SELECT 1 FROM channel_listings AS cl
                WHERE cl.sku_id = s.sku_id
                  AND LOWER(cl.channel_code) = 'bunjang'
                  AND cl.listing_status = 'SOLD_HERE'
            )
            AND NOT EXISTS (
                SELECT 1 FROM channel_listings AS cl_act
                WHERE cl_act.sku_id = s.sku_id
                  AND LOWER(cl_act.channel_code) = 'bunjang'
                  AND cl_act.listing_status = 'ACTIVE'
            )
        ) OR (
            s.state IN ('SOURCED', 'PHOTOGRAPHED', 'ANALYZED')
            AND EXISTS (
                SELECT 1 FROM channel_listings AS cl
                WHERE cl.sku_id = s.sku_id
                  AND LOWER(cl.channel_code) = 'bunjang'
                  AND cl.listing_status = 'ACTIVE'
                  AND COALESCE(cl.remote_listing_id, '') != ''
            )
        );
        """
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


__all__ = [
    "count_sku_state_mismatches",
    "read_sku_lifecycle_counts",
    "reconcile_sku_state_invariants",
]

"""Canonical Bunjang Head: single writer/reader, 1:1 invariant, 30-day archive & purge."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.entities import KST, kst_now, kst_now_iso

_REMOTE_ABSENT_ERROR_TAG = "REMOTE_ABSENT_ARCHIVED"
_DEFAULT_ARCHIVE_RETENTION_DAYS = 30

_LISTING_PRIORITY_ORDER: dict[str, int] = {
    "ACTIVE": 0,
    "SOLD_HERE": 1,
    "DELIST_QUEUED": 2,
    "DELISTED": 3,
    "RECONCILE_REQUIRED": 4,
    "RESERVED": 5,
    "DRAFT": 6,
}


def _safe_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return dict(raw)
    if not raw:
        return {}
    try:
        parsed = json.loads(str(raw))
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _is_remote_absent_payload(payload: dict[str, Any], error_detail: str = "") -> bool:
    return bool(
        payload.get("bunjang_remote_absent")
        or payload.get("remote_absent")
        or str(error_detail or "").strip().upper() == _REMOTE_ABSENT_ERROR_TAG
    )


def has_bunjang_sql(alias: str = "s") -> str:
    """Canonical SQL predicate for whether a SKU is currently live on Bunjang."""
    return f"""(
        EXISTS (
            SELECT 1 FROM channel_listings AS cl
            WHERE cl.sku_id = {alias}.sku_id
              AND LOWER(cl.channel_code) = 'bunjang'
              AND cl.listing_status = 'ACTIVE'
              AND COALESCE(json_extract(cl.channel_payload_json, '$.bunjang_remote_absent'), 0) = 0
              AND COALESCE(json_extract(cl.channel_payload_json, '$.bunjang_hidden'),
                           json_extract(cl.channel_payload_json, '$.hidden'), 0) = 0
        )
        OR EXISTS (
            SELECT 1 FROM channel_listings AS cl2
            WHERE cl2.sku_id = {alias}.sku_id
              AND LOWER(cl2.channel_code) = 'bunjang'
              AND COALESCE(cl2.remote_listing_id, '') != ''
              AND cl2.listing_status NOT IN ('DELISTED', 'DRAFT', 'SOLD_HERE')
              AND COALESCE(json_extract(cl2.channel_payload_json, '$.bunjang_remote_absent'), 0) = 0
        )
    )"""


def deduplicate_bunjang_listings(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
) -> dict[str, int]:
    """Enforce 1 canonical Bunjang row per (sku_id, account_id), removing stale DRAFT/ghost dups."""
    _ = now_iso
    dup_groups = conn.execute(
        """
        SELECT sku_id, COALESCE(account_id, 'default') AS acct, COUNT(*) AS cnt
        FROM channel_listings
        WHERE LOWER(channel_code) = 'bunjang'
        GROUP BY sku_id, COALESCE(account_id, 'default')
        HAVING COUNT(*) > 1;
        """
    ).fetchall()

    removed = 0
    for grp in dup_groups:
        rows = conn.execute(
            """
            SELECT listing_id, listing_status, remote_listing_id,
                   channel_payload_json, error_detail, last_synced_at, updated_at
            FROM channel_listings
            WHERE LOWER(channel_code) = 'bunjang'
              AND sku_id = ?
              AND COALESCE(account_id, 'default') = ?;
            """,
            (str(grp["sku_id"]), str(grp["acct"])),
        ).fetchall()
        if len(rows) <= 1:
            continue

        def _rank(row: sqlite3.Row) -> tuple[int, int, int, str, str, str]:
            status = str(row["listing_status"] or "DRAFT").upper()
            payload = _safe_json(row["channel_payload_json"])
            absent = 1 if _is_remote_absent_payload(payload, str(row["error_detail"] or "")) else 0
            has_rid = 0 if str(row["remote_listing_id"] or "").strip() else 1
            synced = str(row["last_synced_at"] or "")
            updated = str(row["updated_at"] or "")
            return (
                _LISTING_PRIORITY_ORDER.get(status, 9),
                absent,
                has_rid,
                "" if synced else "z",
                synced,
                updated,
            )

        # Sort best-first: lowest rank tuple on (status_prio, absent, has_rid),
        # then newest last_synced_at, newest updated_at, highest listing_id.
        ordered = sorted(
            rows,
            key=lambda r: (
                _rank(r)[0],
                _rank(r)[1],
                _rank(r)[2],
                0 if str(r["last_synced_at"] or "").strip() else 1,
            ),
        )
        # Among ties on the primary 4 keys, pick the newest last_synced_at / updated_at.
        best_prefix = (
            _rank(ordered[0])[0],
            _rank(ordered[0])[1],
            _rank(ordered[0])[2],
            0 if str(ordered[0]["last_synced_at"] or "").strip() else 1,
        )
        tied_best = [
            r
            for r in ordered
            if (
                _rank(r)[0],
                _rank(r)[1],
                _rank(r)[2],
                0 if str(r["last_synced_at"] or "").strip() else 1,
            )
            == best_prefix
        ]
        tied_best.sort(
            key=lambda r: (
                str(r["last_synced_at"] or ""),
                str(r["updated_at"] or ""),
                str(r["listing_id"] or ""),
            ),
            reverse=True,
        )
        keeper_id = str(tied_best[0]["listing_id"])

        for row in rows:
            lid = str(row["listing_id"])
            if lid == keeper_id:
                continue
            conn.execute("DELETE FROM channel_listings WHERE listing_id = ?;", (lid,))
            removed += 1

    return {"duplicate_groups": len(dup_groups), "removed_rows": removed}


def mark_remote_absent_listings(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    live_remote_pids: Iterable[str],
    recent_sold_pids: Iterable[str] = (),
    now_iso: str | None = None,
) -> dict[str, int]:
    """Archive Bunjang listings absent from a complete live scan so hidden count stays exact.

    Safety guard: does nothing if ``live_remote_pids`` is empty (partial/failed scan).
    """
    live_set = {str(pid).strip() for pid in live_remote_pids if str(pid).strip()}
    if not live_set:
        return {"archived_count": 0, "cleared_sku_attrs": 0}
    sold_set = {str(pid).strip() for pid in recent_sold_pids if str(pid).strip()}
    ts = now_iso or kst_now_iso()

    rows = conn.execute(
        """
        SELECT l.listing_id, l.sku_id, l.remote_listing_id, l.listing_status,
               l.channel_payload_json, l.error_detail, s.attributes_json
        FROM channel_listings AS l
        JOIN skus AS s ON s.sku_id = l.sku_id
        WHERE LOWER(l.channel_code) = 'bunjang'
          AND COALESCE(l.account_id, 'default') = ?
          AND l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE', 'RECONCILE_REQUIRED');
        """,
        (str(account_id or "default"),),
    ).fetchall()

    archived = 0
    cleared_skus = 0
    for row in rows:
        rid = str(row["remote_listing_id"] or "").strip()
        if rid and (rid in live_set or rid in sold_set):
            continue
        payload = _safe_json(row["channel_payload_json"])
        already_absent = _is_remote_absent_payload(payload, str(row["error_detail"] or ""))
        was_hidden = bool(payload.get("bunjang_hidden") or payload.get("hidden"))
        attrs = _safe_json(row["attributes_json"])
        sku_was_hidden = bool(attrs.get("bunjang_hidden"))
        if already_absent and not was_hidden and not sku_was_hidden:
            continue

        payload["bunjang_hidden"] = False
        payload["hidden"] = False
        payload["bunjang_remote_absent"] = True
        payload.setdefault("archived_at", ts)
        payload["bunjang_remote_absent_checked_at"] = ts

        cur_status = str(row["listing_status"] or "").upper()
        new_status = "RECONCILE_REQUIRED" if cur_status == "ACTIVE" else cur_status
        new_error_detail = (
            str(row["error_detail"] or "")
            if cur_status == "SOLD_HERE"
            else _REMOTE_ABSENT_ERROR_TAG
        )
        conn.execute(
            """
            UPDATE channel_listings
            SET listing_status = ?,
                channel_payload_json = ?,
                error_detail = ?,
                updated_at = ?
            WHERE listing_id = ?;
            """,
            (
                new_status,
                json.dumps(payload, ensure_ascii=False),
                new_error_detail,
                ts,
                str(row["listing_id"]),
            ),
        )
        archived += 1

        if sku_was_hidden or not attrs.get("bunjang_remote_absent"):
            # Only clear SKU bunjang_hidden if no other live hidden listing exists for this SKU.
            other_live_hidden = conn.execute(
                """
                SELECT 1 FROM channel_listings
                WHERE sku_id = ?
                  AND LOWER(channel_code) = 'bunjang'
                  AND listing_id != ?
                  AND COALESCE(remote_listing_id, '') != ''
                  AND COALESCE(json_extract(channel_payload_json, '$.bunjang_remote_absent'), 0) = 0
                  AND (
                      listing_status = 'DELISTED'
                      OR COALESCE(json_extract(channel_payload_json, '$.bunjang_hidden'),
                                  json_extract(channel_payload_json, '$.hidden'), 0) = 1
                  )
                LIMIT 1;
                """,
                (str(row["sku_id"]), str(row["listing_id"])),
            ).fetchone()
            if other_live_hidden is None:
                attrs["bunjang_hidden"] = False
                attrs["bunjang_remote_absent"] = True
                attrs.setdefault("bunjang_archived_at", ts)
                conn.execute(
                    "UPDATE skus SET attributes_json = ?, updated_at = ? WHERE sku_id = ?;",
                    (json.dumps(attrs, ensure_ascii=False), ts, str(row["sku_id"])),
                )
                cleared_skus += 1

    return {"archived_count": archived, "cleared_sku_attrs": cleared_skus}


def purge_expired_archived_bunjang_listings(
    conn: sqlite3.Connection,
    *,
    retention_days: int = _DEFAULT_ARCHIVE_RETENTION_DAYS,
    now: datetime | None = None,
) -> int:
    """Auto-purge non-SOLD archived/remote-absent Bunjang listings older than 30 days."""
    ref = now or kst_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=KST)
    else:
        ref = ref.astimezone(KST)
    cutoff = (ref - timedelta(days=max(1, int(retention_days)))).isoformat(timespec="seconds")

    cur = conn.execute(
        """
        DELETE FROM channel_listings
        WHERE LOWER(channel_code) = 'bunjang'
          AND listing_status != 'SOLD_HERE'
          AND sku_id NOT IN (SELECT sku_id FROM skus WHERE state = 'SOLD')
          AND (
              COALESCE(json_extract(channel_payload_json, '$.bunjang_remote_absent'), 0) = 1
              OR UPPER(COALESCE(error_detail, '')) = ?
          )
          AND COALESCE(
              NULLIF(json_extract(channel_payload_json, '$.archived_at'), ''),
              NULLIF(updated_at, ''),
              '9999-12-31'
          ) <= ?;
        """,
        (_REMOTE_ABSENT_ERROR_TAG, cutoff),
    )
    return int(cur.rowcount or 0)


def read_bunjang_head_metrics(conn: sqlite3.Connection) -> dict[str, Any]:
    """Single canonical Bunjang KPI aggregation (excludes remote-absent/deleted ghosts)."""
    row = conn.execute(
        """
        WITH listing_state AS (
            SELECT l.sku_id,
                   MAX(CASE WHEN COALESCE(l.remote_listing_id, '') != ''
                                 OR l.listing_status IN ('ACTIVE', 'DELISTED', 'SOLD_HERE')
                            THEN 1 ELSE 0 END) AS registered,
                   MAX(
                       CASE WHEN l.listing_status = 'ACTIVE'
                                 AND COALESCE(
                                     json_extract(
                                         l.channel_payload_json, '$.bunjang_remote_absent'
                                     ),
                                     0
                                 ) = 0
                                 AND COALESCE(
                                     json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                     json_extract(l.channel_payload_json, '$.hidden'),
                                     json_extract(s.attributes_json, '$.bunjang_hidden'),
                                     0
                                 ) = 0
                            THEN 1 ELSE 0 END
                   ) AS selling,
                   MAX(
                       CASE WHEN COALESCE(l.remote_listing_id, '') != ''
                                 AND COALESCE(
                                     json_extract(
                                         l.channel_payload_json, '$.bunjang_remote_absent'
                                     ),
                                     0
                                 ) = 0
                                 AND COALESCE(
                                     json_extract(s.attributes_json, '$.bunjang_deleted_after_3d'),
                                     0
                                 ) = 0
                                 AND UPPER(COALESCE(l.error_detail, '')) != 'REMOTE_ABSENT_ARCHIVED'
                                 AND (
                                     l.listing_status = 'DELISTED'
                                     OR COALESCE(
                                         json_extract(l.channel_payload_json, '$.bunjang_hidden'),
                                         json_extract(l.channel_payload_json, '$.hidden'),
                                         json_extract(s.attributes_json, '$.bunjang_hidden'),
                                         0
                                     ) = 1
                                 )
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
                                   AND ls.selling = 1 AND ls.hidden = 0
                              THEN s.base_list_price_krw ELSE 0 END), 0) AS inventory_value_krw,
            COALESCE(MAX(ls.last_synced_at), '') AS last_synced_at
        FROM skus AS s
        JOIN listing_state AS ls ON ls.sku_id = s.sku_id;
        """
    ).fetchone()
    if row is None:
        return {
            "active": 0,
            "hidden": 0,
            "sold": 0,
            "dirty": 0,
            "inventory_value_krw": 0,
            "last_synced_at": "",
        }
    return {
        "active": int(row["active_count"] or 0),
        "hidden": int(row["hidden_count"] or 0),
        "sold": int(row["sold_count"] or 0),
        "dirty": int(row["dirty_count"] or 0),
        "inventory_value_krw": int(row["inventory_value_krw"] or 0),
        "last_synced_at": str(row["last_synced_at"] or ""),
    }


def count_bunjang_duplicate_listings(conn: sqlite3.Connection) -> int:
    """Count (sku_id, account_id) pairs that have more than one Bunjang listing row."""
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt FROM (
            SELECT sku_id, COALESCE(account_id, 'default')
            FROM channel_listings
            WHERE LOWER(channel_code) = 'bunjang'
            GROUP BY sku_id, COALESCE(account_id, 'default')
            HAVING COUNT(*) > 1
        );
        """
    ).fetchone()
    return int(row["cnt"] or 0) if row is not None else 0


__all__ = [
    "count_bunjang_duplicate_listings",
    "deduplicate_bunjang_listings",
    "has_bunjang_sql",
    "mark_remote_absent_listings",
    "purge_expired_archived_bunjang_listings",
    "read_bunjang_head_metrics",
]

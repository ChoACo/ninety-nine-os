"""Canonical Naver Band Head: unified posts, live reservations, dedup, and 30-day purge."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from nnos.domain.entities import KST, kst_now, kst_now_iso
from nnos.domain.normalization import normalize_exact_match_title

_INACTIVE_BAND_POST_STATUSES = (
    "SOLD",
    "DELETED",
    "ENDED",
    "CANCELLED",
    "DISMISSED",
    "NOTICE",
    "SUPERSEDED",
)
_SAME_DAY_RE = re.compile(r"\[\s*당일\s*발송\s*\]", re.IGNORECASE)
_DEFAULT_ARCHIVE_RETENTION_DAYS = 30


def _norm_title(text: object) -> str:
    return normalize_exact_match_title(_SAME_DAY_RE.sub(" ", str(text or "")))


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


def has_band_ledger_sql(
    alias: str = "s",
    existing_tables: frozenset[str] | set[str] = frozenset(),
) -> str:
    if not {"cross_channel_links", "band_ledger_posts"}.issubset(existing_tables):
        return "0"
    inactive = ", ".join(f"'{s}'" for s in _INACTIVE_BAND_POST_STATUSES)
    return (
        f"EXISTS (SELECT 1 FROM cross_channel_links AS ccl "
        f"JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid "
        f"WHERE ccl.sku_id = {alias}.sku_id AND UPPER(ccl.channel_code) = 'BAND' "
        f"AND UPPER(COALESCE(bp.post_status, '')) NOT IN ({inactive}))"
    )


def has_band_sql(
    alias: str = "s",
    existing_tables: frozenset[str] | set[str] = frozenset(),
) -> str:
    """Canonical SQL predicate for whether a SKU is currently active/reserved on Naver Band."""
    return f"""(
        EXISTS (
            SELECT 1 FROM channel_listings AS clb
            WHERE clb.sku_id = {alias}.sku_id
              AND LOWER(clb.channel_code) = 'band'
              AND clb.listing_status IN ('ACTIVE', 'RESERVED')
        )
        OR {has_band_ledger_sql(alias, existing_tables)}
    )"""


def reconcile_live_reservations(
    conn: sqlite3.Connection,
    *,
    account_id: str,
    live_reserved_posts: Sequence[dict[str, Any]],
    now: datetime | None = None,
) -> dict[str, int]:
    """Reconcile DB RESERVED Band listings against live Band '예약된 게시글' list.

    - Still reserved on Band -> keep RESERVED, refresh last_synced_at.
    - Missing from Band reserved list + found in recent band_ledger_posts ->
      user published immediately ('즉시올리기') or scheduled publish completed:
      promote RESERVED -> ACTIVE (or remove duplicate RESERVED if ACTIVE row exists),
      and update band_rotation_state.
    - Missing from both Band reserved list and band_ledger_posts ->
      cancelled/deleted on Band: transition RESERVED -> DELISTED (CANCELLED_ON_BAND)
      with archived_at for 30-day retention, and reset band_rotation_state -> ELIGIBLE.
    """
    ref = now or kst_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=KST)
    else:
        ref = ref.astimezone(KST)
    now_iso = ref.isoformat(timespec="seconds")
    cutoff_72h = (ref - timedelta(hours=72)).isoformat(timespec="seconds")
    acct = str(account_id or "default").strip() or "default"

    live_norm_summaries: list[str] = []
    for item in live_reserved_posts:
        if not isinstance(item, dict):
            continue
        summary = str(item.get("summary") or item.get("title") or "").strip()
        norm = _norm_title(summary.splitlines()[0] if summary else "")
        if norm:
            live_norm_summaries.append(norm)
        full_norm = _norm_title(summary)
        if full_norm and full_norm != norm:
            live_norm_summaries.append(full_norm)

    db_reserved = conn.execute(
        """
        SELECT l.listing_id, l.sku_id, l.remote_listing_id, l.remote_url,
               l.channel_payload_json, COALESCE(s.title, '') AS sku_title
        FROM channel_listings AS l
        LEFT JOIN skus AS s ON s.sku_id = l.sku_id
        WHERE LOWER(l.channel_code) = 'band'
          AND COALESCE(l.account_id, 'default') = ?
          AND l.listing_status = 'RESERVED';
        """,
        (acct,),
    ).fetchall()

    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    recent_posts: list[sqlite3.Row] = []
    if "band_ledger_posts" in tables:
        recent_posts = conn.execute(
            """
            SELECT bp.band_pid, bp.post_url, bp.title, bp.post_status,
                   COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at) AS posted_at,
                   COALESCE(ccl.sku_id, '') AS linked_sku_id
            FROM band_ledger_posts AS bp
            LEFT JOIN cross_channel_links AS ccl
              ON ccl.remote_pid = bp.band_pid
             AND UPPER(ccl.channel_code) = 'BAND'
             AND ccl.match_status != 'UNLINKED'
            WHERE UPPER(COALESCE(bp.post_status, '')) IN (
                'ACTIVE', 'BIDDING', 'BID_CANDIDATE', 'SOLD'
            )
              AND (
                  COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at) >= ?
                  OR COALESCE(bp.updated_at, '') >= ?
              )
            ORDER BY COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at) DESC;
            """,
            (cutoff_72h, cutoff_72h),
        ).fetchall()

    posts_by_sku: dict[str, sqlite3.Row] = {}
    posts_by_norm_title: dict[str, sqlite3.Row] = {}
    for p in recent_posts:
        lsid = str(p["linked_sku_id"] or "").strip()
        if lsid and lsid not in posts_by_sku:
            posts_by_sku[lsid] = p
        nt = _norm_title(p["title"])
        if len(nt) >= 5 and nt not in posts_by_norm_title:
            posts_by_norm_title[nt] = p

    kept = 0
    promoted_published = 0
    deduped_existing = 0
    cancelled = 0

    for row in db_reserved:
        lid = str(row["listing_id"])
        sku_id = str(row["sku_id"] or "")
        sku_norm = _norm_title(row["sku_title"])
        payload = _safe_json(row["channel_payload_json"])

        still_live = False
        if live_norm_summaries and sku_norm:
            for live_norm in live_norm_summaries:
                if sku_norm in live_norm or live_norm in sku_norm:
                    still_live = True
                    break

        if still_live:
            payload["band_reserved_synced_at"] = now_iso
            conn.execute(
                """
                UPDATE channel_listings
                SET channel_payload_json = ?,
                    last_synced_at = ?,
                    updated_at = ?
                WHERE listing_id = ?;
                """,
                (json.dumps(payload, ensure_ascii=False), now_iso, now_iso, lid),
            )
            kept += 1
            continue

        matched_post = posts_by_sku.get(sku_id) or (
            posts_by_norm_title.get(sku_norm) if len(sku_norm) >= 5 else None
        )
        if matched_post is not None:
            band_pid = str(matched_post["band_pid"])
            post_url = str(matched_post["post_url"] or "")
            post_status = str(matched_post["post_status"] or "ACTIVE").upper()
            posted_at = str(matched_post["posted_at"] or now_iso)
            target_status = "SOLD_HERE" if post_status == "SOLD" else "ACTIVE"

            # Avoid duplicate channel_listings if an ACTIVE/SOLD_HERE row already exists.
            dup_existing = conn.execute(
                """
                SELECT listing_id FROM channel_listings
                WHERE sku_id = ?
                  AND LOWER(channel_code) = 'band'
                  AND listing_id != ?
                  AND (remote_listing_id = ? OR (remote_url != '' AND remote_url = ?))
                LIMIT 1;
                """,
                (sku_id, lid, band_pid, post_url),
            ).fetchone()
            if dup_existing is not None:
                conn.execute("DELETE FROM channel_listings WHERE listing_id = ?;", (lid,))
                deduped_existing += 1
            else:
                payload["band_pid"] = band_pid
                payload["band_post_status"] = post_status
                payload["band_posted_at"] = posted_at
                payload["promoted_from_reserved_at"] = now_iso
                conn.execute(
                    """
                    UPDATE channel_listings
                    SET listing_status = ?,
                        remote_listing_id = ?,
                        remote_url = ?,
                        channel_payload_json = ?,
                        published_at = COALESCE(NULLIF(published_at, ''), ?),
                        last_synced_at = ?,
                        error_detail = '',
                        updated_at = ?
                    WHERE listing_id = ?;
                    """,
                    (
                        target_status,
                        band_pid,
                        post_url,
                        json.dumps(payload, ensure_ascii=False),
                        posted_at,
                        now_iso,
                        now_iso,
                        lid,
                    ),
                )
                promoted_published += 1

            if "band_rotation_state" in tables and sku_id:
                cooldown_until = (ref + timedelta(days=3)).isoformat(timespec="seconds")
                conn.execute(
                    """
                    UPDATE band_rotation_state
                    SET rotation_status = 'ELIGIBLE',
                        exposure_count = CASE
                            WHEN exposure_count < 1 THEN 1 ELSE exposure_count END,
                        last_posted_at = ?,
                        cooldown_until_kst = COALESCE(cooldown_until_kst, ?),
                        updated_at = ?
                    WHERE sku_id = ? AND rotation_status = 'SCHEDULED';
                    """,
                    (posted_at, cooldown_until, now_iso, sku_id),
                )
        else:
            payload["archived_at"] = now_iso
            payload["band_reserved_synced_at"] = now_iso
            conn.execute(
                """
                UPDATE channel_listings
                SET listing_status = 'DELISTED',
                    channel_payload_json = ?,
                    error_detail = 'CANCELLED_ON_BAND',
                    delisted_at = COALESCE(NULLIF(delisted_at, ''), ?),
                    last_synced_at = ?,
                    updated_at = ?
                WHERE listing_id = ?;
                """,
                (json.dumps(payload, ensure_ascii=False), now_iso, now_iso, now_iso, lid),
            )
            if "band_rotation_state" in tables and sku_id:
                conn.execute(
                    """
                    UPDATE band_rotation_state
                    SET rotation_status = 'ELIGIBLE',
                        updated_at = ?
                    WHERE sku_id = ? AND rotation_status = 'SCHEDULED';
                    """,
                    (now_iso, sku_id),
                )
            cancelled += 1

    # Record live sync timestamp in sync_checkpoints if available.
    if "sync_checkpoints" in tables:
        conn.execute(
            """
            INSERT INTO sync_checkpoints (checkpoint_key, last_planned_for_date, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(checkpoint_key) DO UPDATE SET
                last_planned_for_date = excluded.last_planned_for_date,
                updated_at = excluded.updated_at;
            """,
            (f"band_reserved_sync:{acct}", f"live:{len(live_reserved_posts)}", now_iso),
        )

    return {
        "live_reserved_count": len(live_reserved_posts),
        "kept_reserved": kept,
        "promoted_published": promoted_published,
        "deduped_existing": deduped_existing,
        "cancelled_on_band": cancelled,
    }


def deduplicate_active_band_posts(
    conn: sqlite3.Connection,
    *,
    now_iso: str | None = None,
) -> dict[str, int]:
    """Keep only the latest ACTIVE Band post per SKU or exact normalized title.

    NEVER modifies SOLD posts. Older active duplicates are transitioned to SUPERSEDED
    (hidden from active counts, retained for 30 days for recovery, then auto-purged).
    """
    ts = now_iso or kst_now_iso()
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    if "band_ledger_posts" not in tables:
        return {"superseded_posts": 0, "superseded_listings": 0}

    superseded_pids: set[str] = set()

    # Pass 1: Same SKU linked to multiple ACTIVE/BIDDING/BID_CANDIDATE posts
    if "cross_channel_links" in tables:
        sku_rows = conn.execute(
            """
            SELECT ccl.sku_id, bp.band_pid,
                   COALESCE(NULLIF(bp.posted_at, ''), bp.updated_at) AS eff_ts
            FROM cross_channel_links AS ccl
            JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
            WHERE UPPER(ccl.channel_code) = 'BAND'
              AND ccl.match_status != 'UNLINKED'
              AND UPPER(COALESCE(bp.post_status, '')) IN ('ACTIVE', 'BIDDING', 'BID_CANDIDATE')
            ORDER BY ccl.sku_id ASC, eff_ts DESC, bp.band_pid DESC;
            """
        ).fetchall()
        seen_skus: set[str] = set()
        for row in sku_rows:
            sid = str(row["sku_id"] or "")
            pid = str(row["band_pid"] or "")
            if not sid or not pid:
                continue
            if sid in seen_skus:
                superseded_pids.add(pid)
            else:
                seen_skus.add(sid)

    # Pass 2: Same (account_id, normalized_title) duplicates among remaining ACTIVE posts
    active_rows = conn.execute(
        """
        SELECT band_pid, COALESCE(account_id, 'default') AS acct, title,
               COALESCE(NULLIF(posted_at, ''), updated_at) AS eff_ts
        FROM band_ledger_posts
        WHERE UPPER(COALESCE(post_status, '')) IN ('ACTIVE', 'BIDDING', 'BID_CANDIDATE')
        ORDER BY eff_ts DESC, band_pid DESC;
        """
    ).fetchall()
    seen_title_keys: set[tuple[str, str]] = set()
    for row in active_rows:
        pid = str(row["band_pid"] or "")
        if not pid or pid in superseded_pids:
            continue
        norm = _norm_title(row["title"])
        if len(norm) < 6:
            continue
        key = (str(row["acct"]), norm)
        if key in seen_title_keys:
            superseded_pids.add(pid)
        else:
            seen_title_keys.add(key)

    if not superseded_pids:
        return {"superseded_posts": 0, "superseded_listings": 0}

    placeholders = ",".join("?" for _ in superseded_pids)
    ordered_pids = sorted(superseded_pids)
    conn.execute(
        f"""
        UPDATE band_ledger_posts
        SET post_status = 'SUPERSEDED',
            updated_at = ?
        WHERE band_pid IN ({placeholders})
          AND UPPER(COALESCE(post_status, '')) != 'SOLD';
        """,
        (ts, *ordered_pids),
    )

    superseded_listings = 0
    if "channel_listings" in tables:
        cur_cl = conn.execute(
            f"""
            UPDATE channel_listings
            SET listing_status = 'DELISTED',
                error_detail = 'SUPERSEDED_BY_NEWER_POST',
                delisted_at = COALESCE(NULLIF(delisted_at, ''), ?),
                updated_at = ?
            WHERE LOWER(channel_code) = 'band'
              AND listing_status IN ('ACTIVE', 'RESERVED')
              AND remote_listing_id IN ({placeholders});
            """,
            (ts, ts, *ordered_pids),
        )
        superseded_listings = int(cur_cl.rowcount or 0)

    return {
        "superseded_posts": len(ordered_pids),
        "superseded_listings": superseded_listings,
    }


def purge_expired_archived_band_records(
    conn: sqlite3.Connection,
    *,
    retention_days: int = _DEFAULT_ARCHIVE_RETENTION_DAYS,
    now: datetime | None = None,
) -> dict[str, int]:
    """Auto-purge non-SOLD archived/superseded/deleted Band records older than 30 days."""
    ref = now or kst_now()
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=KST)
    else:
        ref = ref.astimezone(KST)
    cutoff = (ref - timedelta(days=max(1, int(retention_days)))).isoformat(timespec="seconds")

    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    purged_posts = 0
    purged_links = 0
    purged_listings = 0

    if "band_ledger_posts" in tables:
        old_rows = conn.execute(
            """
            SELECT band_pid
            FROM band_ledger_posts
            WHERE UPPER(COALESCE(post_status, '')) IN (
                'DELETED', 'SUPERSEDED', 'CANCELLED', 'ENDED'
            )
              AND COALESCE(NULLIF(updated_at, ''), NULLIF(posted_at, ''), '9999-12-31') <= ?;
            """,
            (cutoff,),
        ).fetchall()
        old_pids = [str(r["band_pid"]) for r in old_rows if str(r["band_pid"] or "")]
        if old_pids:
            ph = ",".join("?" for _ in old_pids)
            if "cross_channel_links" in tables:
                cur_l = conn.execute(
                    f"""
                    DELETE FROM cross_channel_links
                    WHERE UPPER(channel_code) = 'BAND'
                      AND remote_pid IN ({ph});
                    """,
                    tuple(old_pids),
                )
                purged_links = int(cur_l.rowcount or 0)
            cur_p = conn.execute(
                f"DELETE FROM band_ledger_posts WHERE band_pid IN ({ph});",
                tuple(old_pids),
            )
            purged_posts = int(cur_p.rowcount or 0)

    if "channel_listings" in tables:
        cur_cl = conn.execute(
            """
            DELETE FROM channel_listings
            WHERE LOWER(channel_code) = 'band'
              AND listing_status = 'DELISTED'
              AND sku_id NOT IN (SELECT sku_id FROM skus WHERE state = 'SOLD')
              AND COALESCE(
                  NULLIF(json_extract(channel_payload_json, '$.archived_at'), ''),
                  NULLIF(delisted_at, ''),
                  NULLIF(updated_at, ''),
                  '9999-12-31'
              ) <= ?;
            """,
            (cutoff,),
        )
        purged_listings = int(cur_cl.rowcount or 0)

    return {
        "purged_posts": purged_posts,
        "purged_links": purged_links,
        "purged_listings": purged_listings,
    }


def count_band_duplicate_active_posts(conn: sqlite3.Connection) -> int:
    """Count excess duplicate ACTIVE Band posts (excluding SOLD)."""
    tables = {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
    }
    if "band_ledger_posts" not in tables:
        return 0
    rows = conn.execute(
        """
        SELECT COALESCE(account_id, 'default') AS acct, title
        FROM band_ledger_posts
        WHERE UPPER(COALESCE(post_status, '')) IN ('ACTIVE', 'BIDDING', 'BID_CANDIDATE');
        """
    ).fetchall()
    counts: dict[tuple[str, str], int] = {}
    for r in rows:
        norm = _norm_title(r["title"])
        if len(norm) < 6:
            continue
        key = (str(r["acct"]), norm)
        counts[key] = counts.get(key, 0) + 1
    return sum(cnt - 1 for cnt in counts.values() if cnt > 1)


def read_band_head_metrics(
    conn: sqlite3.Connection,
    *,
    now: datetime | None = None,
    existing_tables: frozenset[str] | set[str] | None = None,
) -> dict[str, Any]:
    """Single canonical Band KPI aggregation."""
    tables = (
        existing_tables
        if existing_tables is not None
        else frozenset(
            str(r[0])
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        )
    )
    ref_now = now if now is not None else kst_now()
    captured_date = ref_now.date().isoformat()

    band_active = 0
    band_sold = 0
    band_last_synced = ""
    if {"band_ledger_posts", "cross_channel_links", "skus"}.issubset(tables):
        from nnos.ledger.mobile_band_repo import read_live_active_band_metrics

        try:
            band_active, _ = read_live_active_band_metrics(conn)
        except sqlite3.OperationalError:
            band_active = 0
        bd_row = conn.execute(
            """
            SELECT
                COALESCE(SUM(CASE WHEN UPPER(post_status) = 'SOLD'
                                       AND date(substr(
                                           COALESCE(NULLIF(posted_at, ''), updated_at), 1, 10
                                       )) >= date(?, 'start of month')
                                  THEN 1 ELSE 0 END), 0) AS sold_cnt,
                COALESCE(MAX(COALESCE(last_synced_at, updated_at, '')), '') AS last_synced
            FROM band_ledger_posts;
            """,
            (captured_date,),
        ).fetchone()
        if bd_row is not None:
            band_sold = int(bd_row["sold_cnt"] or 0)
            band_last_synced = str(bd_row["last_synced"] or "")

    band_reserved = 0
    if "channel_listings" in tables:
        res_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM channel_listings
            WHERE LOWER(channel_code) = 'band' AND listing_status = 'RESERVED';
            """
        ).fetchone()
        if res_row is not None:
            band_reserved = int(res_row["cnt"] or 0)

    band_reserved_synced_at = ""
    if "sync_checkpoints" in tables:
        try:
            cp_row = conn.execute(
                """
                SELECT COALESCE(MAX(updated_at), '') AS ts
                FROM sync_checkpoints
                WHERE checkpoint_key LIKE 'band_reserved_sync:%';
                """
            ).fetchone()
            if cp_row is not None:
                band_reserved_synced_at = str(cp_row["ts"] or "")
        except sqlite3.OperationalError:
            band_reserved_synced_at = ""

    return {
        "active": band_active,
        "reserved": band_reserved,
        "sold": band_sold,
        "last_synced_at": band_last_synced,
        "reserved_synced_at": band_reserved_synced_at,
    }


__all__ = [
    "count_band_duplicate_active_posts",
    "deduplicate_active_band_posts",
    "has_band_ledger_sql",
    "has_band_sql",
    "purge_expired_archived_band_records",
    "read_band_head_metrics",
    "reconcile_live_reservations",
]

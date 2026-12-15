"""Database query helpers for zero-leak Band SOLD guards and exposure history."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from datetime import datetime

from nnos.domain.band_rotation_planner import (
    inspect_band_listings_for_rotation,
    is_sku_marked_sold_in_attributes,
    parse_kst_datetime,
)
from nnos.domain.entities import Sku
from nnos.domain.enums import SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository

logger = logging.getLogger(__name__)


def load_sold_or_unavailable_sku_ids(
    db: LedgerDatabase,
    skus: Sequence[Sku] | None = None,
) -> set[str]:
    """Return every SKU id marked SOLD/unavailable in ANY ledger table or attribute."""
    sold_ids: set[str] = set()
    if skus is not None:
        for sku in skus:
            if sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                sold_ids.add(sku.sku_id)
            elif is_sku_marked_sold_in_attributes(sku.attributes):
                sold_ids.add(sku.sku_id)
    with db.read_connection() as conn:
        if skus is None:
            try:
                attr_rows = conn.execute(
                    "SELECT sku_id, attributes_json FROM skus "
                    "WHERE state NOT IN ('SOLD', 'LIQUIDATED') "
                    "AND attributes_json IS NOT NULL AND attributes_json != '{}';"
                ).fetchall()
                for row in attr_rows:
                    try:
                        attrs = json.loads(str(row["attributes_json"] or "{}"))
                    except Exception:
                        attrs = {}
                    if is_sku_marked_sold_in_attributes(attrs):
                        val = str(row["sku_id"] or "").strip()
                        if val:
                            sold_ids.add(val)
            except Exception as exc:
                logger.debug(
                    "Ignored %s in load_sold_or_unavailable_sku_ids: %s",
                    type(exc).__name__, exc,
                )
        for sql, params in (
            (
                "SELECT DISTINCT sku_id FROM skus WHERE state IN ('SOLD', 'LIQUIDATED');",
                (),
            ),
            (
                "SELECT DISTINCT sku_id FROM channel_listings "
                "WHERE listing_status IN ('SOLD_HERE', 'SOLD');",
                (),
            ),
            (
                "SELECT DISTINCT sku_id FROM band_rotation_state "
                "WHERE rotation_status = 'SOLD';",
                (),
            ),
        ):
            try:
                for row in conn.execute(sql, params).fetchall():
                    val = str(row["sku_id"] or "").strip()
                    if val:
                        sold_ids.add(val)
            except Exception as exc:
                logger.debug(
                    "Ignored %s in load_sold_or_unavailable_sku_ids: %s",
                    type(exc).__name__, exc,
                )
        # Standalone Band ledger (cross_channel_links + channel_listings joined by PID or URL)
        for ledger_sql in (
            """
            SELECT DISTINCT l.sku_id
            FROM cross_channel_links AS l
            JOIN band_ledger_posts AS bp
              ON l.channel_code = 'band'
             AND (
                 l.remote_pid = bp.band_pid
                 OR (
                     COALESCE(l.remote_url, '') != ''
                     AND RTRIM(l.remote_url, '/') = RTRIM(COALESCE(bp.post_url, ''), '/')
                 )
             )
            WHERE bp.post_status = 'SOLD'
              AND COALESCE(l.match_status, '') != 'UNLINKED'
              AND TRIM(COALESCE(l.sku_id, '')) != '';
            """,
            """
            SELECT DISTINCT cl.sku_id
            FROM channel_listings AS cl
            JOIN band_ledger_posts AS bp
              ON cl.channel_code = 'band'
             AND (
                 cl.remote_listing_id = bp.band_pid
                 OR (
                     COALESCE(cl.remote_url, '') != ''
                     AND RTRIM(cl.remote_url, '/') = RTRIM(COALESCE(bp.post_url, ''), '/')
                 )
             )
            WHERE bp.post_status = 'SOLD'
              AND TRIM(COALESCE(cl.sku_id, '')) != '';
            """,
        ):
            try:
                for row in conn.execute(ledger_sql).fetchall():
                    val = str(row["sku_id"] or "").strip()
                    if val:
                        sold_ids.add(val)
            except Exception as exc:
                logger.debug(
                    "Ignored %s in load_sold_or_unavailable_sku_ids: %s",
                    type(exc).__name__, exc,
                )
        # Historical band_market_posts matched sold records
        try:
            rows = conn.execute(
                """
                SELECT DISTINCT sku_id
                FROM band_market_posts
                WHERE is_sold = 1
                  AND sku_id IS NOT NULL
                  AND TRIM(sku_id) != '';
                """
            ).fetchall()
            for row in rows:
                val = str(row["sku_id"] or "").strip()
                if val:
                    sold_ids.add(val)
        except Exception as exc:
            logger.debug(
                "Ignored %s in load_sold_or_unavailable_sku_ids: %s",
                type(exc).__name__, exc,
            )
    return sold_ids


def load_band_ledger_exposure_history(
    db: LedgerDatabase,
) -> dict[str, tuple[int, datetime | None]]:
    """Aggregate real Band exposure count and latest posted_at per SKU."""
    history: dict[str, tuple[int, datetime | None]] = {}
    with db.read_connection() as conn:
        try:
            rows = conn.execute(
                """
                SELECT l.sku_id, COUNT(DISTINCT bp.band_pid) AS post_cnt,
                       MAX(bp.posted_at) AS latest_posted
                FROM cross_channel_links AS l
                JOIN band_ledger_posts AS bp
                  ON l.channel_code = 'band' AND l.remote_pid = bp.band_pid
                WHERE l.sku_id IS NOT NULL AND TRIM(l.sku_id) != ''
                  AND COALESCE(l.match_status, '') != 'UNLINKED'
                GROUP BY l.sku_id;
                """
            ).fetchall()
            for row in rows:
                sku_id = str(row["sku_id"] or "").strip()
                if not sku_id:
                    continue
                cnt = int(row["post_cnt"] or 0)
                latest_dt = parse_kst_datetime(row["latest_posted"])
                history[sku_id] = (cnt, latest_dt)
        except Exception as exc:
            logger.debug(
                "Ignored %s in load_band_ledger_exposure_history: %s",
                type(exc).__name__, exc,
            )
    return history


def load_active_future_band_reserved_sku_ids(
    db: LedgerDatabase,
    sku_ids: Sequence[str],
    *,
    now_kst: datetime,
) -> set[str]:
    """Return SKUs with an *active future* Band reservation (never blocks re-rotation)."""
    if not sku_ids:
        return set()
    listings_repo = ListingRepository(db)
    blocked: set[str] = set()
    for sku_id in dict.fromkeys(str(sid) for sid in sku_ids if sid):
        info = inspect_band_listings_for_rotation(
            listings_repo.list_for_sku(sku_id),
            now_kst=now_kst,
        )
        if info.has_active_future_reservation:
            blocked.add(sku_id)
    return blocked

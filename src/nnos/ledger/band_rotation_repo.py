"""Typed repository for Naver Band two-account, 14-day rotation state."""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from datetime import datetime
from typing import cast

from nnos.domain.entities import BandRotation, kst_now_iso
from nnos.domain.enums import BandRotationStatus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import BandRotationNotFoundError
from nnos.ledger.mappers import row_to_band_rotation
from nnos.ledger.time_utils import kst_iso

_TEXT_FIELDS: dict[str, str] = {
    "next_account_slot": "next_account_slot",
    "first_posted_at": "first_posted_at",
    "last_posted_at": "last_posted_at",
    "cooldown_until_kst": "cooldown_until_kst",
    "expires_at_kst": "expires_at_kst",
    "band_body_text": "band_body_text",
    "winning_bidder_name": "winning_bidder_name",
    "winning_comment_text": "winning_comment_text",
    "winning_post_url": "winning_post_url",
    "last_scanned_at": "last_scanned_at",
}
_NULLABLE_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "first_posted_at",
        "last_posted_at",
        "cooldown_until_kst",
        "expires_at_kst",
        "winning_bidder_name",
        "winning_comment_text",
        "winning_post_url",
        "last_scanned_at",
    }
)
_INT_FIELDS: dict[str, str] = {
    "exposure_count": "exposure_count",
    "highest_bid_krw": "highest_bid_krw",
}


class BandRotationRepository:
    """CRUD, rotation candidate selection, and expiry lookup for Band state."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def create_rotation(
        self,
        sku_id: str,
        *,
        rotation_status: BandRotationStatus = BandRotationStatus.ELIGIBLE,
        next_account_slot: str = "default",
        exposure_count: int = 0,
        first_posted_at: str | None = None,
        last_posted_at: str | None = None,
        cooldown_until_kst: str | None = None,
        expires_at_kst: str | None = None,
        band_body_text: str = "",
        highest_bid_krw: int | None = None,
        winning_bidder_name: str | None = None,
        winning_comment_text: str | None = None,
        winning_post_url: str | None = None,
        last_scanned_at: str | None = None,
    ) -> BandRotation:
        if isinstance(exposure_count, bool) or not isinstance(exposure_count, int):
            raise TypeError("exposure_count must be an integer")
        if exposure_count < 0:
            raise ValueError("exposure_count must be >= 0")
        if highest_bid_krw is not None:
            if isinstance(highest_bid_krw, bool) or not isinstance(highest_bid_krw, int):
                raise TypeError("highest_bid_krw must be an integer or None")
            if highest_bid_krw < 0:
                raise ValueError("highest_bid_krw must be >= 0")

        now_str = kst_now_iso()
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO band_rotation_state (
                    sku_id, rotation_status, next_account_slot, exposure_count,
                    first_posted_at, last_posted_at, cooldown_until_kst, expires_at_kst,
                    band_body_text, highest_bid_krw, winning_bidder_name,
                    winning_comment_text, winning_post_url, last_scanned_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    sku_id,
                    rotation_status.value,
                    next_account_slot,
                    exposure_count,
                    first_posted_at,
                    last_posted_at,
                    cooldown_until_kst,
                    expires_at_kst,
                    band_body_text,
                    highest_bid_krw,
                    winning_bidder_name,
                    winning_comment_text,
                    winning_post_url,
                    last_scanned_at,
                    now_str,
                ),
            )
            return row_to_band_rotation(self._fetch_row(conn, sku_id))

    def get_rotation(self, sku_id: str) -> BandRotation | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM band_rotation_state WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        return row_to_band_rotation(row) if row is not None else None

    def list_rotation_candidates(
        self,
        *,
        now: str | None = None,
        limit: int = 50,
    ) -> list[BandRotation]:
        """Return ELIGIBLE, unexpired, cooled-down rows in fair rotation order."""
        if limit <= 0:
            raise ValueError("limit must be > 0")
        now_str = kst_iso(now)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM band_rotation_state
                WHERE rotation_status = 'ELIGIBLE'
                  AND (cooldown_until_kst IS NULL OR cooldown_until_kst <= ?)
                  AND (expires_at_kst IS NULL OR expires_at_kst > ?)
                ORDER BY exposure_count ASC, last_posted_at ASC, sku_id ASC
                LIMIT ?;
                """,
                (now_str, now_str, limit),
            ).fetchall()
        return [row_to_band_rotation(row) for row in rows]

    def purge_stale_scheduled_rotations(self, now_kst: datetime | None = None) -> int:
        """Expire past RESERVED Band listings and reset ghost SCHEDULED rotations."""
        import json as _json
        from datetime import timedelta as _td

        from nnos.domain.band_rotation_planner import parse_kst_datetime
        from nnos.domain.entities import KST, kst_now

        current = now_kst or kst_now()
        if current.tzinfo is None:
            current = current.replace(tzinfo=KST)
        else:
            current = current.astimezone(KST)

        with self.db.write_transaction() as conn:
            # 1) Expire Band RESERVED listings whose scheduled_for_kst has already passed.
            res_rows = conn.execute(
                """
                SELECT listing_id, remote_listing_id, channel_payload_json, updated_at
                FROM channel_listings
                WHERE LOWER(channel_code) = 'band'
                  AND listing_status = 'RESERVED';
                """
            ).fetchall()
            for r in res_rows:
                try:
                    payload = _json.loads(str(r["channel_payload_json"] or "{}"))
                except (TypeError, ValueError):
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                scheduled_dt = parse_kst_datetime(payload.get("scheduled_for_kst"))
                updated_dt = parse_kst_datetime(r["updated_at"])
                has_remote = bool(str(r["remote_listing_id"] or "").strip())
                is_live_future = (
                    scheduled_dt > current
                    if scheduled_dt is not None
                    else bool(
                        has_remote
                        and updated_dt is not None
                        and (current - updated_dt) < _td(hours=18)
                    )
                )
                if not is_live_future:
                    new_status = "ACTIVE" if has_remote else "DELISTED"
                    conn.execute(
                        "UPDATE channel_listings SET listing_status = ?, updated_at = ? "
                        "WHERE listing_id = ?;",
                        (new_status, current.isoformat(), str(r["listing_id"])),
                    )

            # 2) Reset SCHEDULED rotation rows without any live RESERVED Band listing.
            cursor = conn.execute(
                """
                UPDATE band_rotation_state
                SET rotation_status = 'ELIGIBLE',
                    updated_at = ?
                WHERE rotation_status = 'SCHEDULED'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM channel_listings AS cl
                      WHERE cl.sku_id = band_rotation_state.sku_id
                        AND LOWER(cl.channel_code) = 'band'
                        AND cl.listing_status = 'RESERVED'
                  );
                """,
                (current.isoformat(),),
            )
            return int(cursor.rowcount or 0)

    def list_scheduled_rotations(self, *, limit: int = 200) -> list[BandRotation]:
        """Return Band rotations backed by an actual live RESERVED Band listing."""
        if limit <= 0:
            raise ValueError("limit must be > 0")
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT br.* FROM band_rotation_state AS br
                WHERE br.rotation_status = 'SCHEDULED'
                  AND EXISTS (
                      SELECT 1
                      FROM channel_listings AS cl
                      WHERE cl.sku_id = br.sku_id
                        AND LOWER(cl.channel_code) = 'band'
                        AND cl.listing_status = 'RESERVED'
                  )
                ORDER BY br.updated_at DESC, br.sku_id ASC
                LIMIT ?;
                """,
                (limit,),
            ).fetchall()
        return [row_to_band_rotation(row) for row in rows]

    def list_expiry_targets(
        self,
        *,
        now: str | None = None,
        limit: int | None = None,
    ) -> list[BandRotation]:
        """Return ELIGIBLE/SCHEDULED rotations whose 14-day deadline has passed."""
        if limit is not None and limit <= 0:
            raise ValueError("limit must be > 0")
        now_str = kst_iso(now)
        sql = """
            SELECT * FROM band_rotation_state
            WHERE rotation_status IN ('ELIGIBLE', 'SCHEDULED')
              AND expires_at_kst IS NOT NULL
              AND expires_at_kst <= ?
            ORDER BY expires_at_kst ASC, sku_id ASC
        """
        params: list[object] = [now_str]
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        sql += ";"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [row_to_band_rotation(row) for row in rows]

    def update_rotation(
        self, sku_id: str, *, now: str | None = None, **fields: object
    ) -> BandRotation:
        assignments, values = _build_assignments(fields)
        with self.db.write_transaction() as conn:
            current = row_to_band_rotation(self._fetch_row(conn, sku_id))
            if not assignments:
                return current
            now_str = kst_now_iso() if now is None else now
            columns_sql = ", ".join(f"{column} = ?" for column in assignments)
            conn.execute(
                f"""
                UPDATE band_rotation_state
                SET {columns_sql}, updated_at = ?
                WHERE sku_id = ?;
                """,
                (*values, now_str, sku_id),
            )
            return row_to_band_rotation(self._fetch_row(conn, sku_id))

    def record_highest_bid(
        self,
        sku_id: str,
        *,
        highest_bid_krw: int,
        winning_bidder_name: str | None = None,
        winning_comment_text: str | None = None,
        winning_post_url: str | None = None,
        now: str | None = None,
    ) -> BandRotation:
        """Record a new bid only when it beats the currently stored highest bid."""
        if isinstance(highest_bid_krw, bool) or not isinstance(highest_bid_krw, int):
            raise TypeError("highest_bid_krw must be an integer")
        if highest_bid_krw < 0:
            raise ValueError("highest_bid_krw must be >= 0")

        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            self._fetch_row(conn, sku_id)
            conn.execute(
                """
                UPDATE band_rotation_state
                SET highest_bid_krw = ?,
                    winning_bidder_name = COALESCE(?, winning_bidder_name),
                    winning_comment_text = COALESCE(?, winning_comment_text),
                    winning_post_url = COALESCE(?, winning_post_url),
                    updated_at = ?
                WHERE sku_id = ?
                  AND (highest_bid_krw IS NULL OR highest_bid_krw < ?);
                """,
                (
                    highest_bid_krw,
                    winning_bidder_name,
                    winning_comment_text,
                    winning_post_url,
                    now_str,
                    sku_id,
                    highest_bid_krw,
                ),
            )
            return row_to_band_rotation(self._fetch_row(conn, sku_id))

    def delete_rotation(self, sku_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM band_rotation_state WHERE sku_id = ?;", (sku_id,)
            )
            return cursor.rowcount == 1

    @staticmethod
    def _fetch_row(conn: sqlite3.Connection, sku_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM band_rotation_state WHERE sku_id = ?;", (sku_id,)
        ).fetchone()
        if row is None:
            raise BandRotationNotFoundError(f"Band rotation not found for SKU: {sku_id}")
        return cast(sqlite3.Row, row)


def _build_assignments(fields: Mapping[str, object]) -> tuple[list[str], list[object]]:
    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key == "rotation_status":
            assignments.append("rotation_status")
            values.append(BandRotationStatus(str(value)).value)
        elif key in _TEXT_FIELDS:
            if key in _NULLABLE_TEXT_FIELDS:
                if value is not None and not isinstance(value, str):
                    raise TypeError(f"{key} must be a string or None")
            elif not isinstance(value, str):
                raise TypeError(f"{key} must be a string")
            assignments.append(_TEXT_FIELDS[key])
            values.append(value)
        elif key in _INT_FIELDS:
            if key == "highest_bid_krw" and value is None:
                assignments.append(_INT_FIELDS[key])
                values.append(None)
                continue
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{key} must be an integer")
            if value < 0:
                raise ValueError(f"{key} must be >= 0")
            assignments.append(_INT_FIELDS[key])
            values.append(value)
        else:
            raise ValueError(f"Unsupported band rotation update field: {key}")
    return assignments, values

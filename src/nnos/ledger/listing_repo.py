"""Typed repository for per-channel ``channel_listings`` rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any, cast

from nnos.domain.entities import ChannelListing, generate_id, kst_now_iso
from nnos.domain.enums import (
    ACTIVE_LISTING_STATUSES,
    ChannelCode,
    ListingStatus,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import (
    InvalidListingTransitionError,
    ListingNotFoundError,
)
from nnos.ledger.mappers import row_to_listing

_SYNC_STATUSES: frozenset[ListingStatus] = frozenset(
    {
        ListingStatus.RESERVED,
        ListingStatus.ACTIVE,
        ListingStatus.DELIST_QUEUED,
        ListingStatus.RECONCILE_REQUIRED,
    }
)

_ALLOWED_TRANSITIONS: dict[ListingStatus, frozenset[ListingStatus]] = {
    ListingStatus.DRAFT: frozenset(
        {
            ListingStatus.DRAFT,
            ListingStatus.RESERVED,
            ListingStatus.ACTIVE,
            ListingStatus.DELISTED,
            ListingStatus.RECONCILE_REQUIRED,
        }
    ),
    ListingStatus.RESERVED: frozenset(
        {
            ListingStatus.RESERVED,
            ListingStatus.DRAFT,
            ListingStatus.ACTIVE,
            ListingStatus.DELIST_QUEUED,
            ListingStatus.DELISTED,
            ListingStatus.SOLD_HERE,
            ListingStatus.RECONCILE_REQUIRED,
        }
    ),
    ListingStatus.ACTIVE: frozenset(
        {
            ListingStatus.ACTIVE,
            ListingStatus.RESERVED,
            ListingStatus.DELIST_QUEUED,
            ListingStatus.DELISTED,
            ListingStatus.SOLD_HERE,
            ListingStatus.RECONCILE_REQUIRED,
        }
    ),
    ListingStatus.DELIST_QUEUED: frozenset(
        {
            ListingStatus.DELIST_QUEUED,
            ListingStatus.ACTIVE,
            ListingStatus.DELISTED,
            ListingStatus.RECONCILE_REQUIRED,
        }
    ),
    ListingStatus.DELISTED: frozenset(
        {
            ListingStatus.DELISTED,
            ListingStatus.DRAFT,
            ListingStatus.ACTIVE,
            ListingStatus.SOLD_HERE,
            ListingStatus.RECONCILE_REQUIRED,
        }
    ),
    ListingStatus.SOLD_HERE: frozenset(
        {ListingStatus.SOLD_HERE, ListingStatus.RECONCILE_REQUIRED}
    ),
    ListingStatus.RECONCILE_REQUIRED: frozenset(
        {
            ListingStatus.RECONCILE_REQUIRED,
            ListingStatus.DRAFT,
            ListingStatus.RESERVED,
            ListingStatus.ACTIVE,
            ListingStatus.DELIST_QUEUED,
            ListingStatus.DELISTED,
            ListingStatus.SOLD_HERE,
        }
    ),
}

_LISTING_TEXT_FIELDS: dict[str, str] = {
    "account_id": "account_id",
    "remote_listing_id": "remote_listing_id",
    "remote_url": "remote_url",
    "error_detail": "error_detail",
    "last_synced_at": "last_synced_at",
    "published_at": "published_at",
    "delisted_at": "delisted_at",
}
_NULLABLE_LISTING_TEXT_FIELDS: frozenset[str] = frozenset(
    {
        "remote_listing_id",
        "remote_url",
        "last_synced_at",
        "published_at",
        "delisted_at",
    }
)
_LISTING_ENUM_FIELDS: dict[str, str] = {
    "channel_code": "channel_code",
    "listing_status": "listing_status",
}
_LISTING_MONEY_FIELDS: dict[str, str] = {
    "listed_price_krw": "listed_price_krw",
}


class ListingRepository:
    """CRUD, active-listing lookup, and guarded status transitions."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def create_listing(
        self,
        *,
        sku_id: str,
        channel_code: ChannelCode,
        listed_price_krw: int,
        listing_status: ListingStatus = ListingStatus.DRAFT,
        account_id: str = "default",
        listing_id: str | None = None,
        remote_listing_id: str | None = None,
        remote_url: str | None = None,
        channel_payload: Mapping[str, Any] | None = None,
        last_synced_at: str | None = None,
        published_at: str | None = None,
        delisted_at: str | None = None,
        error_detail: str = "",
    ) -> ChannelListing:
        if isinstance(listed_price_krw, bool) or not isinstance(listed_price_krw, int):
            raise TypeError("listed_price_krw must be an integer")
        if listed_price_krw < 0:
            raise ValueError("listed_price_krw must be >= 0")

        assigned_id = listing_id or generate_id("lst")
        now_str = kst_now_iso()
        if published_at is None and listing_status in ACTIVE_LISTING_STATUSES:
            published_at = now_str

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id,
                    remote_listing_id, remote_url, listed_price_krw, listing_status,
                    channel_payload_json, last_synced_at, published_at, delisted_at,
                    error_detail, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    assigned_id,
                    sku_id,
                    channel_code.value,
                    account_id,
                    remote_listing_id,
                    remote_url,
                    listed_price_krw,
                    listing_status.value,
                    json.dumps(dict(channel_payload or {}), ensure_ascii=False, sort_keys=True),
                    last_synced_at,
                    published_at,
                    delisted_at,
                    error_detail,
                    now_str,
                ),
            )
            return row_to_listing(self._fetch_listing_row(conn, assigned_id))

    def get_listing(self, listing_id: str) -> ChannelListing | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM channel_listings WHERE listing_id = ?;", (listing_id,)
            ).fetchone()
        return row_to_listing(row) if row is not None else None

    def list_for_sku(self, sku_id: str) -> list[ChannelListing]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM channel_listings
                WHERE sku_id = ?
                ORDER BY channel_code ASC, account_id ASC, listing_id ASC;
                """,
                (sku_id,),
            ).fetchall()
        return [row_to_listing(row) for row in rows]

    def find_by_remote_listing(
        self,
        *,
        channel_code: ChannelCode,
        account_id: str,
        remote_listing_id: str,
    ) -> ChannelListing | None:
        """Resolve a marketplace signal to its ledger listing identity."""
        with self.db.read_connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM channel_listings
                WHERE channel_code = ? AND account_id = ? AND remote_listing_id = ?
                ORDER BY listing_id ASC
                LIMIT 1;
                """,
                (channel_code.value, account_id, remote_listing_id),
            ).fetchone()
        return row_to_listing(row) if row is not None else None

    def list_active_for_sku(self, sku_id: str) -> list[ChannelListing]:
        statuses = tuple(status.value for status in ACTIVE_LISTING_STATUSES)
        placeholders = ", ".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM channel_listings
                WHERE sku_id = ? AND listing_status IN ({placeholders})
                ORDER BY channel_code ASC, account_id ASC, listing_id ASC;
                """,
                (sku_id, *statuses),
            ).fetchall()
        return [row_to_listing(row) for row in rows]

    def list_sync_targets(
        self,
        *,
        channel_code: ChannelCode,
        account_id: str | None = None,
        statuses: frozenset[ListingStatus] | None = None,
    ) -> list[ChannelListing]:
        target_statuses = tuple(
            status.value for status in (statuses if statuses is not None else _SYNC_STATUSES)
        )
        placeholders = ", ".join("?" for _ in target_statuses)
        sql = f"""
            SELECT * FROM channel_listings
            WHERE channel_code = ? AND listing_status IN ({placeholders})
        """
        params: list[object] = [channel_code.value, *target_statuses]
        if account_id is not None:
            sql += " AND account_id = ?"
            params.append(account_id)
        sql += " ORDER BY account_id ASC, listing_id ASC;"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [row_to_listing(row) for row in rows]

    def update_listing(
        self, listing_id: str, *, now: str | None = None, **fields: object
    ) -> ChannelListing:
        """Patch listing columns; status changes should use ``transition_listing``."""
        assignments, values = _build_listing_assignments(fields)
        with self.db.write_transaction() as conn:
            current = row_to_listing(self._fetch_listing_row(conn, listing_id))
            if not assignments:
                return current
            now_str = kst_now_iso() if now is None else now
            columns_sql = ", ".join(f"{column} = ?" for column in assignments)
            conn.execute(
                f"""
                UPDATE channel_listings
                SET {columns_sql}, updated_at = ?
                WHERE listing_id = ?;
                """,
                (*values, now_str, listing_id),
            )
            return row_to_listing(self._fetch_listing_row(conn, listing_id))

    def transition_listing(
        self,
        listing_id: str,
        to_status: ListingStatus,
        *,
        expected_from: ListingStatus | None = None,
        remote_listing_id: str | None = None,
        remote_url: str | None = None,
        error_detail: str | None = None,
        now: str | None = None,
    ) -> ChannelListing:
        """Apply a guarded status transition with lifecycle timestamps."""
        with self.db.write_transaction() as conn:
            current = row_to_listing(self._fetch_listing_row(conn, listing_id))
            if expected_from is not None and current.listing_status != expected_from:
                raise InvalidListingTransitionError(
                    f"Listing {listing_id} is {current.listing_status.value}, "
                    f"expected {expected_from.value}"
                )
            allowed = _ALLOWED_TRANSITIONS[current.listing_status]
            if to_status not in allowed:
                raise InvalidListingTransitionError(
                    f"Illegal listing transition {current.listing_status.value} -> "
                    f"{to_status.value} for {listing_id}"
                )

            now_str = kst_now_iso() if now is None else now
            published_at = current.published_at
            if published_at is None and to_status in ACTIVE_LISTING_STATUSES:
                published_at = now_str
            delisted_at = current.delisted_at
            if to_status == ListingStatus.DELISTED:
                delisted_at = now_str
            resolved_error = current.error_detail if error_detail is None else error_detail

            conn.execute(
                """
                UPDATE channel_listings
                SET listing_status = ?,
                    remote_listing_id = COALESCE(?, remote_listing_id),
                    remote_url = COALESCE(?, remote_url),
                    published_at = ?,
                    delisted_at = ?,
                    error_detail = ?,
                    last_synced_at = ?,
                    updated_at = ?
                WHERE listing_id = ?;
                """,
                (
                    to_status.value,
                    remote_listing_id,
                    remote_url,
                    published_at,
                    delisted_at,
                    resolved_error,
                    now_str,
                    now_str,
                    listing_id,
                ),
            )
            return row_to_listing(self._fetch_listing_row(conn, listing_id))

    def delete_listing(self, listing_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM channel_listings WHERE listing_id = ?;", (listing_id,)
            )
            return cursor.rowcount == 1

    @staticmethod
    def _fetch_listing_row(conn: sqlite3.Connection, listing_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM channel_listings WHERE listing_id = ?;", (listing_id,)
        ).fetchone()
        if row is None:
            raise ListingNotFoundError(f"Listing not found: {listing_id}")
        return cast(sqlite3.Row, row)


def _build_listing_assignments(
    fields: Mapping[str, object],
) -> tuple[list[str], list[object]]:
    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key in _LISTING_TEXT_FIELDS:
            if key in _NULLABLE_LISTING_TEXT_FIELDS:
                if value is not None and not isinstance(value, str):
                    raise TypeError(f"{key} must be a string or None")
            elif not isinstance(value, str):
                raise TypeError(f"{key} must be a string")
            assignments.append(_LISTING_TEXT_FIELDS[key])
            values.append(value)
        elif key in _LISTING_ENUM_FIELDS:
            assignments.append(_LISTING_ENUM_FIELDS[key])
            values.append(str(value))
        elif key in _LISTING_MONEY_FIELDS:
            if isinstance(value, bool) or not isinstance(value, int):
                raise TypeError(f"{key} must be an integer")
            if value < 0:
                raise ValueError(f"{key} must be >= 0")
            assignments.append(_LISTING_MONEY_FIELDS[key])
            values.append(value)
        elif key == "channel_payload":
            if not isinstance(value, Mapping):
                raise TypeError("channel_payload must be a mapping")
            assignments.append("channel_payload_json")
            values.append(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
        else:
            raise ValueError(f"Unsupported listing update field: {key}")
    return assignments, values

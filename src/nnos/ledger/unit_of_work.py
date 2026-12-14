"""Atomic Unit of Work for SSOT SKU transitions and cross-channel locking.

Guarantees that SKU state changes, immutable Event Sourcing records, sibling
channel listing ``DELIST_QUEUED`` locks, and high-priority ``outbox_jobs``
entries are committed or rolled back as a single indivisible SQLite transaction.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Literal

from nnos.domain.entities import (
    PRIORITY_CROSS_CHANNEL_DELIST,
    PRIORITY_LIQUIDATE_DELIST,
    ChannelListing,
    CrossChannelLockResult,
    LiquidateTransitionCommand,
    OutboxJob,
    Sku,
    SkuEvent,
    SoldTransitionCommand,
    generate_id,
    kst_now_iso,
)
from nnos.domain.enums import (
    ACTIVE_LISTING_STATUSES,
    TERMINAL_SKU_STATES,
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    OutboxJobStatus,
    OutboxJobType,
    SkuState,
)
from nnos.domain.state_machine import (
    validate_sold_invariants,
    validate_transition,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import (
    InventoryAlreadyLockedError,
    OptimisticLockError,
    SkuNotFoundError,
)
from nnos.ledger.errors import LedgerError as LedgerError
from nnos.ledger.mappers import (
    row_to_event as _row_to_event,
)
from nnos.ledger.mappers import (
    row_to_listing as _row_to_listing,
)
from nnos.ledger.mappers import (
    row_to_outbox as _row_to_outbox,
)
from nnos.ledger.mappers import (
    row_to_sku as _row_to_sku,
)


@dataclass(frozen=True, slots=True)
class RestockFromSaleCommand:
    """Audited operator command to reverse a completed sale and restock it."""

    sku_id: str
    reason: Literal["NO_SHOW", "RETURN"]
    note: str = ""
    actor: str = "operator"


class LedgerUnitOfWork:
    """High-integrity transactional coordinator over ``LedgerDatabase``."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    @staticmethod
    def _append_event(
        conn: sqlite3.Connection,
        *,
        sku_id: str,
        from_state: SkuState | None,
        to_state: SkuState,
        event_type: str,
        actor: str,
        correlation_id: str,
        payload: dict[str, Any] | None = None,
        created_at: str | None = None,
    ) -> str:
        event_id = generate_id("evt")
        now_str = created_at or kst_now_iso()
        conn.execute(
            """
            INSERT INTO sku_events (
                event_id, sku_id, from_state, to_state,
                event_type, actor, correlation_id, payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                event_id,
                sku_id,
                from_state.value if from_state is not None else None,
                to_state.value,
                event_type,
                actor,
                correlation_id,
                json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
                now_str,
            ),
        )
        return event_id

    @staticmethod
    def _fetch_sku_or_raise(conn: sqlite3.Connection, sku_id: str) -> Sku:
        row = conn.execute("SELECT * FROM skus WHERE sku_id = ?;", (sku_id,)).fetchone()
        if row is None:
            raise SkuNotFoundError(f"SKU not found: {sku_id}")
        return _row_to_sku(row)

    def get_sku(self, sku_id: str) -> Sku:
        with self.db.read_connection() as conn:
            return self._fetch_sku_or_raise(conn, sku_id)

    def list_events(self, sku_id: str) -> list[SkuEvent]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM sku_events WHERE sku_id = ? ORDER BY event_seq ASC;",
                (sku_id,),
            ).fetchall()
        return [_row_to_event(row) for row in rows]

    def record_sku_media_change(
        self,
        sku_id: str,
        *,
        event_type: str,
        actor: str,
        payload: dict[str, Any],
    ) -> SkuEvent:
        """Append an immutable audit event for a media-only SKU operation."""
        correlation_id = generate_id("cor")
        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, sku_id)
            self._append_event(
                conn,
                sku_id=sku_id,
                from_state=current.state,
                to_state=current.state,
                event_type=event_type,
                actor=actor,
                correlation_id=correlation_id,
                payload=payload,
            )
            row = conn.execute(
                "SELECT * FROM sku_events WHERE correlation_id = ? "
                "AND sku_id = ? ORDER BY event_seq DESC LIMIT 1;",
                (correlation_id, sku_id),
            ).fetchone()
            assert row is not None
            return _row_to_event(row)

    def list_channel_listings(self, sku_id: str) -> list[ChannelListing]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM channel_listings WHERE sku_id = ? ORDER BY listing_id ASC;",
                (sku_id,),
            ).fetchall()
        return [_row_to_listing(row) for row in rows]

    def list_pending_outbox_jobs(self, *, sku_id: str | None = None) -> list[OutboxJob]:
        with self.db.read_connection() as conn:
            if sku_id is not None:
                rows = conn.execute(
                    """
                    SELECT * FROM outbox_jobs
                    WHERE status = 'PENDING' AND sku_id = ?
                    ORDER BY priority ASC, available_at ASC;
                    """,
                    (sku_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM outbox_jobs
                    WHERE status = 'PENDING'
                    ORDER BY priority ASC, available_at ASC;
                    """
                ).fetchall()
        return [_row_to_outbox(row) for row in rows]

    def register_sku(
        self,
        *,
        sku_code: str,
        content_uid: str,
        actor: str = "intake_worker",
        sku_id: str | None = None,
        title: str = "",
        brand: str = "",
        size: str = "Free",
        category: str = "기타",
        gender_target: GenderTarget = GenderTarget.MEN,
        sourcing_cost_krw: int = 0,
        base_list_price_krw: int = 0,
        band_list_price_krw: int = 0,
        correlation_id: str | None = None,
    ) -> Sku:
        """Create a new SOURCED SKU and record its genesis immutable event."""
        assigned_id = sku_id or generate_id("sku")
        corr_id = correlation_id or generate_id("cor")
        now_str = kst_now_iso()

        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO skus (
                    sku_id, sku_code, content_uid, state, lock_version,
                    title, brand, size, category, gender_target,
                    sourcing_cost_krw, base_list_price_krw, band_list_price_krw,
                    sourced_at, updated_at
                ) VALUES (?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    assigned_id,
                    sku_code,
                    content_uid,
                    SkuState.SOURCED.value,
                    title,
                    brand,
                    size,
                    category,
                    gender_target.value,
                    sourcing_cost_krw,
                    base_list_price_krw,
                    band_list_price_krw,
                    now_str,
                    now_str,
                ),
            )
            self._append_event(
                conn,
                sku_id=assigned_id,
                from_state=None,
                to_state=SkuState.SOURCED,
                event_type="SKU_SOURCED",
                actor=actor,
                correlation_id=corr_id,
                payload={
                    "sku_code": sku_code,
                    "content_uid": content_uid,
                    "sourcing_cost_krw": sourcing_cost_krw,
                },
                created_at=now_str,
            )
            return self._fetch_sku_or_raise(conn, assigned_id)

    def upsert_channel_listing(
        self,
        *,
        sku_id: str,
        channel_code: ChannelCode,
        listed_price_krw: int,
        listing_status: ListingStatus,
        account_id: str = "default",
        listing_id: str | None = None,
        remote_listing_id: str | None = None,
        remote_url: str | None = None,
        channel_payload: dict[str, Any] | None = None,
        actor: str = "channel_worker",
        correlation_id: str | None = None,
        now: str | None = None,
    ) -> ChannelListing:
        """Register or update a marketplace listing row within an atomic write scope."""
        assigned_listing_id = listing_id or generate_id("lst")
        corr_id = correlation_id or generate_id("cor")
        now_str = now or kst_now_iso()
        published_at = (
            now_str
            if listing_status in {ListingStatus.RESERVED, ListingStatus.ACTIVE}
            else None
        )

        with self.db.write_transaction() as conn:
            sku = self._fetch_sku_or_raise(conn, sku_id)
            if sku.state in TERMINAL_SKU_STATES:
                raise InventoryAlreadyLockedError(
                    f"Cannot create/activate listing for terminal SKU {sku_id} ({sku.state.value})"
                )
            conn.execute(
                """
                INSERT INTO channel_listings (
                    listing_id, sku_id, channel_code, account_id,
                    remote_listing_id, remote_url, listed_price_krw, listing_status,
                    channel_payload_json, published_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(listing_id) DO UPDATE SET
                    remote_listing_id = excluded.remote_listing_id,
                    remote_url = excluded.remote_url,
                    listed_price_krw = excluded.listed_price_krw,
                    listing_status = excluded.listing_status,
                    channel_payload_json = excluded.channel_payload_json,
                    published_at = COALESCE(channel_listings.published_at, excluded.published_at),
                    updated_at = excluded.updated_at;
                """,
                (
                    assigned_listing_id,
                    sku_id,
                    channel_code.value,
                    account_id,
                    remote_listing_id,
                    remote_url,
                    listed_price_krw,
                    listing_status.value,
                    json.dumps(channel_payload or {}, ensure_ascii=False, sort_keys=True),
                    published_at,
                    now_str,
                ),
            )
            self._append_event(
                conn,
                sku_id=sku_id,
                from_state=sku.state,
                to_state=sku.state,
                event_type="CHANNEL_LISTING_UPSERTED",
                actor=actor,
                correlation_id=corr_id,
                payload={
                    "listing_id": assigned_listing_id,
                    "channel_code": channel_code.value,
                    "account_id": account_id,
                    "listing_status": listing_status.value,
                    "listed_price_krw": listed_price_krw,
                    "remote_listing_id": remote_listing_id,
                },
                created_at=now_str,
            )
            row = conn.execute(
                "SELECT * FROM channel_listings WHERE listing_id = ?;",
                (assigned_listing_id,),
            ).fetchone()
            assert row is not None
            return _row_to_listing(row)

    def transition_sku_state(
        self,
        sku_id: str,
        to_state: SkuState,
        *,
        event_type: str,
        actor: str,
        correlation_id: str | None = None,
        payload: dict[str, Any] | None = None,
        expected_lock_version: int | None = None,
    ) -> Sku:
        """Advance a non-terminal SKU along the state graph with optimistic locking.

        Note: Terminal transitions to ``SOLD`` or ``LIQUIDATED`` with cross-channel
        delist side effects must use ``record_sold_and_lock_channels`` or
        ``liquidate_sku_and_delist_all`` respectively.
        """
        if to_state == SkuState.SOLD:
            raise ValueError(
                "Use record_sold_and_lock_channels() to transition a SKU to SOLD"
            )
        corr_id = correlation_id or generate_id("cor")
        now_str = kst_now_iso()

        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, sku_id)
            if current.state in TERMINAL_SKU_STATES:
                raise InventoryAlreadyLockedError(
                    f"SKU {sku_id} is already locked in terminal state {current.state.value}"
                )
            if expected_lock_version is not None and current.lock_version != expected_lock_version:
                raise OptimisticLockError(
                    f"Lock version mismatch for {sku_id}: "
                    f"expected {expected_lock_version}, actual {current.lock_version}"
                )

            validate_transition(current.state, to_state, sku_id=sku_id)

            first_listed_at = current.first_listed_at
            if first_listed_at is None and to_state in {SkuState.LISTED, SkuState.ROTATING}:
                first_listed_at = now_str
            liquidated_at = now_str if to_state == SkuState.LIQUIDATED else current.liquidated_at

            cursor = conn.execute(
                """
                UPDATE skus
                SET state = ?,
                    lock_version = lock_version + 1,
                    first_listed_at = ?,
                    liquidated_at = ?,
                    updated_at = ?
                WHERE sku_id = ? AND lock_version = ?;
                """,
                (
                    to_state.value,
                    first_listed_at,
                    liquidated_at,
                    now_str,
                    sku_id,
                    current.lock_version,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(f"Concurrent modification detected on {sku_id}")

            self._append_event(
                conn,
                sku_id=sku_id,
                from_state=current.state,
                to_state=to_state,
                event_type=event_type,
                actor=actor,
                correlation_id=corr_id,
                payload=payload,
                created_at=now_str,
            )
            return self._fetch_sku_or_raise(conn, sku_id)

    def restore_liquidated_sku(self, sku_id: str, *, actor: str) -> Sku:
        """Audited operator override that restores a liquidated SKU for studio reuse.

        SOLD remains immutable. This explicit recovery path deliberately does not
        widen the normal lifecycle graph and requires retained original media.
        """
        now_str = kst_now_iso()
        correlation_id = generate_id("cor")
        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, sku_id)
            if current.state != SkuState.LIQUIDATED:
                raise InventoryAlreadyLockedError(
                    f"SKU {sku_id} is not restorable from {current.state.value}"
                )
            media_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM sku_media
                    WHERE sku_id = ? AND media_role = 'ORIGINAL';
                    """,
                    (sku_id,),
                ).fetchone()[0]
            )
            if media_count == 0:
                raise ValueError(f"SKU {sku_id} has no retained original photos to restore")
            cursor = conn.execute(
                """
                UPDATE skus
                SET state = ?, liquidated_at = NULL,
                    lock_version = lock_version + 1, updated_at = ?
                WHERE sku_id = ? AND lock_version = ? AND state = ?;
                """,
                (
                    SkuState.PHOTOGRAPHED.value,
                    now_str,
                    sku_id,
                    current.lock_version,
                    SkuState.LIQUIDATED.value,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(f"Concurrent modification detected on {sku_id}")
            self._append_event(
                conn,
                sku_id=sku_id,
                from_state=SkuState.LIQUIDATED,
                to_state=SkuState.PHOTOGRAPHED,
                event_type="SKU_RESTORED_FROM_LIQUIDATED",
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "reason": "operator_restore_for_studio_reuse",
                    "photo_count": media_count,
                },
                created_at=now_str,
            )
            return self._fetch_sku_or_raise(conn, sku_id)

    def restock_from_sale(self, command: RestockFromSaleCommand) -> Sku:
        """Atomically reverse a SOLD outcome and make its listings reusable.

        This is intentionally separate from ``transition_sku_state``: it is the
        only supported escape from the SOLD terminal state and always writes a
        permanent sale-reversal event.
        """
        if command.reason not in {"NO_SHOW", "RETURN"}:
            raise ValueError("reason must be 'NO_SHOW' or 'RETURN'")
        now_str = kst_now_iso()
        correlation_id = generate_id("cor")
        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, command.sku_id)
            if current.state is not SkuState.SOLD:
                raise ValueError(
                    f"SKU {command.sku_id} must be SOLD to reverse a sale; "
                    f"current state is {current.state.value}"
                )

            listing_rows = conn.execute(
                "SELECT * FROM channel_listings WHERE sku_id = ? ORDER BY listing_id ASC;",
                (command.sku_id,),
            ).fetchall()
            has_bunjang_listing = any(
                str(row["channel_code"]) == ChannelCode.BUNJANG.value
                for row in listing_rows
            )
            has_band_sold_listing = any(
                str(row["channel_code"]) == ChannelCode.BAND.value
                and str(row["listing_status"]) == ListingStatus.SOLD_HERE.value
                for row in listing_rows
            )
            target_state = (
                SkuState.LISTED if has_bunjang_listing else SkuState.READY
            )
            validate_transition(
                current.state,
                target_state,
                sku_id=command.sku_id,
                allow_sale_recovery=True,
            )

            attributes = dict(current.attributes)
            prior_band_sale = attributes.get("band_sale")
            if isinstance(prior_band_sale, dict):
                prior_band_sale = dict(prior_band_sale)
                prior_band_sale.pop("confirmed", None)
                attributes["band_sale"] = prior_band_sale
            for key in (
                "double_sale_warning",
                "double_sale_warning_label",
                "double_sale_comment_count",
                "band_sold_confirmed",
                "band_sold",
                "sold_confirmed",
            ):
                attributes.pop(key, None)
            attributes["bunjang_hidden"] = has_bunjang_listing
            reversal = {
                "sold_channel": current.sold_channel.value
                if current.sold_channel is not None
                else None,
                "sold_price_krw": current.final_sold_price,
                "sold_reference_url": current.sold_reference_url,
                "sold_at": current.sold_at,
                "reason": command.reason,
                "note": command.note,
                "reversed_at": now_str,
            }
            attributes["last_sale_reversal"] = reversal

            cursor = conn.execute(
                """
                UPDATE skus
                SET state = ?, final_sold_price = NULL, sold_channel = NULL,
                    sold_account_id = NULL, sold_at = NULL, sold_reference_url = NULL,
                    attributes_json = ?, lock_version = lock_version + 1, updated_at = ?
                WHERE sku_id = ? AND lock_version = ? AND state = ?;
                """,
                (
                    target_state.value,
                    json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                    now_str,
                    command.sku_id,
                    current.lock_version,
                    SkuState.SOLD.value,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(
                    f"Concurrent sale reversal detected on {command.sku_id}"
                )

            for row in listing_rows:
                channel_code = str(row["channel_code"])
                current_status = str(row["listing_status"])
                if channel_code == ChannelCode.BUNJANG.value:
                    if current_status in {
                        ListingStatus.SOLD_HERE.value,
                        ListingStatus.DELIST_QUEUED.value,
                    }:
                        conn.execute(
                            """
                            UPDATE channel_listings
                            SET listing_status = ?, delisted_at = ?, updated_at = ?
                            WHERE listing_id = ?;
                            """,
                            (
                                ListingStatus.DELISTED.value,
                                now_str,
                                now_str,
                                str(row["listing_id"]),
                            ),
                        )
                    conn.execute(
                        """
                        UPDATE outbox_jobs
                        SET status = ?, last_error = ?, lease_expires_at = NULL,
                            locked_by = NULL, updated_at = ?
                        WHERE listing_id = ? AND job_type = ?
                          AND status IN (?, ?);
                        """,
                        (
                            OutboxJobStatus.DEAD.value,
                            "Cancelled by audited sale reversal.",
                            now_str,
                            str(row["listing_id"]),
                            OutboxJobType.DELIST.value,
                            OutboxJobStatus.PENDING.value,
                            OutboxJobStatus.FAILED.value,
                        ),
                    )
                    continue
                if (
                    channel_code != ChannelCode.BAND.value
                    or current_status != ListingStatus.SOLD_HERE.value
                ):
                    continue
                conn.execute(
                    """
                    UPDATE channel_listings
                    SET listing_status = ?, delisted_at = ?, updated_at = ?
                    WHERE listing_id = ? AND listing_status = ?;
                    """,
                    (
                        ListingStatus.DELISTED.value,
                        now_str,
                        now_str,
                        str(row["listing_id"]),
                        ListingStatus.SOLD_HERE.value,
                    ),
                )

            if has_band_sold_listing:
                conn.execute(
                    """
                    UPDATE band_rotation_state
                    SET rotation_status = ?, highest_bid_krw = NULL,
                        winning_bidder_name = NULL, winning_comment_text = NULL,
                        winning_post_url = NULL, updated_at = ?
                    WHERE sku_id = ?;
                    """,
                    (BandRotationStatus.ELIGIBLE.value, now_str, command.sku_id),
                )

            self._append_event(
                conn,
                sku_id=command.sku_id,
                from_state=SkuState.SOLD,
                to_state=target_state,
                event_type="SKU_SALE_REVERSED_RESTOCKED",
                actor=command.actor,
                correlation_id=correlation_id,
                payload=reversal,
                created_at=now_str,
            )
            return self._fetch_sku_or_raise(conn, command.sku_id)

    def record_sold_and_lock_channels(
        self,
        command: SoldTransitionCommand,
    ) -> CrossChannelLockResult:
        """Atomically mark SKU SOLD, record ``final_sold_price``, and queue sibling delists."""
        validated_channel = validate_sold_invariants(
            final_sold_price=command.final_sold_price,
            sold_channel=command.sold_channel,
            sku_id=command.sku_id,
        )
        corr_id = command.correlation_id or generate_id("cor")
        now_str = command.sold_at or kst_now_iso()

        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, command.sku_id)
            if current.state in TERMINAL_SKU_STATES:
                raise InventoryAlreadyLockedError(
                    f"SKU {command.sku_id} already locked as {current.state.value} "
                    f"(sold_channel={current.sold_channel}, lock_version={current.lock_version})"
                )

            validate_transition(current.state, SkuState.SOLD, sku_id=command.sku_id)

            cursor = conn.execute(
                """
                UPDATE skus
                SET state = ?,
                    lock_version = lock_version + 1,
                    final_sold_price = ?,
                    sold_channel = ?,
                    sold_account_id = ?,
                    sold_reference_url = ?,
                    sold_at = ?,
                    updated_at = ?
                WHERE sku_id = ? AND lock_version = ?;
                """,
                (
                    SkuState.SOLD.value,
                    command.final_sold_price,
                    validated_channel.value,
                    command.sold_account_id,
                    command.sold_reference_url,
                    now_str,
                    now_str,
                    command.sku_id,
                    current.lock_version,
                ),
            )
            if cursor.rowcount != 1:
                raise InventoryAlreadyLockedError(
                    f"Concurrent sale lock won before committing {command.sku_id}"
                )

            # Identify winning listing vs sibling active/reserved listings to delist.
            listing_rows = conn.execute(
                "SELECT * FROM channel_listings WHERE sku_id = ? ORDER BY listing_id ASC;",
                (command.sku_id,),
            ).fetchall()

            winning_id = command.winning_listing_id
            if winning_id is None:
                for row in listing_rows:
                    if (
                        str(row["channel_code"]) == validated_channel.value
                        and str(row["account_id"]) == command.sold_account_id
                        and str(row["listing_status"])
                        in {s.value for s in ACTIVE_LISTING_STATUSES}
                    ):
                        winning_id = str(row["listing_id"])
                        break

            delist_listing_ids: list[str] = []
            enqueued_job_ids: list[str] = []

            for row in listing_rows:
                lid = str(row["listing_id"])
                status = ListingStatus(str(row["listing_status"]))
                if lid == winning_id:
                    conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = ?, last_synced_at = ?, updated_at = ?
                        WHERE listing_id = ?;
                        """,
                        (ListingStatus.SOLD_HERE.value, now_str, now_str, lid),
                    )
                    continue

                # A BAND sale is itself the durable transaction record.  Keep all
                # BAND posts visible; only sibling marketplace listings are removed.
                if (
                    validated_channel == ChannelCode.BAND
                    and str(row["channel_code"]) == ChannelCode.BAND.value
                ):
                    continue

                if status in ACTIVE_LISTING_STATUSES:
                    conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = ?, updated_at = ?
                        WHERE listing_id = ?;
                        """,
                        (ListingStatus.DELIST_QUEUED.value, now_str, lid),
                    )
                    delist_listing_ids.append(lid)

                    idem_key = f"delist:{command.sku_id}:{lid}"
                    job_id = generate_id("job")
                    job_payload = {
                        "reason": f"SOLD_ON_{validated_channel.value.upper()}",
                        "sold_channel": validated_channel.value,
                        "sold_account_id": command.sold_account_id,
                        "final_sold_price": command.final_sold_price,
                        "remote_listing_id": row["remote_listing_id"],
                        "remote_url": row["remote_url"],
                        "correlation_id": corr_id,
                    }
                    ins = conn.execute(
                        """
                        INSERT OR IGNORE INTO outbox_jobs (
                            job_id, idempotency_key, job_type, priority,
                            sku_id, listing_id, channel_code, account_id,
                            payload_json, status, available_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            job_id,
                            idem_key,
                            OutboxJobType.DELIST.value,
                            PRIORITY_CROSS_CHANNEL_DELIST,
                            command.sku_id,
                            lid,
                            str(row["channel_code"]),
                            str(row["account_id"]),
                            json.dumps(job_payload, ensure_ascii=False, sort_keys=True),
                            OutboxJobStatus.PENDING.value,
                            now_str,
                            now_str,
                            now_str,
                        ),
                    )
                    if ins.rowcount == 1:
                        enqueued_job_ids.append(job_id)

            # Synchronize band_rotation_state if tracked on Naver Band.
            conn.execute(
                """
                UPDATE band_rotation_state
                SET rotation_status = ?,
                    highest_bid_krw = COALESCE(?, highest_bid_krw),
                    winning_bidder_name = CASE WHEN ? != '' THEN ? ELSE winning_bidder_name END,
                    winning_comment_text = CASE WHEN ? != '' THEN ? ELSE winning_comment_text END,
                    winning_post_url = COALESCE(?, winning_post_url),
                    updated_at = ?
                WHERE sku_id = ?;
                """,
                (
                    BandRotationStatus.SOLD.value,
                    command.final_sold_price if validated_channel == ChannelCode.BAND else None,
                    command.winning_bidder_name,
                    command.winning_bidder_name,
                    command.winning_comment_text,
                    command.winning_comment_text,
                    command.sold_reference_url if validated_channel == ChannelCode.BAND else None,
                    now_str,
                    command.sku_id,
                ),
            )

            self._append_event(
                conn,
                sku_id=command.sku_id,
                from_state=current.state,
                to_state=SkuState.SOLD,
                event_type="SKU_SOLD",
                actor=command.actor,
                correlation_id=corr_id,
                payload={
                    "sold_channel": validated_channel.value,
                    "sold_account_id": command.sold_account_id,
                    "final_sold_price": command.final_sold_price,
                    "price_source": command.price_source,
                    "winning_listing_id": winning_id,
                    "winning_bidder_name": command.winning_bidder_name,
                    "winning_comment_text": command.winning_comment_text,
                    "sold_reference_url": command.sold_reference_url,
                },
                created_at=now_str,
            )

            if delist_listing_ids:
                self._append_event(
                    conn,
                    sku_id=command.sku_id,
                    from_state=SkuState.SOLD,
                    to_state=SkuState.SOLD,
                    event_type="CROSS_CHANNEL_DELIST_QUEUED",
                    actor=command.actor,
                    correlation_id=corr_id,
                    payload={
                        "delist_queued_listing_ids": delist_listing_ids,
                        "enqueued_outbox_job_ids": enqueued_job_ids,
                    },
                    created_at=now_str,
                )

            updated_sku = self._fetch_sku_or_raise(conn, command.sku_id)
            return CrossChannelLockResult(
                sku=updated_sku,
                correlation_id=corr_id,
                delist_queued_listing_ids=tuple(delist_listing_ids),
                enqueued_outbox_job_ids=tuple(enqueued_job_ids),
            )

    def correct_sold_price(
        self,
        sku_id: str,
        final_sold_price_krw: int,
        *,
        actor: str = "manual_sale_correction",
    ) -> Sku:
        """Audit a post-sale negotiated-price correction without re-opening inventory."""
        if (
            isinstance(final_sold_price_krw, bool)
            or not isinstance(final_sold_price_krw, int)
            or final_sold_price_krw <= 0
        ):
            raise ValueError("final_sold_price_krw must be a positive integer")
        now_str = kst_now_iso()
        correlation_id = generate_id("cor")
        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, sku_id)
            if current.state != SkuState.SOLD:
                raise InventoryAlreadyLockedError(
                    f"SKU {sku_id} is not SOLD; sale price correction is not applicable"
                )
            previous_price = current.final_sold_price
            cursor = conn.execute(
                """
                UPDATE skus
                SET final_sold_price = ?, lock_version = lock_version + 1, updated_at = ?
                WHERE sku_id = ? AND lock_version = ? AND state = ?;
                """,
                (
                    final_sold_price_krw,
                    now_str,
                    sku_id,
                    current.lock_version,
                    SkuState.SOLD.value,
                ),
            )
            if cursor.rowcount != 1:
                raise OptimisticLockError(f"Concurrent sale correction detected on {sku_id}")
            self._append_event(
                conn,
                sku_id=sku_id,
                from_state=SkuState.SOLD,
                to_state=SkuState.SOLD,
                event_type="SKU_SOLD_PRICE_CORRECTED",
                actor=actor,
                correlation_id=correlation_id,
                payload={
                    "previous_final_sold_price_krw": previous_price,
                    "final_sold_price_krw": final_sold_price_krw,
                    "reason": "manual_sale_outcome_update",
                },
                created_at=now_str,
            )
            return self._fetch_sku_or_raise(conn, sku_id)

    def delete_or_liquidate_sku(
        self,
        sku_id: str,
        *,
        actor: str,
        reason: str,
    ) -> Literal["deleted", "liquidated"]:
        """Remove an unpublished draft or audibly liquidate retained inventory."""
        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, sku_id)
            if current.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                raise InventoryAlreadyLockedError(
                    f"SKU {sku_id} cannot be deleted from {current.state.value}"
                )
            listing_count = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM channel_listings
                    WHERE sku_id = ?
                      AND NOT (
                        listing_status = 'DRAFT'
                        AND (remote_listing_id IS NULL OR remote_listing_id = '')
                      );
                    """,
                    (sku_id,),
                ).fetchone()[0]
            )
            if current.state in {
                SkuState.SOURCED,
                SkuState.PHOTOGRAPHED,
                SkuState.ANALYZED,
            } and listing_count == 0:
                conn.execute(
                    """
                    DELETE FROM channel_listings
                    WHERE sku_id = ?
                      AND listing_status = 'DRAFT'
                      AND (remote_listing_id IS NULL OR remote_listing_id = '');
                    """,
                    (sku_id,),
                )
                from nnos.ledger.sku_repo import SkuRepository

                if SkuRepository(self.db).purge_unlisted_sku(sku_id):
                    return "deleted"
                raise SkuNotFoundError(f"SKU not found: {sku_id}")

            self.liquidate_sku_and_delist_all(
                LiquidateTransitionCommand(
                    sku_id=sku_id,
                    actor=actor,
                    reason=reason,
                )
            )
            return "liquidated"

    def liquidate_sku_and_delist_all(
        self,
        command: LiquidateTransitionCommand,
    ) -> CrossChannelLockResult:
        """Atomically mark an expired SKU LIQUIDATED and queue delist across all channels."""
        corr_id = command.correlation_id or generate_id("cor")
        now_str = command.liquidated_at or kst_now_iso()

        with self.db.write_transaction() as conn:
            current = self._fetch_sku_or_raise(conn, command.sku_id)
            if current.state in TERMINAL_SKU_STATES:
                raise InventoryAlreadyLockedError(
                    f"SKU {command.sku_id} already locked as {current.state.value}"
                )

            validate_transition(current.state, SkuState.LIQUIDATED, sku_id=command.sku_id)

            cursor = conn.execute(
                """
                UPDATE skus
                SET state = ?,
                    lock_version = lock_version + 1,
                    liquidated_at = ?,
                    updated_at = ?
                WHERE sku_id = ? AND lock_version = ?;
                """,
                (
                    SkuState.LIQUIDATED.value,
                    now_str,
                    now_str,
                    command.sku_id,
                    current.lock_version,
                ),
            )
            if cursor.rowcount != 1:
                raise InventoryAlreadyLockedError(
                    f"Concurrent state lock won before liquidating {command.sku_id}"
                )

            listing_rows = conn.execute(
                "SELECT * FROM channel_listings WHERE sku_id = ? ORDER BY listing_id ASC;",
                (command.sku_id,),
            ).fetchall()

            delist_listing_ids: list[str] = []
            enqueued_job_ids: list[str] = []

            for row in listing_rows:
                lid = str(row["listing_id"])
                status = ListingStatus(str(row["listing_status"]))
                if status in ACTIVE_LISTING_STATUSES:
                    conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = ?, updated_at = ?
                        WHERE listing_id = ?;
                        """,
                        (ListingStatus.DELIST_QUEUED.value, now_str, lid),
                    )
                    delist_listing_ids.append(lid)

                    idem_key = f"liquidate_delist:{command.sku_id}:{lid}"
                    job_id = generate_id("job")
                    ins = conn.execute(
                        """
                        INSERT OR IGNORE INTO outbox_jobs (
                            job_id, idempotency_key, job_type, priority,
                            sku_id, listing_id, channel_code, account_id,
                            payload_json, status, available_at, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                        """,
                        (
                            job_id,
                            idem_key,
                            OutboxJobType.LIQUIDATE_DELIST.value,
                            PRIORITY_LIQUIDATE_DELIST,
                            command.sku_id,
                            lid,
                            str(row["channel_code"]),
                            str(row["account_id"]),
                            json.dumps(
                                {
                                    "reason": command.reason,
                                    "remote_listing_id": row["remote_listing_id"],
                                    "remote_url": row["remote_url"],
                                    "correlation_id": corr_id,
                                },
                                ensure_ascii=False,
                                sort_keys=True,
                            ),
                            OutboxJobStatus.PENDING.value,
                            now_str,
                            now_str,
                            now_str,
                        ),
                    )
                    if ins.rowcount == 1:
                        enqueued_job_ids.append(job_id)

            conn.execute(
                """
                UPDATE band_rotation_state
                SET rotation_status = ?, updated_at = ?
                WHERE sku_id = ?;
                """,
                (BandRotationStatus.EXPIRED_14D.value, now_str, command.sku_id),
            )

            self._append_event(
                conn,
                sku_id=command.sku_id,
                from_state=current.state,
                to_state=SkuState.LIQUIDATED,
                event_type="SKU_LIQUIDATED",
                actor=command.actor,
                correlation_id=corr_id,
                payload={
                    "reason": command.reason,
                    "delist_queued_listing_ids": delist_listing_ids,
                    "enqueued_outbox_job_ids": enqueued_job_ids,
                },
                created_at=now_str,
            )

            updated_sku = self._fetch_sku_or_raise(conn, command.sku_id)
            return CrossChannelLockResult(
                sku=updated_sku,
                correlation_id=corr_id,
                delist_queued_listing_ids=tuple(delist_listing_ids),
                enqueued_outbox_job_ids=tuple(enqueued_job_ids),
            )

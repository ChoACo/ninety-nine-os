"""Manual, fail-closed reconciliation for cross-channel double-sale risk."""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Literal

from nnos.domain.entities import generate_id, kst_now_iso
from nnos.domain.enums import BandRotationStatus, ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork, RestockFromSaleCommand


class BunjangSoldBandAction(StrEnum):
    """Outcome for a Bunjang sale checked against Naver BAND exposure."""

    CANCELLED_QUEUE = "CANCELLED_QUEUE"
    DELETED_ZERO_COMMENT_POST = "DELETED_ZERO_COMMENT_POST"
    FLAGGED_DOUBLE_SALE_WARNING = "FLAGGED_DOUBLE_SALE_WARNING"
    NO_BAND_EXPOSURE = "NO_BAND_EXPOSURE"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class CrossChannelActionItem:
    """Reconciliation outcome and counts for one SKU."""

    sku_id: str
    action: BunjangSoldBandAction
    cancelled_job_count: int = 0
    removed_listing_count: int = 0
    cancelled_rotation_count: int = 0
    deleted_post_count: int = 0
    comment_count: int | None = None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class CrossChannelReconcileSummary:
    """Immutable summary of a manual cross-channel reconciliation run."""

    items: tuple[CrossChannelActionItem, ...]

    @property
    def action_items(self) -> tuple[CrossChannelActionItem, ...]:
        """Compatibility-friendly descriptive alias for ``items``."""
        return self.items

    @property
    def cancelled_queue_count(self) -> int:
        return sum(
            item.cancelled_job_count
            + item.removed_listing_count
            + item.cancelled_rotation_count
            for item in self.items
        )

    @property
    def deleted_zero_comment_post_count(self) -> int:
        return sum(item.deleted_post_count for item in self.items)

    @property
    def flagged_double_sale_warning_count(self) -> int:
        return sum(
            item.action is BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING
            for item in self.items
        )

    @property
    def no_band_exposure_count(self) -> int:
        return sum(item.action is BunjangSoldBandAction.NO_BAND_EXPOSURE for item in self.items)

    @property
    def failed_count(self) -> int:
        return sum(item.action is BunjangSoldBandAction.FAILED for item in self.items)

    def as_result_dict(self) -> dict[str, Any]:
        """Return a HUD-friendly result while preserving explicit action data."""
        return {
            "cancelled_queue_count": self.cancelled_queue_count,
            "deleted_zero_comment_post_count": self.deleted_zero_comment_post_count,
            "flagged_double_sale_warning_count": self.flagged_double_sale_warning_count,
            "no_band_exposure_count": self.no_band_exposure_count,
            "failed_count": self.failed_count,
            "changed_sku_ids": [
                item.sku_id
                for item in self.items
                if item.action is not BunjangSoldBandAction.NO_BAND_EXPOSURE
            ],
            "failed": [
                {"sku_id": item.sku_id, "error": item.detail}
                for item in self.items
                if item.action is BunjangSoldBandAction.FAILED
            ],
            "items": self.items,
        }


@dataclass(frozen=True, slots=True)
class SaleRecoveryItem:
    """Outcome for one SKU during a no-show/return recovery run."""

    sku_id: str
    recovered: bool
    has_bunjang_listing: bool = False
    band_relisting_ready: bool = False
    bunjang_unhidden: bool = False
    error: str = ""


@dataclass(frozen=True, slots=True)
class SaleRecoverySummary:
    """Immutable recovery counts and per-SKU diagnostics for HUD callers."""

    items: tuple[SaleRecoveryItem, ...]
    unhide_failed_sku_ids: tuple[str, ...] = ()

    @property
    def recovered_count(self) -> int:
        return sum(item.recovered for item in self.items)

    @property
    def bunjang_unhidden_count(self) -> int:
        return sum(item.bunjang_unhidden for item in self.items)

    @property
    def band_relisting_ready_count(self) -> int:
        return sum(item.band_relisting_ready for item in self.items)

    @property
    def failed_count(self) -> int:
        return sum(not item.recovered for item in self.items)

    @property
    def changed_sku_ids(self) -> tuple[str, ...]:
        return tuple(item.sku_id for item in self.items if item.recovered)

    def as_result_dict(self) -> dict[str, Any]:
        return {
            "recovered_count": self.recovered_count,
            "bunjang_unhidden_count": self.bunjang_unhidden_count,
            "band_relisting_ready_count": self.band_relisting_ready_count,
            "failed_count": self.failed_count,
            "unhide_failed_count": len(self.unhide_failed_sku_ids),
            "unhide_failed_sku_ids": list(self.unhide_failed_sku_ids),
            "changed_sku_ids": list(self.changed_sku_ids),
            "failed": [
                {"sku_id": item.sku_id, "error": item.error}
                for item in self.items
                if not item.recovered
            ],
            "items": self.items,
        }


class CrossChannelReconcileService:
    """Apply the manual, three-stage Bunjang-sold-to-BAND safety policy."""

    def __init__(
        self,
        db: LedgerDatabase,
        uow: LedgerUnitOfWork | None = None,
    ) -> None:
        self.db = db
        self.uow = uow or LedgerUnitOfWork(db)

    def reconcile_bunjang_sold_against_band(
        self,
        sku_ids: Sequence[str] | None = None,
        *,
        delete_band_post: Callable[[str], bool] | None = None,
        comment_count_lookup: Mapping[str, int | None] | None = None,
    ) -> CrossChannelReconcileSummary:
        """Cancel queued BAND exposure or fail closed for already-published posts.

        Comment counts may be keyed by listing ID, remote URL, remote post ID, or
        SKU ID. When no value is supplied, the stored BAND scan count is used.
        A missing/unknown count is always treated as unsafe to delete.
        """
        targets = self._target_sku_ids(sku_ids)
        items: list[CrossChannelActionItem] = []
        for sku_id in targets:
            try:
                item = self._reconcile_one(
                    sku_id,
                    delete_band_post=delete_band_post,
                    comment_count_lookup=comment_count_lookup or {},
                )
            except Exception as exc:
                item = CrossChannelActionItem(
                    sku_id=sku_id,
                    action=BunjangSoldBandAction.FAILED,
                    detail=f"{type(exc).__name__}: {exc}",
                )
            items.append(item)
        return CrossChannelReconcileSummary(tuple(items))

    def reconcile_band_sold_against_bunjang(self, **kwargs: Any) -> dict[str, Any]:
        """Wrap the existing BAND-sale reconciliation's hide-only policy.

        This intentionally delegates only to ``reconcile_band_sales_and_hide_bunjang``;
        the Bunjang remote-delete compatibility APIs are never called.
        """
        from nnos.services.cashflow_service import CashflowService

        return CashflowService(self.db).reconcile_band_sales_and_hide_bunjang(**kwargs)

    def recover_no_show_or_return(
        self,
        sku_ids: Sequence[str],
        *,
        reason: Literal["NO_SHOW", "RETURN"] = "NO_SHOW",
        note: str = "",
        unhide_bunjang: bool = True,
        unhide_callback: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    ) -> SaleRecoverySummary:
        """Reverse SOLD records, restock inventory, and optionally unhide Bunjang.

        Ledger changes are committed per SKU before remote operations begin, so a
        remote visibility failure cannot roll back the durable sale-reversal audit.
        """
        if reason not in {"NO_SHOW", "RETURN"}:
            raise ValueError("reason must be 'NO_SHOW' or 'RETURN'")
        targets = tuple(
            dict.fromkeys(str(sku_id).strip() for sku_id in sku_ids if str(sku_id).strip())
        )
        items: dict[str, SaleRecoveryItem] = {}
        unhide_targets: list[str] = []
        for sku_id in targets:
            try:
                listings = self.uow.list_channel_listings(sku_id)
                has_bunjang = any(
                    listing.channel_code is ChannelCode.BUNJANG for listing in listings
                )
                has_band_sold = any(
                    listing.channel_code is ChannelCode.BAND
                    and listing.listing_status is ListingStatus.SOLD_HERE
                    for listing in listings
                )
                self.uow.restock_from_sale(
                    RestockFromSaleCommand(
                        sku_id=sku_id,
                        reason=reason,
                        note=note,
                    )
                )
            except Exception as exc:
                items[sku_id] = SaleRecoveryItem(
                    sku_id=sku_id,
                    recovered=False,
                    error=f"{type(exc).__name__}: {exc}",
                )
                continue
            items[sku_id] = SaleRecoveryItem(
                sku_id=sku_id,
                recovered=True,
                has_bunjang_listing=has_bunjang,
                band_relisting_ready=has_band_sold,
            )
            if has_bunjang and unhide_bunjang:
                unhide_targets.append(sku_id)

        unhide_failed: tuple[str, ...] = ()
        if unhide_targets:
            try:
                if unhide_callback is None:
                    raise RuntimeError("번개장터 숨김 해제 콜백이 연결되지 않았습니다.")
                result = unhide_callback(tuple(unhide_targets))
                changed = result.get("changed_sku_ids")
                if isinstance(changed, (list, tuple, set, frozenset)):
                    unhidden = {str(sku_id) for sku_id in changed}
                elif isinstance(result.get("changed_count"), int):
                    count = max(0, int(result["changed_count"]))
                    unhidden = set(unhide_targets[:count])
                else:
                    failed_raw = result.get("failed", ())
                    failed_ids = {
                        str(item.get("sku_id"))
                        for item in failed_raw
                        if isinstance(item, Mapping) and item.get("sku_id")
                    } if isinstance(failed_raw, (list, tuple)) else set()
                    skipped_raw = result.get("skipped_sku_ids", ())
                    skipped_ids = (
                        {str(sku_id) for sku_id in skipped_raw}
                        if isinstance(skipped_raw, (list, tuple, set, frozenset))
                        else set()
                    )
                    unhidden = set(unhide_targets) - failed_ids - skipped_ids
                for sku_id in unhide_targets:
                    old = items[sku_id]
                    items[sku_id] = SaleRecoveryItem(
                        sku_id=old.sku_id,
                        recovered=old.recovered,
                        has_bunjang_listing=old.has_bunjang_listing,
                        band_relisting_ready=old.band_relisting_ready,
                        bunjang_unhidden=sku_id in unhidden,
                        error=old.error,
                    )
                unhide_failed = tuple(sku_id for sku_id in unhide_targets if sku_id not in unhidden)
            except Exception:
                unhide_failed = tuple(unhide_targets)

        return SaleRecoverySummary(
            items=tuple(items[sku_id] for sku_id in targets),
            unhide_failed_sku_ids=unhide_failed,
        )

    def _target_sku_ids(self, sku_ids: Sequence[str] | None) -> tuple[str, ...]:
        params: list[object] = []
        filter_sql = ""
        if sku_ids is not None:
            requested = tuple(
                dict.fromkeys(
                    str(value).strip() for value in sku_ids if str(value).strip()
                )
            )
            if not requested:
                return ()
            filter_sql = f" AND s.sku_id IN ({', '.join('?' for _ in requested)})"
            params.extend(requested)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT s.sku_id
                FROM skus AS s
                WHERE s.state = 'SOLD'
                  AND (
                      UPPER(COALESCE(s.sold_channel, '')) = 'BUNJANG'
                      OR EXISTS (
                          SELECT 1 FROM channel_listings AS sold_listing
                          WHERE sold_listing.sku_id = s.sku_id
                            AND sold_listing.channel_code = 'bunjang'
                            AND sold_listing.listing_status = 'SOLD_HERE'
                      )
                  )
                """
                + filter_sql
                + " ORDER BY s.sku_id ASC;",
                tuple(params),
            ).fetchall()
        return tuple(str(row["sku_id"]) for row in rows)

    def _reconcile_one(
        self,
        sku_id: str,
        *,
        delete_band_post: Callable[[str], bool] | None,
        comment_count_lookup: Mapping[str, int | None],
    ) -> CrossChannelActionItem:
        with self.db.read_connection() as conn:
            sku_row = conn.execute(
                "SELECT state, attributes_json FROM skus WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
            if sku_row is None or str(sku_row["state"]) != SkuState.SOLD.value:
                return CrossChannelActionItem(
                    sku_id,
                    BunjangSoldBandAction.NO_BAND_EXPOSURE,
                    detail="판매완료 SKU가 아닙니다.",
                )
            band_rows = conn.execute(
                """
                SELECT * FROM channel_listings
                WHERE sku_id = ? AND channel_code = 'band'
                ORDER BY listing_id ASC;
                """,
                (sku_id,),
            ).fetchall()
            queue_jobs = conn.execute(
                """
                SELECT job_id FROM outbox_jobs
                WHERE sku_id = ? AND channel_code = 'band'
                  AND status IN ('PENDING', 'FAILED');
                """,
                (sku_id,),
            ).fetchall()
            rotation = conn.execute(
                "SELECT rotation_status FROM band_rotation_state WHERE sku_id = ?;",
                (sku_id,),
            ).fetchone()
            stored_comment_counts: dict[str, int | None] = {}
            for listing in band_rows:
                remote_url = str(listing["remote_url"] or "").strip()
                if remote_url:
                    counts_found: list[int] = []
                    post = conn.execute(
                        "SELECT comment_count FROM band_market_posts WHERE post_url = ? LIMIT 1;",
                        (remote_url,),
                    ).fetchone()
                    if post is not None and post["comment_count"] is not None:
                        counts_found.append(int(post["comment_count"]))
                    try:
                        ledger_post = conn.execute(
                            "SELECT comment_count FROM band_ledger_posts "
                            "WHERE post_url = ? LIMIT 1;",
                            (remote_url,),
                        ).fetchone()
                        if ledger_post is not None and ledger_post["comment_count"] is not None:
                            counts_found.append(int(ledger_post["comment_count"]))
                    except Exception:
                        pass
                    if counts_found:
                        stored_comment_counts[str(listing["listing_id"])] = max(counts_found)

        queued_listings = [
            row
            for row in band_rows
            if str(row["listing_status"])
            in {ListingStatus.DRAFT.value, ListingStatus.RESERVED.value}
        ]
        rotation_queued = bool(
            rotation and str(rotation["rotation_status"]) == BandRotationStatus.SCHEDULED.value
        )
        queue_exists = bool(queue_jobs or queued_listings or rotation_queued)
        active_listings = [
            row for row in band_rows if str(row["listing_status"]) == ListingStatus.ACTIVE.value
        ]

        if queue_exists:
            now = kst_now_iso()
            with self.db.write_transaction() as conn:
                job_cursor = conn.execute(
                    """
                    UPDATE outbox_jobs
                    SET status = 'DEAD', last_error = ?, lease_expires_at = NULL,
                        locked_by = NULL, updated_at = ?
                    WHERE sku_id = ? AND channel_code = 'band'
                      AND status IN ('PENDING', 'FAILED');
                    """,
                    ("Cancelled by manual cross-channel sale reconciliation.", now, sku_id),
                )
                listing_count = 0
                for listing in queued_listings:
                    cursor = conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = 'DELISTED', delisted_at = ?,
                            last_synced_at = ?, updated_at = ?
                        WHERE listing_id = ? AND listing_status IN ('DRAFT', 'RESERVED');
                        """,
                        (now, now, now, str(listing["listing_id"])),
                    )
                    listing_count += cursor.rowcount
                rotation_count = 0
                if rotation_queued:
                    cursor = conn.execute(
                        """
                        UPDATE band_rotation_state
                        SET rotation_status = 'PAUSED', updated_at = ?
                        WHERE sku_id = ? AND rotation_status = 'SCHEDULED';
                        """,
                        (now, sku_id),
                    )
                    rotation_count = cursor.rowcount
                self._append_reconcile_event(
                    conn,
                    sku_id=sku_id,
                    event_type="BUNJANG_SOLD_BAND_QUEUE_CANCELLED",
                    payload={
                        "cancelled_job_count": job_cursor.rowcount,
                        "removed_listing_count": listing_count,
                        "cancelled_rotation_count": rotation_count,
                    },
                    now=now,
                )
            if active_listings:
                self._flag_warning(
                    sku_id,
                    comment_count=None,
                    reason=(
                        "예약 대기열과 함께 이미 게시된 밴드 글이 있어 "
                        "자동 삭제하지 않았습니다."
                    ),
                )
                return CrossChannelActionItem(
                    sku_id,
                    BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING,
                    cancelled_job_count=job_cursor.rowcount,
                    removed_listing_count=listing_count,
                    cancelled_rotation_count=rotation_count,
                    detail="예약은 취소했지만 게시된 밴드 글은 안전을 위해 경고 처리했습니다.",
                )
            return CrossChannelActionItem(
                sku_id,
                BunjangSoldBandAction.CANCELLED_QUEUE,
                cancelled_job_count=job_cursor.rowcount,
                removed_listing_count=listing_count,
                cancelled_rotation_count=rotation_count,
            )

        if not active_listings:
            return CrossChannelActionItem(
                sku_id, BunjangSoldBandAction.NO_BAND_EXPOSURE
            )

        counts = [
            self._comment_count_for(
                sku_id,
                row,
                comment_count_lookup,
                stored_comment_counts,
            )
            for row in active_listings
        ]
        if any(count is None or count >= 1 for count in counts):
            count = next((value for value in counts if value is None or value >= 1), None)
            self._flag_warning(
                sku_id,
                comment_count=count,
                reason="밴드 댓글이 있거나 댓글 수가 확인되지 않아 자동 삭제하지 않았습니다.",
            )
            return CrossChannelActionItem(
                sku_id,
                BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING,
                comment_count=count,
                detail="댓글이 있거나 수를 알 수 없는 밴드 게시물이 있어 자동 삭제하지 않았습니다.",
            )

        if delete_band_post is None:
            self._flag_warning(
                sku_id,
                comment_count=0,
                reason="댓글 0개 게시물이지만 삭제 콜백이 없어 노출을 유지했습니다.",
            )
            return CrossChannelActionItem(
                sku_id,
                BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING,
                comment_count=0,
                detail="댓글 0개 게시물 삭제 콜백이 없어 안전하게 경고 처리했습니다.",
            )

        deleted: list[Any] = []
        try:
            for row in active_listings:
                target = str(row["remote_url"] or row["remote_listing_id"] or "").strip()
                if not target or not delete_band_post(target):
                    raise RuntimeError(f"밴드 게시물 삭제 실패: {target or row['listing_id']}")
                deleted.append(row)
        except Exception as exc:
            self._flag_warning(
                sku_id,
                comment_count=0,
                reason=f"댓글 0개 게시물 삭제 실패: {type(exc).__name__}: {exc}",
            )
            return CrossChannelActionItem(
                sku_id,
                BunjangSoldBandAction.FLAGGED_DOUBLE_SALE_WARNING,
                comment_count=0,
                detail=f"삭제 실패로 밴드 리스팅을 유지하고 경고 처리했습니다: {exc}",
            )

        now = kst_now_iso()
        with self.db.write_transaction() as conn:
            for row in deleted:
                conn.execute(
                    """
                    UPDATE channel_listings
                    SET listing_status = 'DELISTED', delisted_at = ?,
                        last_synced_at = ?, updated_at = ?
                    WHERE listing_id = ? AND listing_status = 'ACTIVE';
                    """,
                    (now, now, now, str(row["listing_id"])),
                )
            self._append_reconcile_event(
                conn,
                sku_id=sku_id,
                event_type="BUNJANG_SOLD_BAND_ZERO_COMMENT_POST_DELETED",
                payload={"deleted_listing_ids": [str(row["listing_id"]) for row in deleted]},
                now=now,
            )
        return CrossChannelActionItem(
            sku_id,
            BunjangSoldBandAction.DELETED_ZERO_COMMENT_POST,
            deleted_post_count=len(deleted),
            comment_count=0,
        )

    @staticmethod
    def _comment_count_for(
        sku_id: str,
        listing: Any,
        lookup: Mapping[str, int | None],
        stored: Mapping[str, int | None],
    ) -> int | None:
        keys = (
            str(listing["listing_id"] or ""),
            str(listing["remote_url"] or ""),
            str(listing["remote_listing_id"] or ""),
            sku_id,
        )
        for key in keys:
            if key and key in lookup:
                value = lookup[key]
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    return value
                return None
        for key in keys[:1]:
            if key and key in stored:
                value = stored[key]
                return value if value is None or value >= 0 else None
        return None

    def _flag_warning(self, sku_id: str, *, comment_count: int | None, reason: str) -> None:
        now = kst_now_iso()
        with self.db.write_transaction() as conn:
            row = conn.execute(
                "SELECT state, attributes_json FROM skus WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
            if row is None:
                raise LookupError(f"SKU not found: {sku_id}")
            try:
                attributes = json.loads(str(row["attributes_json"] or "{}"))
            except (TypeError, ValueError):
                attributes = {}
            if not isinstance(attributes, dict):
                attributes = {}
            attributes["double_sale_warning"] = True
            attributes["double_sale_warning_label"] = "⚠️ 경고: 이중판매"
            attributes["double_sale_comment_count"] = comment_count
            conn.execute(
                "UPDATE skus SET attributes_json = ?, updated_at = ? WHERE sku_id = ?;",
                (json.dumps(attributes, ensure_ascii=False, sort_keys=True), now, sku_id),
            )
            self._append_reconcile_event(
                conn,
                sku_id=sku_id,
                event_type="DOUBLE_SALE_WARNING_FLAGGED",
                payload={"comment_count": comment_count, "reason": reason},
                now=now,
            )

    def _append_reconcile_event(
        self,
        conn: Any,
        *,
        sku_id: str,
        event_type: str,
        payload: dict[str, Any],
        now: str,
    ) -> None:
        row = conn.execute("SELECT state FROM skus WHERE sku_id = ?;", (sku_id,)).fetchone()
        if row is None:
            raise LookupError(f"SKU not found: {sku_id}")
        state = SkuState(str(row["state"]))
        self.uow._append_event(
            conn,
            sku_id=sku_id,
            from_state=state,
            to_state=state,
            event_type=event_type,
            actor="cross_channel_reconcile_service",
            correlation_id=generate_id("cor"),
            payload=payload,
            created_at=now,
        )


__all__ = [
    "BunjangSoldBandAction",
    "CrossChannelActionItem",
    "CrossChannelReconcileService",
    "CrossChannelReconcileSummary",
    "SaleRecoveryItem",
    "SaleRecoverySummary",
]

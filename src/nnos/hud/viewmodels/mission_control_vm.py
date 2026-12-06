"""Non-blocking, read-only SQLite snapshots for the Layer-5 HUD."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from PyQt6.QtCore import QObject, pyqtSignal

from nnos.domain.entities import KST, kst_now, kst_week_key
from nnos.domain.enums import BudgetBucket, BudgetMode, SkuState
from nnos.ledger.connection import LedgerDatabase

CHECKPOINT_KEYS: tuple[str, ...] = (
    "SYNC_SOLD_ALL",
    "LIQUIDATE_14D",
    "PRICE_MARKDOWN",
    "BAND_NEXT_DAY_10AM_RESERVE",
    "IDLE_MAINTENANCE",
)
INVENTORY_STATES: tuple[SkuState, ...] = tuple(SkuState)
WEEKLY_BUCKET_LIMIT_MICRO_USD = 5_000_000


@dataclass(frozen=True, slots=True)
class InventorySnapshot:
    counts: tuple[tuple[str, int], ...]
    revenue_krw: int
    cost_krw: int
    net_margin_krw: int

    def count(self, state: str | SkuState) -> int:
        key = state.value if isinstance(state, SkuState) else state
        return dict(self.counts).get(key, 0)


@dataclass(frozen=True, slots=True)
class BudgetBucketSnapshot:
    bucket: str
    committed_micro_usd: int
    limit_micro_usd: int
    mode: str

    @property
    def spent_usd(self) -> float:
        return self.committed_micro_usd / 1_000_000

    @property
    def limit_usd(self) -> float:
        return self.limit_micro_usd / 1_000_000

    @property
    def utilization_percent(self) -> int:
        if self.limit_micro_usd == 0:
            return 0
        return min(100, self.committed_micro_usd * 100 // self.limit_micro_usd)


@dataclass(frozen=True, slots=True)
class CheckpointSnapshot:
    task_key: str
    status: str
    succeeded: bool
    last_planned_for_date: str | None
    detail: str = ""


@dataclass(frozen=True, slots=True)
class ExceptionItem:
    item_id: str
    kind: str
    title: str
    sku_id: str
    sku_code: str
    listing_id: str | None = None
    job_id: str | None = None
    channel_code: str | None = None
    price_krw: int | None = None
    evidence: str = ""
    error_reason: str = ""
    reconcile_required: bool = False


@dataclass(frozen=True, slots=True)
class ChannelHealthSnapshot:
    channel_code: str
    status: str
    active_count: int = 0
    synced_count: int = 0
    pending_count: int = 0
    error_count: int = 0


@dataclass(frozen=True, slots=True)
class MissionControlSnapshot:
    captured_at: datetime
    inventory: InventorySnapshot
    budgets: tuple[BudgetBucketSnapshot, ...]
    gpu_tier: str
    gpu_allocated_mb: int
    gpu_total_mb: int
    checkpoints: tuple[CheckpointSnapshot, ...]
    next_day_10am_reserved: bool
    exceptions: tuple[ExceptionItem, ...]
    channel_health: tuple[ChannelHealthSnapshot, ...]

    def budget(self, bucket: BudgetBucket | str) -> BudgetBucketSnapshot:
        name = bucket.value if isinstance(bucket, BudgetBucket) else bucket
        return next(item for item in self.budgets if item.bucket == name)


GpuSnapshotProvider = Callable[[], tuple[str, int, int]]


class MissionControlViewModel(QObject):
    """Build snapshots on a dedicated reader thread and publish them via Qt signals."""

    snapshot_ready = pyqtSignal(object, arguments=())
    refresh_failed = pyqtSignal(str, arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        parent: QObject | None = None,
        *,
        gpu_snapshot_provider: GpuSnapshotProvider | None = None,
        clock: Callable[[], datetime] = kst_now,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._db = db
        self._clock = clock
        self._gpu_snapshot_provider = gpu_snapshot_provider
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nnos-hud-reader")
        self._closed = False

    def refresh(self) -> Future[MissionControlSnapshot]:
        """Schedule a SQLite snapshot without blocking the calling/UI thread."""
        if self._closed:
            raise RuntimeError("MissionControlViewModel is closed")
        future = self._executor.submit(self.read_snapshot)

        def publish(done: Future[MissionControlSnapshot]) -> None:
            try:
                self.snapshot_ready.emit(done.result())
            except Exception as exc:
                self.refresh_failed.emit(f"{type(exc).__name__}: {exc}")

        future.add_done_callback(publish)
        return future

    def read_snapshot(self) -> MissionControlSnapshot:
        """Read aggregate DTOs from the WAL database; callers should use refresh in UI code."""
        captured_at = self._clock()
        if captured_at.tzinfo is None:
            captured_at = captured_at.replace(tzinfo=KST)
        else:
            captured_at = captured_at.astimezone(KST)
        week_key = kst_week_key(captured_at)

        with self._db.read_connection() as conn:
            rows = conn.execute(
                "SELECT state, COUNT(*) AS count FROM skus GROUP BY state;"
            ).fetchall()
            counts_by_state = {str(row["state"]): int(row["count"]) for row in rows}
            sold = conn.execute(
                """
                SELECT COALESCE(SUM(final_sold_price), 0) AS revenue,
                       COALESCE(SUM(sourcing_cost_krw), 0) AS cost
                FROM skus WHERE state = 'SOLD';
                """
            ).fetchone()
            inventory = InventorySnapshot(
                counts=tuple(
                    (state.value, counts_by_state.get(state.value, 0))
                    for state in INVENTORY_STATES
                ),
                revenue_krw=int(sold["revenue"]),
                cost_krw=int(sold["cost"]),
                net_margin_krw=int(sold["revenue"]) - int(sold["cost"]),
            )
            budget_rows = conn.execute(
                """
                SELECT bucket,
                    COALESCE(SUM(CASE WHEN settlement_status = 'SETTLED'
                                      THEN actual_micro_usd ELSE 0 END), 0)
                  + COALESCE(SUM(CASE WHEN settlement_status = 'RESERVED'
                                      THEN reserved_micro_usd ELSE 0 END), 0) AS committed
                FROM api_usage_log
                WHERE week_key_kst = ?
                GROUP BY bucket;
                """,
                (week_key,),
            ).fetchall()
            committed_by_bucket = {
                str(row["bucket"]): int(row["committed"]) for row in budget_rows
            }
            budgets = tuple(
                self._budget_snapshot(bucket.value, committed_by_bucket.get(bucket.value, 0))
                for bucket in (BudgetBucket.INTAKE, BudgetBucket.OPS)
            )
            checkpoint_rows = conn.execute(
                """
                SELECT task_key, status, last_planned_for_date, detail_json
                FROM scheduler_checkpoints;
                """
            ).fetchall()
            checkpoint_by_key = {str(row["task_key"]): row for row in checkpoint_rows}
            checkpoints = tuple(
                CheckpointSnapshot(
                    task_key=key,
                    status=(
                        str(checkpoint_by_key[key]["status"])
                        if key in checkpoint_by_key
                        else "IDLE"
                    ),
                    succeeded=(
                        key in checkpoint_by_key
                        and str(checkpoint_by_key[key]["status"]) == "SUCCEEDED"
                    ),
                    last_planned_for_date=(
                        str(checkpoint_by_key[key]["last_planned_for_date"])
                        if key in checkpoint_by_key
                        and checkpoint_by_key[key]["last_planned_for_date"] is not None
                        else None
                    ),
                    detail=self._checkpoint_error_detail(checkpoint_by_key.get(key)),
                )
                for key in CHECKPOINT_KEYS
            )
            reservation = checkpoint_by_key.get("BAND_NEXT_DAY_10AM_RESERVE")
            next_day_reserved = bool(
                reservation is not None
                and str(reservation["status"]) == "SUCCEEDED"
                and reservation["last_planned_for_date"]
            )
            exceptions = self._read_exceptions(conn)
            channel_health = self._read_channel_health(conn)

        gpu_tier, allocated_mb, total_mb = (
            self._gpu_snapshot_provider()
            if self._gpu_snapshot_provider is not None
            else ("NONE", 0, 16_384)
        )
        return MissionControlSnapshot(
            captured_at=captured_at,
            inventory=inventory,
            budgets=budgets,
            gpu_tier=gpu_tier,
            gpu_allocated_mb=allocated_mb,
            gpu_total_mb=total_mb,
            checkpoints=checkpoints,
            next_day_10am_reserved=next_day_reserved,
            exceptions=exceptions,
            channel_health=channel_health,
        )

    @staticmethod
    def _read_channel_health(
        conn: sqlite3.Connection,
    ) -> tuple[ChannelHealthSnapshot, ...]:
        """Summarize persisted channel sync state for the three master-bar lights."""
        rows = conn.execute(
            """
            SELECT channel_code,
                   SUM(CASE WHEN listing_status = 'ACTIVE' THEN 1 ELSE 0 END) AS active_count,
                   SUM(CASE WHEN listing_status = 'ACTIVE' AND last_synced_at IS NOT NULL
                            THEN 1 ELSE 0 END) AS synced_count,
                   SUM(CASE WHEN listing_status = 'DELIST_QUEUED'
                            THEN 1 ELSE 0 END) AS pending_count,
                   SUM(CASE WHEN listing_status = 'RECONCILE_REQUIRED'
                                  OR error_detail != '' THEN 1 ELSE 0 END) AS error_count
            FROM channel_listings
            GROUP BY channel_code;
            """
        ).fetchall()
        grouped = {str(row["channel_code"]).casefold(): row for row in rows}
        snapshots: list[ChannelHealthSnapshot] = []
        for code in ("bunjang", "fruits", "band"):
            row = grouped.get(code)
            if row is None:
                snapshots.append(ChannelHealthSnapshot(channel_code=code, status="idle"))
                continue
            active_count = int(row["active_count"] or 0)
            synced_count = int(row["synced_count"] or 0)
            pending_count = int(row["pending_count"] or 0)
            error_count = int(row["error_count"] or 0)
            status = (
                "error"
                if error_count
                else "warning"
                if pending_count
                else "success"
                if active_count and synced_count == active_count
                else "idle"
            )
            snapshots.append(
                ChannelHealthSnapshot(
                    channel_code=code,
                    status=status,
                    active_count=active_count,
                    synced_count=synced_count,
                    pending_count=pending_count,
                    error_count=error_count,
                )
            )
        return tuple(snapshots)

    @staticmethod
    def _checkpoint_error_detail(row: sqlite3.Row | None) -> str:
        if row is None or str(row["status"]) != "FAILED":
            return ""
        try:
            detail = json.loads(str(row["detail_json"]))
        except (TypeError, ValueError):
            return ""
        if not isinstance(detail, dict):
            return ""
        return str(detail.get("error") or detail.get("message") or "").strip()

    @staticmethod
    def _budget_snapshot(bucket: str, committed: int) -> BudgetBucketSnapshot:
        if committed >= WEEKLY_BUCKET_LIMIT_MICRO_USD:
            mode = BudgetMode.BLOCKED_100.value
        elif committed >= WEEKLY_BUCKET_LIMIT_MICRO_USD * 80 // 100:
            mode = BudgetMode.DEGRADED_80.value
        else:
            mode = BudgetMode.NORMAL.value
        return BudgetBucketSnapshot(
            bucket=bucket,
            committed_micro_usd=committed,
            limit_micro_usd=WEEKLY_BUCKET_LIMIT_MICRO_USD,
            mode=mode,
        )

    @staticmethod
    def _read_exceptions(conn: sqlite3.Connection) -> tuple[ExceptionItem, ...]:
        # ``conn`` is a sqlite3 connection; keeping query construction here makes the
        # read-only boundary explicit and prevents repositories from performing writes.
        listing_rows = conn.execute(
            """
            SELECT l.listing_id, l.sku_id, l.channel_code, l.listed_price_krw,
                   l.listing_status,
                   l.error_detail, l.channel_payload_json, l.remote_listing_id,
                   s.sku_code, s.title
            FROM channel_listings AS l JOIN skus AS s ON s.sku_id = l.sku_id
            WHERE l.listing_status = 'RECONCILE_REQUIRED'
               OR (l.error_detail != '' AND l.listing_status NOT IN ('SOLD_HERE', 'DELISTED')
                   AND NOT EXISTS (
                     SELECT 1 FROM outbox_jobs AS publish_job
                     WHERE publish_job.listing_id = l.listing_id
                       AND publish_job.job_type = 'PUBLISH'
                   ))
            ORDER BY l.updated_at DESC;
            """
        ).fetchall()
        outbox_rows = conn.execute(
            """
            SELECT o.job_id, o.sku_id, o.listing_id, o.channel_code, o.job_type,
                   o.status,
                   o.last_error, l.remote_listing_id, s.sku_code, s.title
            FROM outbox_jobs AS o JOIN skus AS s ON s.sku_id = o.sku_id
            LEFT JOIN channel_listings AS l ON l.listing_id = o.listing_id
            WHERE (o.job_type IN ('DELIST', 'LIQUIDATE_DELIST')
                   AND (o.status = 'RECONCILE_REQUIRED' OR o.status = 'DEAD'
                        OR o.last_error != ''))
               OR (o.job_type = 'PUBLISH' AND o.status = 'RECONCILE_REQUIRED')
            ORDER BY o.updated_at DESC;
            """
        ).fetchall()
        bid_rows = conn.execute(
            """
            SELECT b.sku_id, b.highest_bid_krw, b.winning_bidder_name,
                   b.winning_comment_text, b.winning_post_url, s.sku_code, s.title
            FROM band_rotation_state AS b JOIN skus AS s ON s.sku_id = b.sku_id
            WHERE b.highest_bid_krw IS NOT NULL
              AND s.state NOT IN ('SOLD', 'LIQUIDATED')
            ORDER BY b.updated_at DESC;
            """
        ).fetchall()
        items: list[ExceptionItem] = []
        for row in listing_rows:
            try:
                payload = json.loads(str(row["channel_payload_json"]))
            except (TypeError, ValueError):
                payload = {}
            evidence = (
                str(payload.get("winning_comment_text", ""))
                if isinstance(payload, dict)
                else ""
            )
            sku_code = str(row["sku_code"])
            title = str(row["title"] or "").strip()
            operator_code = (
                str(row["remote_listing_id"] or sku_code)
                if str(row["channel_code"]) == "bunjang"
                else sku_code
            )
            display_title = (
                f"PID {operator_code} · {title}"
                if str(row["channel_code"]) == "bunjang"
                else f"{operator_code} · {title}"
            ).strip(" ·")
            items.append(
                ExceptionItem(
                    item_id=f"listing:{row['listing_id']}",
                    kind="listing",
                    title=f"{display_title} · {row['channel_code']} listing",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    listing_id=str(row["listing_id"]),
                    channel_code=str(row["channel_code"]),
                    price_krw=int(row["listed_price_krw"]),
                    evidence=evidence,
                    error_reason=str(row["error_detail"]),
                    reconcile_required=(
                        str(row["listing_status"]) == "RECONCILE_REQUIRED"
                    ),
                )
            )
        for row in outbox_rows:
            title = str(row["title"] or "").strip()
            code = str(row["sku_code"])
            if str(row["channel_code"]) == "bunjang":
                code = str(row["remote_listing_id"] or code)
                display_title = f"PID {code} · {title}" if title else f"PID {code}"
            else:
                display_title = f"{code} · {title}" if title else code
            items.append(
                ExceptionItem(
                    item_id=f"outbox:{row['job_id']}",
                    kind="outbox",
                    title=f"{display_title} · {row['job_type']} job",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    listing_id=(
                        str(row["listing_id"]) if row["listing_id"] is not None else None
                    ),
                    job_id=str(row["job_id"]),
                    channel_code=str(row["channel_code"]),
                    error_reason=str(row["last_error"]),
                    reconcile_required=(
                        str(row["status"]) == "RECONCILE_REQUIRED"
                        and str(row["job_type"]) == "PUBLISH"
                    ),
                )
            )
        for row in bid_rows:
            bidder = str(row["winning_bidder_name"] or "")
            comment = str(row["winning_comment_text"] or "")
            post_url = str(row["winning_post_url"] or "")
            evidence = "\n".join(part for part in (bidder, comment, post_url) if part)
            title = str(row["title"] or "").strip()
            code = str(row["sku_code"])
            display_title = f"{code} · {title}" if title else code
            items.append(
                ExceptionItem(
                    item_id=f"bid:{row['sku_id']}",
                    kind="bid",
                    title=f"{display_title} · 미확정 밴드 입찰",
                    sku_id=str(row["sku_id"]),
                    sku_code=str(row["sku_code"]),
                    channel_code="band",
                    price_krw=int(row["highest_bid_krw"]),
                    evidence=evidence,
                )
            )
        return tuple(items)

    def close(self) -> None:
        """Stop the reader executor; safe to call repeatedly."""
        if not self._closed:
            self._closed = True
            self._executor.shutdown(wait=True, cancel_futures=True)

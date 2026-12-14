"""Non-blocking, read-only Qt ViewModel for the Layer-5 HUD (zero raw SQL, PR-85)."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime
from threading import Lock

from PyQt6.QtCore import QObject, pyqtSignal

from nnos.domain.entities import kst_now
from nnos.domain.enums import BudgetBucket
from nnos.gpu.telemetry import (
    current_process_gpu_allocated_mb,
    is_external_gpu_busy,
    read_system_gpu_metrics,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.dashboard_telemetry_repo import (
    DailyPlatformSalesRow,
    PlatformStatusSnapshot,
)
from nnos.ledger.mission_control_repo import (
    CHECKPOINT_KEYS,
    INVENTORY_STATES,
    WEEKLY_BUCKET_LIMIT_MICRO_USD,
    ActionSkuSnapshot,
    BudgetBucketSnapshot,
    BusinessKpiSnapshot,
    ChannelHealthSnapshot,
    CheckpointSnapshot,
    ExceptionItem,
    InventorySnapshot,
    MissionControlReadRepository,
    PortfolioTierSnapshot,
)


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
    gpu_util_pct: int = 0
    gpu_name: str = "NVIDIA GeForce RTX 5060 Ti"
    gpu_free_mb: int = 0
    gpu_external_busy: bool = False
    gpu_os_allocated_mb: int = 0
    business: BusinessKpiSnapshot = BusinessKpiSnapshot()
    portfolio: tuple[PortfolioTierSnapshot, ...] = ()
    stale_inventory: tuple[ActionSkuSnapshot, ...] = ()
    high_view_inventory: tuple[ActionSkuSnapshot, ...] = ()
    dirty_inventory: tuple[ActionSkuSnapshot, ...] = ()
    market_warehouse_total: int = 0
    market_warehouse_sold: int = 0
    bunjang_status: PlatformStatusSnapshot = PlatformStatusSnapshot(channel_code="bunjang")
    band_status: PlatformStatusSnapshot = PlatformStatusSnapshot(channel_code="band")
    daily_platform_sales: tuple[DailyPlatformSalesRow, ...] = ()
    other_month_sold_count: int = 0
    other_month_revenue_krw: int = 0
    ops_need_hide_count: int = 0
    ops_grace_7d_ready_count: int = 0
    ops_double_sale_warning_count: int = 0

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
        self._repo = MissionControlReadRepository(db)
        self._clock = clock
        self._gpu_snapshot_provider = gpu_snapshot_provider
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="nnos-hud-reader")
        self._refresh_lock = Lock()
        self._in_flight: Future[MissionControlSnapshot] | None = None
        self._closed = False

    def refresh(self) -> Future[MissionControlSnapshot]:
        """Schedule one reader-thread snapshot, dropping ticks while it is busy."""
        with self._refresh_lock:
            if self._closed:
                raise RuntimeError("MissionControlViewModel is closed")
            if self._in_flight is not None and not self._in_flight.done():
                return self._in_flight
            future = self._executor.submit(self.read_snapshot)
            self._in_flight = future

        def publish(done: Future[MissionControlSnapshot]) -> None:
            with self._refresh_lock:
                if self._in_flight is done:
                    self._in_flight = None
                if self._closed:
                    return
            try:
                self.snapshot_ready.emit(done.result())
            except Exception as exc:
                self.refresh_failed.emit(f"{type(exc).__name__}: {exc}")

        future.add_done_callback(publish)
        return future

    def read_snapshot(self) -> MissionControlSnapshot:
        """Read aggregate DTOs via MissionControlReadRepository plus live GPU telemetry."""
        ledger_data = self._repo.read_ledger_data(self._clock())

        gpu_tier, os_allocated_mb, fallback_total_mb = (
            self._gpu_snapshot_provider()
            if self._gpu_snapshot_provider is not None
            else ("NONE", 0, 16_384)
        )
        os_allocated_mb = max(os_allocated_mb, current_process_gpu_allocated_mb())
        system_gpu = read_system_gpu_metrics()
        if system_gpu.source == "unavailable":
            gpu_name = "NVIDIA GeForce RTX 5060 Ti"
            gpu_used_mb = max(0, os_allocated_mb)
            gpu_total_mb = max(0, fallback_total_mb)
            gpu_free_mb = max(0, gpu_total_mb - gpu_used_mb)
            gpu_util_pct = 0
            external_busy = False
        else:
            gpu_name = system_gpu.gpu_name
            gpu_used_mb = system_gpu.vram_used_mb
            gpu_total_mb = system_gpu.vram_total_mb
            gpu_free_mb = system_gpu.vram_free_mb
            gpu_util_pct = system_gpu.util_pct
            external_busy = is_external_gpu_busy(
                system_gpu,
                os_allocated_mb=os_allocated_mb,
            )
        return MissionControlSnapshot(
            captured_at=ledger_data.captured_at,
            inventory=ledger_data.inventory,
            budgets=ledger_data.budgets,
            gpu_tier=gpu_tier,
            gpu_allocated_mb=gpu_used_mb,
            gpu_total_mb=gpu_total_mb,
            checkpoints=ledger_data.checkpoints,
            next_day_10am_reserved=ledger_data.next_day_10am_reserved,
            exceptions=ledger_data.exceptions,
            channel_health=ledger_data.channel_health,
            gpu_util_pct=gpu_util_pct,
            gpu_name=gpu_name,
            gpu_free_mb=gpu_free_mb,
            gpu_external_busy=external_busy,
            gpu_os_allocated_mb=max(0, os_allocated_mb),
            business=ledger_data.business,
            portfolio=ledger_data.portfolio,
            stale_inventory=ledger_data.stale_inventory,
            high_view_inventory=ledger_data.high_view_inventory,
            dirty_inventory=ledger_data.dirty_inventory,
            market_warehouse_total=ledger_data.market_warehouse_total,
            market_warehouse_sold=ledger_data.market_warehouse_sold,
            bunjang_status=ledger_data.bunjang_status,
            band_status=ledger_data.band_status,
            daily_platform_sales=ledger_data.daily_platform_sales,
            other_month_sold_count=ledger_data.other_month_sold_count,
            other_month_revenue_krw=ledger_data.other_month_revenue_krw,
            ops_need_hide_count=ledger_data.ops_need_hide_count,
            ops_grace_7d_ready_count=ledger_data.ops_grace_7d_ready_count,
            ops_double_sale_warning_count=ledger_data.ops_double_sale_warning_count,
        )

    def close(self) -> None:
        """Stop the reader executor; safe to call repeatedly."""
        with self._refresh_lock:
            if self._closed:
                return
            self._closed = True
        self._executor.shutdown(wait=True, cancel_futures=True)


__all__ = [
    "CHECKPOINT_KEYS",
    "INVENTORY_STATES",
    "WEEKLY_BUCKET_LIMIT_MICRO_USD",
    "ActionSkuSnapshot",
    "BudgetBucketSnapshot",
    "BusinessKpiSnapshot",
    "ChannelHealthSnapshot",
    "CheckpointSnapshot",
    "DailyPlatformSalesRow",
    "ExceptionItem",
    "GpuSnapshotProvider",
    "InventorySnapshot",
    "MissionControlSnapshot",
    "MissionControlViewModel",
    "PlatformStatusSnapshot",
    "PortfolioTierSnapshot",
]

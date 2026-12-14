"""PyQt6 mission-control application entry point."""

from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sys
import tempfile
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, time
from functools import partial
from pathlib import Path
from typing import Any

from PyQt6.QtCore import Qt, QThread, QTimer, pyqtSignal
from PyQt6.QtNetwork import QLocalServer, QLocalSocket
from PyQt6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.bootstrap import NnosRuntime, build_runtime
from nnos.config.paths import StorageConfig
from nnos.config.secure_store import SecureStore, default_secure_store_path
from nnos.config.store_profiles import (
    StoreProfile,
    get_store_profiles,
    initialize_store_profile,
)
from nnos.domain.entities import KST, SoldTransitionCommand, kst_now
from nnos.domain.enums import ChannelCode, SchedulerTaskStatus
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.hud.theme import (
    DARK_MONOCHROME_QSS,
    ERROR,
    MUTED,
    SUCCESS,
    WARNING,
    HealthSignal,
)
from nnos.hud.viewmodels.mission_control_vm import (
    ExceptionItem,
    MissionControlSnapshot,
    MissionControlViewModel,
)
from nnos.hud.views.band_workspace_view import BandWorkspaceView
from nnos.hud.views.bunjang_queue_view import BunjangQueueView
from nnos.hud.views.bunjang_studio_view import BunjangStudioView
from nnos.hud.views.bunjang_workspace_view import BunjangWorkspaceView
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.hud.views.dashboard_hub_view import DashboardHubView
from nnos.hud.views.dashboard_view import DashboardView
from nnos.hud.views.exception_queue import ExceptionQueueView
from nnos.hud.views.intake_review import IntakeReviewView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.hud.views.optimization_center import OptimizationCenter
from nnos.hud.views.settings_view import SettingsView
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.hud.widgets.accordion_sidebar import AccordionNavGroup
from nnos.hud.widgets.integrated_product_dialog import IntegratedProductDialog
from nnos.hud.widgets.mini_hud_overlay import (
    MiniHudOverlay,
    ShellMiniHudOverlay,
)
from nnos.ledger.backup_service import LedgerBackupResult
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.orchestrator.clockwork_engine import (
    AutonomousClockworkEngine,
    ClockworkGear,
    ClockworkRunResult,
)
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)
from nnos.transports.sleep_guard import PowerEvent

CatchupCommand = Callable[[], object]
IntakeCommand = Callable[[dict[str, Any]], object]
ProgressReporter = Callable[[int, int, str], None]
logger = logging.getLogger(__name__)


def format_gpu_label(snapshot: MissionControlSnapshot) -> str:
    """Format the live system GPU values shown in the master bar."""
    gpu_name = snapshot.gpu_name.replace("NVIDIA GeForce ", "").replace("NVIDIA ", "")
    label = (
        f"{gpu_name} · GPU {snapshot.gpu_util_pct}% · "
        f"{snapshot.gpu_allocated_mb:,}/{snapshot.gpu_total_mb:,} MB"
    )
    return label


class _SessionPrewarmTask(QThread):
    """Open Bunjang role tabs and Naver Band sessions without blocking HUD startup."""

    completed = pyqtSignal(bool, str, arguments=())

    def __init__(
        self,
        transport: object,
        parent: QWidget,
        *,
        warm_role_tabs: Callable[[], object] | None = None,
        warm_band_sessions: Callable[[], object] | None = None,
        store_label: str = "",
    ) -> None:
        super().__init__(parent)
        self._transport = transport
        self._warm_role_tabs = warm_role_tabs
        self._warm_band_sessions = warm_band_sessions
        self._store_label = store_label

    def run(self) -> None:
        prefix = f"[{self._store_label}] " if self._store_label else ""
        bunjang_ok = False
        band_ok = False
        errors: list[str] = []
        try:
            self._transport.open()  # type: ignore[attr-defined]
            if callable(self._warm_role_tabs):
                self._warm_role_tabs()
            bunjang_ok = True
        except Exception as exc:
            errors.append(f"번개장터: {exc}")
        if callable(self._warm_band_sessions):
            try:
                self._warm_band_sessions()
                band_ok = True
            except Exception as exc:
                errors.append(f"네이버밴드: {exc}")
        if bunjang_ok and (band_ok or not callable(self._warm_band_sessions)):
            if callable(self._warm_band_sessions):
                self.completed.emit(
                    True,
                    f"{prefix}번개장터 멀티탭 · 네이버밴드 백그라운드 세션 예열 완료",
                )
            else:
                self.completed.emit(
                    True,
                    f"{prefix}번개장터 병렬 멀티탭 백그라운드 예열 완료",
                )
        elif bunjang_ok or band_ok:
            done = "번개장터" if bunjang_ok else "네이버밴드"
            self.completed.emit(
                True,
                f"{prefix}{done} 예열 완료 (일부 보류: {'; '.join(errors)})",
            )
        else:
            self.completed.emit(
                False,
                f"{prefix}백그라운드 세션 예열 보류: {'; '.join(errors)}",
            )


class _RuntimeTask(QThread):
    """Run a Bunjang runtime operation without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(
        self,
        operation: Callable[[ProgressReporter], object],
        parent: QWidget,
        label: str,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._label = label
        self._session_coordinator = session_coordinator
        self._channel_scope = channel_scope

    def run(self) -> None:
        try:
            self.progress.emit(0, 0, self._label)
            result = run_with_user_session(
                self._session_coordinator,
                self._channel_scope,
                lambda: self._operation(self.progress.emit),
            )
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class _ClockworkWorker(QThread):
    finished_result = pyqtSignal(object)

    def __init__(
        self,
        engine: AutonomousClockworkEngine,
        gear: ClockworkGear,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._engine = engine
        self._gear = gear

    def run(self) -> None:
        result = self._engine.run_gear(self._gear)
        self.finished_result.emit(result)


DAMINE_BAND_COMMENT_CLOSE_KEY = "damine_band_comment_close_2100"
DAMINE_BAND_COMMENT_OPEN_KEY = "damine_band_comment_open_2130"
BAND_PERMISSION_LEADERS = "리더와 공동리더"
BAND_PERMISSION_ALL_MEMBERS = "모든 멤버"
# Pre-arm dedicated permission tab at 20:57:30 (2m30s early) for exact 21:00:00.000 click.
DAMINE_PREARM_CLOSE_TIME = time(20, 57, 30)
DAMINE_LOCKOUT_CLOSE_TIME = time(20, 58, 0)
DAMINE_PREARM_OPEN_TIME = time(21, 27, 30)
DAMINE_LOCKOUT_OPEN_TIME = time(21, 28, 0)


def damine_band_comment_slot(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> tuple[str, str] | None:
    """Return the due Damine comment-permission checkpoint for ``now_kst``.

    The 21:00~21:29 KST window closes comments to leaders only; the
    21:30~23:59 window reopens them to every member.  A checkpoint already
    holding today's ``YYYY-MM-DD`` suppresses the second run.
    """
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    if time(21, 0) <= current < time(21, 30):
        if str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") != today:
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS
        return None
    if current >= time(21, 30):
        if str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") != today:
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS
        return None
    return None


def damine_band_comment_plan(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> tuple[str, str, datetime | None] | None:
    """Return ``(checkpoint_key, target_label, execute_at_kst)`` for Pre-Arm & Fire.

    * 20:57:30 ~ 20:59:59 -> pre-arm and fire at exact ``21:00:00.000 KST``.
    * 21:00:00 ~ 21:29:59 -> immediate close fallback (``execute_at_kst=None``).
    * 21:27:30 ~ 21:29:59 (once close is done) -> pre-arm and fire at ``21:30:00.000 KST``.
    * 21:30:00 ~ 23:59:59 -> immediate reopen fallback (``execute_at_kst=None``).
    """
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    close_done = str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") == today
    open_done = str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") == today

    if not close_done:
        if DAMINE_PREARM_CLOSE_TIME <= current < time(21, 0):
            target_dt = now.replace(hour=21, minute=0, second=0, microsecond=0)
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS, target_dt
        if time(21, 0) <= current < time(21, 30):
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS, None

    if not open_done:
        if close_done and DAMINE_PREARM_OPEN_TIME <= current < time(21, 30):
            target_dt = now.replace(hour=21, minute=30, second=0, microsecond=0)
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS, target_dt
        if current >= time(21, 30):
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS, None
    return None


def damine_band_lockout_reason(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> str | None:
    """Return a user-facing lockout message during Damine's 20:58~21:00 / 21:28~21:30 window."""
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    close_done = str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") == today
    open_done = str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") == today

    if not close_done and DAMINE_LOCKOUT_CLOSE_TIME <= current <= time(21, 0, 15):
        return (
            "다미네 9시 마감 보호 구간(20:58~21:00)입니다. "
            "21:00:00 정각 댓글 마감 완료 후 일반 밴드 작업을 실행해 주세요."
        )
    if not open_done and DAMINE_LOCKOUT_OPEN_TIME <= current <= time(21, 30, 15):
        return (
            "다미네 9시 30분 댓글 열기 보호 구간(21:28~21:30)입니다. "
            "21:30:00 정각 댓글 열기 완료 후 일반 밴드 작업을 실행해 주세요."
        )
    return None


class MissionControlWindow(QMainWindow):
    """Slim master bar and three focused mission-control screens."""

    session_attention = pyqtSignal(str, arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        parent: QWidget | None = None,
        *,
        view_model: MissionControlViewModel | None = None,
        catchup_command: CatchupCommand | None = None,
        intake_command: IntakeCommand | None = None,
        shutdown_command: Callable[[], None] | None = None,
        session_shutdown_command: Callable[[], None] | None = None,
        runtime: NnosRuntime | None = None,
        storage: StorageConfig | None = None,
        show_intake_tab: bool = False,
        prewarm_cdp: bool = False,
        shared_secrets_path: Path | None = None,
        store_profile_id: str = "ninety_nine",
        window_flags: Qt.WindowType | None = None,
    ) -> None:
        super().__init__(parent)
        if window_flags is not None:
            # QMainWindow.__init__ forces Qt.WindowType.Window even when flags are passed;
            # apply Widget flag immediately before any child widget/show() to keep it embedded.
            self.setWindowFlags(window_flags)
        self.setWindowTitle("Ninety-Nine OS · Mission Control")
        self.setMinimumSize(580, 380)
        self.resize(1440, 820)
        self._runtime = runtime
        self._db = db
        self.store_profile_id = store_profile_id
        self._uow = LedgerUnitOfWork(db)
        self._outbox = OutboxRepository(db)
        self._catchup_command = catchup_command
        self._intake_command = intake_command
        self._shutdown_command = shutdown_command
        self._session_shutdown_command = session_shutdown_command
        self._prewarm_thread: _SessionPrewarmTask | None = None
        self._prewarm_delay_timer: QTimer | None = None
        self._bunjang_task: _RuntimeTask | None = None
        self._bunjang_task_handler: Callable[[object], None] | None = None
        self._bunjang_task_label = ""
        self._band_permission_task: _RuntimeTask | None = None
        self._band_winner_mention_task: _RuntimeTask | None = None
        self._db_backup_task: _RuntimeTask | None = None
        self._login_status_task: _RuntimeTask | None = None
        self._db_backup_delay_timer: QTimer | None = None
        self._exception_items: dict[str, ExceptionItem] = {}
        self._latest_snapshot: MissionControlSnapshot | None = None
        self._bound_exceptions: tuple[ExceptionItem, ...] = ()
        self.view_model = view_model or MissionControlViewModel(db, self)
        self.view_model.snapshot_ready.connect(self._bind_snapshot)
        self.view_model.refresh_failed.connect(self._show_error)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_master_bar())
        workspace = QWidget()
        workspace_layout = QHBoxLayout(workspace)
        workspace_layout.setContentsMargins(0, 0, 0, 0)
        workspace_layout.setSpacing(0)
        self.sidebar = self._build_sidebar()
        workspace_layout.addWidget(self.sidebar)
        self.stack = QStackedWidget()
        self.dashboard = DashboardView()
        self.inventory_matrix = InventoryMatrixView(
            db, runtime, store_profile_id=store_profile_id, defer_initial_load=True
        )
        effective_storage = storage or StorageConfig.load(ledger_db_path=db.db_path)
        secure_store = SecureStore(
            default_secure_store_path(effective_storage),
            fallback_path=shared_secrets_path,
        )
        studio_preferences = {
            "background_preset": secure_store.get("studio_background_preset") or "AUTO",
            "watermark": secure_store.get("studio_watermark") != "false",
        }
        if runtime is not None:
            runtime.configure_studio_preferences(studio_preferences)
        custom_backgrounds = tuple(
            path.name
            for path in (effective_storage.app_root / "studio_backgrounds").glob("*")
            if path.is_file() and path.suffix.casefold() in {".png", ".jpg", ".jpeg", ".webp"}
        )

        def _make_channel_studio(channel_mode: str) -> StudioWorkspace:
            is_band = channel_mode.strip().upper() == "BAND"
            band_analyze = (
                getattr(runtime, "analyze_band_studio_skus", runtime.analyze_studio_skus)
                if runtime is not None
                else None
            )
            return StudioWorkspace(
                db,
                store_profile_id=store_profile_id,
                channel_mode=channel_mode,
                folder_import=runtime.import_studio_folder if runtime is not None else None,
                analyze_command=(
                    band_analyze
                    if is_band
                    else (runtime.analyze_studio_skus if runtime is not None else None)
                ),
                studio_command=runtime.render_studio_sku if runtime is not None else None,
                tryon_command=(
                    None
                    if is_band
                    else (runtime.render_premium_tryon if runtime is not None else None)
                ),
                lookbook_command=(
                    None
                    if is_band
                    else (
                        runtime.render_openrouter_lookbook
                        if runtime is not None
                        else None
                    )
                ),
                studio_background_command=(
                    runtime.render_studio_with_background if runtime is not None else None
                ),
                studio_background_default=(
                    runtime.studio_background_preset if runtime is not None else "AUTO"
                ),
                custom_backgrounds=custom_backgrounds,
                save_command=runtime.save_studio_sku if runtime is not None else None,
                shot_type_command=(
                    runtime.update_studio_shot_type if runtime is not None else None
                ),
                regroup_command=(runtime.regroup_studio_sku if runtime is not None else None),
                channel_command=(runtime.prepare_channel_listing if runtime is not None else None),
                bunjang_batch_command=(
                    runtime.publish_bunjang_batch if runtime is not None else None
                ),
                bunjang_instant_command=(
                    getattr(runtime, "publish_bunjang_instant", None)
                    if runtime is not None
                    else None
                ),
                hide_bunjang_command=(runtime.hide_bunjang_skus if runtime is not None else None),
                push_bunjang_updates_command=(
                    runtime.push_bunjang_updates if runtime is not None else None
                ),
                set_bunjang_hidden_batch_command=(
                    runtime.set_bunjang_hidden_batch if runtime is not None else None
                ),
                delete_bunjang_remote_command=None,
                record_sale_outcome_command=(
                    runtime.record_manual_sale_outcome if runtime is not None else None
                ),
                band_solo_publish_command=(
                    runtime.enqueue_band_solo_reservations if runtime is not None else None
                ),
                defer_initial_load=True,
            )

        self.bunjang_intake_studio = _make_channel_studio("BUNJANG")
        self.band_intake_studio = _make_channel_studio("BAND")
        self.studio = self.bunjang_intake_studio
        self.exceptions = ExceptionQueueView()
        self.intake = IntakeReviewView()
        self.settings = SettingsView(
            effective_storage,
            secure_store,
            login_command=runtime.open_channel_login if runtime is not None else None,
            reset_ledger_command=(runtime.reset_inventory_ledger if runtime is not None else None),
            clear_ai_cache_command=(runtime.clear_all_ai_caches if runtime is not None else None),
            store_id=store_profile_id,
            defer_login_status=True,
        )
        if runtime is not None:
            set_background_mode = getattr(runtime, "set_chrome_background_mode", None)
            transports = getattr(
                getattr(runtime, "channel_registry", None), "transports", None
            )
            enabled = secure_store.get("chrome_background_mode") == "true"
            if callable(set_background_mode) and callable(transports):
                set_background_mode(enabled)
                self.settings.chrome_background_changed.connect(set_background_mode)
            else:
                runtime.chrome_background_mode = enabled
                self.settings.chrome_background_changed.connect(
                    lambda value: setattr(runtime, "chrome_background_mode", value)
                )
        if runtime is not None and bool(
            getattr(runtime, "force_disable_watermark", False)
        ):
            self.settings.studio_watermark_checkbox.setChecked(False)
            self.settings.studio_watermark_checkbox.setEnabled(False)
            self.settings.studio_watermark_checkbox.setToolTip(
                "이 스토어는 워터마크 없는 설명문만 사용합니다."
            )
        self.settings.bunjang_recovery_requested.connect(
            self._run_bunjang_recovery_import
        )
        self.settings.bunjang_live_crawl_requested.connect(
            self._run_bunjang_live_crawl
        )
        self.settings.band_ledger_import_requested.connect(
            self._run_band_ledger_import
        )
        self.optimization = OptimizationCenter(
            db,
            diagnose_command=(
                runtime.diagnose_bunjang_optimizations if runtime is not None else None
            ),
            forced_diagnose_command=(
                (lambda: runtime.diagnose_bunjang_optimizations(ignore_recent_modified=True))
                if runtime is not None
                else None
            ),
            approve_command=(
                runtime.approve_optimization_proposal if runtime is not None else None
            ),
            approve_all_command=(
                runtime.approve_all_pending_optimization_proposals
                if runtime is not None
                else None
            ),
            reject_command=(runtime.reject_optimization_proposal if runtime is not None else None),
            apply_approved_command=(
                runtime.apply_approved_optimization_proposals if runtime is not None else None
            ),
            approve_band_disposal_command=(
                runtime.approve_band_disposal_reservations if runtime is not None else None
            ),
            defer_initial_load=True,
        )
        self.cashflow = CashflowLiquidationView(db, runtime)
        bunjang_inventory_panel = self.inventory_matrix.take_bunjang_session_tab()
        band_sales_scan = self.inventory_matrix.take_band_session_tab()
        band_reservation_panel = self.cashflow.take_band_reservation_tab()
        self.bunjang_studio = BunjangStudioView(
            db, runtime, store_profile_id, defer_initial_load=True
        )
        self.bunjang_queue = BunjangQueueView(
            db, runtime, defer_initial_load=True
        )
        self.dashboard_hub = DashboardHubView(self.dashboard, self.exceptions)
        self.bunjang_studio_tabs = QTabWidget()
        self.bunjang_studio_tabs.addTab(
            self.bunjang_intake_studio, "📸 촬영 · AI · 누끼 · 번장 등록"
        )
        self.bunjang_studio_tabs.addTab(
            self.bunjang_studio, "🏷 번장 제목 · 가격 · 문구 상세"
        )
        self.bunjang_studio_tabs.currentChanged.connect(
            self._on_bunjang_studio_subtab_changed
        )
        self.bunjang_workspace = BunjangWorkspaceView(
            None,
            bunjang_inventory_panel,
            self.optimization,
            self.cashflow,
            studio_view=self.bunjang_studio_tabs,
            queue_view=self.bunjang_queue,
        )
        self.band_workspace = BandWorkspaceView(
            band_sales_scan,
            band_reservation_panel,
            store_profile_id,
            self.inventory_matrix.band_comment_close_button,
            self.inventory_matrix.band_comment_open_button,
            self.inventory_matrix.band_permission_status_label,
            winner_rows_provider=self.inventory_matrix.confirmed_band_winner_rows,
            post_winner_mentions_command=(
                self._start_band_winner_mentions
                if runtime is not None
                else None
            ),
            studio_view=self.band_intake_studio,
        )
        for tab_widget in (
            self.dashboard_hub,
            self.inventory_matrix.session_tabs,
            self.bunjang_workspace,
            self.band_workspace,
        ):
            tab_widget.tabBar().hide()
        self.stack.addWidget(self.dashboard_hub)
        self.stack.addWidget(QWidget())
        self.stack.addWidget(self.inventory_matrix)
        self.stack.addWidget(self.bunjang_workspace)
        self.stack.addWidget(self.band_workspace)
        self.stack.addWidget(self.settings)
        if show_intake_tab:
            self.stack.addWidget(self.intake)
        workspace_layout.addWidget(self.stack, 1)
        outer.addWidget(workspace, 1)
        self.setCentralWidget(central)
        self.mini_hud = MiniHudOverlay(self)
        self.mini_hud.main_window_requested.connect(self._restore_main_window)
        self.mini_hud.dismissed.connect(
            lambda: self.mini_hud_toggle.setText("📌 미니 HUD")
        )
        self.mini_hud_toggle.clicked.connect(self._toggle_mini_hud)
        if window_flags == Qt.WindowType.Widget:
            self.mini_hud_toggle.setVisible(False)
        self.dashboard.catchup_requested.connect(self._run_catchup)
        self.dashboard.bunjang_sync_list_requested.connect(self._run_bunjang_sync_list)
        self.dashboard.bunjang_sync_sold_requested.connect(self._run_bunjang_sync_sold)
        self.dashboard.bunjang_diagnose_requested.connect(self._run_bunjang_diagnosis)
        self.dashboard.bunjang_apply_dirty_requested.connect(self._run_bunjang_apply_dirty)
        self.dashboard.band_sync_ledger_requested.connect(
            self.inventory_matrix._scan_band_sales
        )
        self.dashboard.band_cleanup_3d_requested.connect(
            self.inventory_matrix._run_cleanup_band_sold_bunjang_3d
        )
        self.dashboard.bunjang_queue_sync_requested.connect(
            self.bunjang_queue._sync_queue
        )
        self.dashboard.dashboard_refresh_requested.connect(self._refresh_all_views_now)
        self.dashboard.optimization_requested.connect(
            lambda: self._open_workspace_tab(3, 3)
        )
        self.dashboard.sku_open_requested.connect(self._open_registered_product)
        self.dashboard.studio_requested.connect(lambda: self._open_workspace_tab(3, 0))
        self.inventory_matrix.open_integrated_requested.connect(self._open_registered_product)
        self.inventory_matrix.open_unified_channel_requested.connect(
            self._open_unified_inventory_channel
        )
        self.inventory_matrix.optimization_requested.connect(
            lambda: self._open_workspace_tab(3, 3)
        )
        self.inventory_matrix.skus_changed.connect(self._refresh_skus_incrementally)
        self.inventory_matrix.status_message.connect(self._show_error)
        self.bunjang_intake_studio.skus_changed.connect(self._refresh_skus_incrementally)
        self.band_intake_studio.skus_changed.connect(self._refresh_skus_incrementally)
        self.bunjang_studio.skus_changed.connect(self._refresh_skus_incrementally)
        self.bunjang_queue.skus_changed.connect(self._refresh_skus_incrementally)
        self.bunjang_studio.status_message.connect(self._show_error)
        self.bunjang_queue.status_message.connect(self._show_error)
        self.exceptions.action_requested.connect(self._handle_exception_action)
        self.intake.intake_requested.connect(self._run_intake)
        self.bunjang_intake_studio.status_message.connect(self._show_error)
        self.band_intake_studio.status_message.connect(self._show_error)
        self.optimization.status_message.connect(self._show_error)
        self.optimization.pending_count_changed.connect(self._set_optimization_pending_count)
        self.optimization.proposals_changed.connect(self._refresh_skus_incrementally)
        self.cashflow.status_message.connect(self._show_error)
        self.cashflow.skus_changed.connect(self._refresh_skus_incrementally)
        self.bunjang_intake_studio.open_bunjang_studio_requested.connect(
            self._open_bunjang_studio_for_sku
        )
        self.band_intake_studio.open_band_studio_requested.connect(
            self._open_band_studio_for_sku
        )
        self.cashflow.band_workspace_requested.connect(
            lambda: self._open_workspace_tab(4, 2)
        )
        self.bunjang_workspace.currentChanged.connect(
            self._on_bunjang_workspace_tab_changed
        )
        self.band_workspace.currentChanged.connect(self._on_band_workspace_tab_changed)
        self.dashboard_hub.currentChanged.connect(
            lambda index: self._on_nested_tab_changed(0, index)
        )
        self.inventory_matrix.session_tabs.currentChanged.connect(
            lambda index: self._on_nested_tab_changed(2, index)
        )
        self.bunjang_workspace.currentChanged.connect(
            lambda index: self._on_nested_tab_changed(3, index)
        )
        self.band_workspace.currentChanged.connect(
            lambda index: self._on_nested_tab_changed(4, index)
        )
        self.dashboard.market_harvest_requested.connect(self._run_market_harvest)
        for task_view in (
            self.bunjang_intake_studio,
            self.band_intake_studio,
            self.inventory_matrix,
            self.optimization,
            self.cashflow,
        ):
            task_view.task_progress.connect(self._update_mini_hud_progress)
            task_view.task_finished.connect(self._clear_mini_hud_task)
        self.settings.status_message.connect(self._show_error)
        self.settings.studio_settings_saved.connect(
            lambda preferences: runtime.configure_studio_preferences(preferences)
            if runtime is not None
            else None
        )
        self.settings.inventory_ledger_reset.connect(self._refresh_after_ledger_reset)
        if runtime is not None:
            self.settings.api_key_saved.connect(
                lambda api_key: runtime.set_openrouter_api_key(api_key)
            )
            self.settings.fal_api_key_saved.connect(
                lambda api_key: runtime.set_fal_api_key(api_key)
            )
        self.settings.db_backup_requested.connect(self._run_db_backup_requested)
        self._select_view(0)
        if show_intake_tab:
            intake_button = QPushButton("📥 신규 사입 출고")
            intake_button.clicked.connect(lambda: self._select_view(6))
            dashboard_layout = self.dashboard.layout()
            if dashboard_layout is not None:
                dashboard_layout.addWidget(intake_button)
            self.intake_nav_button = intake_button
        self._set_optimization_pending_count(self.optimization.optimization_pending_count)

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(5_000)
        self._refresh_timer.timeout.connect(self._refresh_telemetry)
        self._refresh_timer.start()
        self._matrix_refresh_timer = QTimer(self)
        self._matrix_refresh_timer.setInterval(15_000)
        self._matrix_refresh_timer.timeout.connect(self._refresh_matrix_if_idle)
        self._matrix_refresh_timer.start()
        self._damine_comment_timer: QTimer | None = None
        self._damine_comment_retry_after: float = 0.0
        if self.store_profile_id == "damine":
            self._damine_comment_timer = QTimer(self)
            self._damine_comment_timer.setInterval(2_000)
            self._damine_comment_timer.timeout.connect(
                self._run_damine_band_comment_schedule
            )
            self._damine_comment_timer.start()

        existing_coord = getattr(runtime, 'session_coordinator', None)
        self._session_coordinator = (
            existing_coord
            if isinstance(existing_coord, ChannelSessionCoordinator)
            else ChannelSessionCoordinator()
        )
        if runtime is not None and getattr(runtime, 'session_coordinator', None) is None:
            try:
                runtime.session_coordinator = self._session_coordinator
            except Exception:
                pass
        self._clockwork_engine: AutonomousClockworkEngine | None = None
        self._clockwork_worker: _ClockworkWorker | None = None
        self._clockwork_timer: QTimer | None = None
        self._clockwork_status_text: str = ""
        if runtime is not None and prewarm_cdp:
            grace_sec = 135 if self.store_profile_id == "damine" else 90
            self._clockwork_engine = AutonomousClockworkEngine(
                db,
                runtime,
                store_profile_id=self.store_profile_id,
                startup_grace_sec=grace_sec,
                session_coordinator=self._session_coordinator,
            )
            self._clockwork_timer = QTimer(self)
            self._clockwork_timer.setInterval(5_000)
            self._clockwork_timer.timeout.connect(self._tick_clockwork_engine)
            self._clockwork_timer.start()
            self._sync_clockwork_dashboard_gauge()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        self.session_attention.connect(self._on_session_attention)
        if runtime is not None:
            adapter = runtime.channel_registry.get(ChannelCode.BUNJANG, "default")
            transport = adapter.transport
            if hasattr(transport, "bring_to_foreground"):
                transport.attention_callback = self.session_attention.emit
                if prewarm_cdp:
                    self._prewarm_delay_timer = QTimer(self)
                    self._prewarm_delay_timer.setSingleShot(True)
                    # Stagger Damine prewarm by 5s to avoid startup CPU/disk contention.
                    delay_ms = 9_000 if self.store_profile_id == "damine" else 4_000
                    self._prewarm_delay_timer.setInterval(delay_ms)
                    self._prewarm_delay_timer.timeout.connect(
                        lambda t=transport, rt=runtime: self._start_background_bunjang_prewarm(
                            t, rt
                        )
                    )
                    self._prewarm_delay_timer.start()
            if secure_store.get("db_backup_enabled") != "false":
                self._db_backup_delay_timer = QTimer(self)
                self._db_backup_delay_timer.setSingleShot(True)
                self._db_backup_delay_timer.setInterval(15_000)
                self._db_backup_delay_timer.timeout.connect(
                    lambda: self._start_db_backup(force=False)
                )
                self._db_backup_delay_timer.start()

    def _prewarm_inventory_matrix(self) -> None:
        """Pre-load the inventory matrix in the background right after boot."""
        if getattr(self.inventory_matrix, "_initial_load_done", False):
            return
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix.reload()

    def _run_db_backup_requested(self, force: bool) -> None:
        self._start_db_backup(force=force)

    def _start_db_backup(self, *, force: bool) -> None:
        runtime = self._runtime
        if runtime is None:
            self.settings.set_db_backup_status("백업 서비스가 연결되지 않았습니다.")
            return
        if self._db_backup_task is not None:
            if force:
                self._show_error("원장 DB 백업이 이미 진행 중입니다.")
            return
        self.settings.db_backup_now_button.setEnabled(False)
        if force:
            self.settings.set_db_backup_status("원장 DB 백업을 진행 중입니다…")
        task = _RuntimeTask(
            lambda _report: runtime.run_db_backup(force=force),
            self,
            "원장 DB 백업 중…",
        )
        self._db_backup_task = task
        task.completed.connect(partial(self._finish_db_backup, force))
        task.finished.connect(task.deleteLater)
        task.start()

    def _finish_db_backup(
        self, force: bool, succeeded: bool, result: object
    ) -> None:
        self._db_backup_task = None
        self.settings.db_backup_now_button.setEnabled(True)
        if not succeeded:
            message = f"원장 DB 백업 실패: {result}"
            logger.error(message)
            self.settings.set_db_backup_status(message)
            if force:
                self._show_error(message)
            return
        if result is None:
            self.settings.set_db_backup_status("오늘 백업이 이미 완료되어 건너뛰었습니다.")
            return
        if not isinstance(result, LedgerBackupResult):
            logger.error("Unexpected ledger backup result: %r", result)
            return
        size_mb = result.size_bytes / (1024 * 1024)
        destination = "로컬 폴백" if result.used_fallback else "Google Drive"
        message = (
            f"백업 완료 · {result.created_at_kst:%Y-%m-%d %H:%M:%S} KST · "
            f"{size_mb:.2f} MB · {destination}\n{result.backup_path}"
        )
        self.settings.set_db_backup_status(message)
        logger.info("Ledger DB backup completed: %s", result.backup_path)
        if force:
            self._show_error(message.replace("\n", " · "))

    def _build_master_bar(self) -> QWidget:
        bar = QFrame()
        bar.setFixedHeight(44)
        bar.setStyleSheet("background: #15171C; border-bottom: 1px solid #262A34;")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(14, 2, 12, 2)
        layout.setSpacing(7)

        brand = QLabel("99 OS")
        brand.setStyleSheet("font-size: 15px; font-weight: 800; color: #10B981;")
        layout.addWidget(brand)
        layout.addSpacing(6)

        self.budget_labels: dict[str, QLabel] = {}
        self.budget_bars: dict[str, QProgressBar] = {}
        for bucket, title in (("intake", "IN"), ("ops", "OPS")):
            label = QLabel(f"{title} $0/$5")
            label.setMinimumWidth(68)
            label.setStyleSheet("font-size: 10px; color: #9CA3AF;")
            gauge = QProgressBar()
            gauge.setRange(0, 100)
            gauge.setValue(0)
            gauge.setTextVisible(False)
            gauge.setFixedWidth(58)
            gauge.setFixedHeight(6)
            self.budget_labels[bucket] = label
            self.budget_bars[bucket] = gauge
            layout.addWidget(label)
            layout.addWidget(gauge)
        layout.addSpacing(8)
        self.gpu_label = QLabel("RTX 5060 Ti · GPU 0% · 0/16,384 MB")
        self.gpu_label.setStyleSheet("font-size: 11px;")
        layout.addWidget(self.gpu_label)
        self.game_yield_label = QLabel("🎮 게임 양보중")
        self.game_yield_label.setStyleSheet("color: #F59E0B; font-size: 11px; font-weight: 700;")
        self.game_yield_label.setVisible(False)
        layout.addWidget(self.game_yield_label)
        layout.addSpacing(5)
        self.channel_status_label = QLabel("CH")
        self.channel_status_label.setStyleSheet("font-size: 11px; color: #9CA3AF;")
        layout.addWidget(self.channel_status_label)
        self.health_signals: list[HealthSignal] = []
        for _ in range(2):
            signal = HealthSignal(MUTED)
            self.health_signals.append(signal)
            layout.addWidget(signal)
        layout.addStretch(1)
        self.force_stop_button = QPushButton("⏹ 작업 중지")
        self.force_stop_button.setFixedHeight(30)
        self.force_stop_button.setToolTip("현재 실행 중인 모든 백그라운드 작업을 강제 중지합니다.")
        self.force_stop_button.setStyleSheet(
            "QPushButton {"
            " background: #7F1D1D; color: #FEE2E2; border: 1px solid #DC2626;"
            " border-radius: 6px; padding: 0 12px; font-weight: 700; font-size: 12px;"
            "}"
            "QPushButton:hover { background: #B91C1C; }"
            "QPushButton:disabled {"
            " background: #1F2430; color: #6B7280; border: 1px solid #2D3342;"
            "}"
        )
        self.force_stop_button.setEnabled(False)
        self.force_stop_button.clicked.connect(self._force_stop_active_tasks)
        layout.addWidget(self.force_stop_button)
        self.mini_hud_toggle = QPushButton("📌 미니 HUD")
        self.mini_hud_toggle.setFixedHeight(30)
        self.mini_hud_toggle.setProperty("variant", "subtle")
        layout.addWidget(self.mini_hud_toggle)
        return bar

    def _build_sidebar(self) -> QWidget:
        sidebar = QFrame()
        sidebar.setFixedWidth(224)
        sidebar.setStyleSheet("background: #111318; border-right: 1px solid #262A34;")
        self.sidebar_layout = QVBoxLayout(sidebar)
        self.sidebar_layout.setContentsMargins(8, 14, 8, 12)
        self.sidebar_layout.setSpacing(5)
        self.nav_buttons: list[QPushButton] = []
        self.nav_stack_indices = (0, 2, 3, 4, 5)
        self.nav_groups: list[AccordionNavGroup] = []
        band_subcategories = (
            ("밴드 작업실", 0),
            ("30일 게시 · 판매확정", 1),
            ("예약 · 로테이션", 2),
        )
        if self.store_profile_id == "damine":
            band_subcategories += (("9시 마감 · 권한", 3),)
        sections: tuple[
            tuple[str, tuple[tuple[str, int, tuple[tuple[str, int], ...]], ...]], ...
        ] = (
            (
                "OS 코어",
                (
                    (
                        "📊 관제 대시보드",
                        0,
                        (("운영 개요", 0), ("⚠ 예외 승인함 (0)", 1)),
                    ),
                    (
                        "📦 통합 관리",
                        2,
                        (("전체 재고", 0), ("판매완료 · 숨김 대조", 1)),
                    ),
                ),
            ),
            (
                "판매 채널",
                (
                    (
                        "⚡ 번개장터",
                        3,
                        (
                            ("번장 작업실", 0),
                            ("⏳ 등록 대기열", 1),
                            ("상품 · 동기화", 2),
                            ("가격 · 노출 최적화", 3),
                            ("번장 급매 · 복구", 4),
                        ),
                    ),
                    (
                        "🟢 네이버밴드",
                        4,
                        band_subcategories,
                    ),
                ),
            ),
            ("시스템", (("⚙ 설정 · 로그인", 5, ()),)),
        )
        for section, entries in sections:
            section_label = QLabel(section)
            section_label.setStyleSheet("color: #7C8494; font-size: 10px; font-weight: 700;")
            self.sidebar_layout.addWidget(section_label)
            for title, stack_index, subcategories in entries:
                group = AccordionNavGroup(
                    title,
                    sidebar,
                    expandable=bool(subcategories),
                )
                self.nav_groups.append(group)
                self.nav_buttons.append(group.header_button)
                self.sidebar_layout.addWidget(group)
                if subcategories:
                    for sub_title, tab_index in subcategories:
                        group.add_subcategory(
                            sub_title,
                            lambda target_stack=stack_index, target_tab=tab_index: (
                                self._open_workspace_tab(target_stack, target_tab)
                            ),
                        )
                    group.headerClicked.connect(
                        lambda selected, expanded, target_stack=stack_index: (
                            self._on_sidebar_group_header_clicked(
                                selected, target_stack, expanded
                            )
                        )
                    )
                    group.expansionRequested.connect(
                        self._on_sidebar_group_expansion_requested
                    )
                else:
                    group.headerClicked.connect(
                        lambda _selected, _expanded, target_stack=stack_index: (
                            self._select_view(target_stack)
                        )
                    )
        self.sidebar_layout.addStretch(1)
        return sidebar

    def _select_menu(self, menu_index: int) -> None:
        if not 0 <= menu_index < len(self.nav_stack_indices):
            return
        stack_index = self.nav_stack_indices[menu_index]
        group = self.nav_groups[menu_index]
        if group.has_subcategories:
            self._open_workspace_tab(stack_index, 0)
        else:
            self._select_view(stack_index)

    def _on_sidebar_group_header_clicked(
        self,
        group: AccordionNavGroup,
        stack_index: int,
        expanded: bool,
    ) -> None:
        if expanded:
            self._open_workspace_tab(stack_index, 0)

    def _on_sidebar_group_expansion_requested(
        self, expanded_group: AccordionNavGroup
    ) -> None:
        for group in self.nav_groups:
            if group is not expanded_group:
                group.set_expanded(False)

    def _open_workspace_tab(self, stack_index: int, tab_index: int) -> None:
        if stack_index == 2:
            workspace: QWidget = self.inventory_matrix.session_tabs
        else:
            workspace = self.stack.widget(stack_index)
        if isinstance(workspace, QTabWidget) and 0 <= tab_index < workspace.count():
            workspace.setCurrentIndex(tab_index)
        self._select_view(stack_index)

    def _on_nested_tab_changed(self, stack_index: int, _tab_index: int) -> None:
        if self.stack.currentIndex() == stack_index:
            self._sync_sidebar_selection(stack_index)

    def _sync_sidebar_selection(self, stack_index: int) -> None:
        if stack_index == 6:
            active_menu = 0
        else:
            active_menu = next(
                (
                    menu_index
                    for menu_index, target_index in enumerate(self.nav_stack_indices)
                    if target_index == stack_index
                ),
                -1,
            )
        for group_index, group in enumerate(self.nav_groups):
            active = group_index == active_menu
            group.set_active(active)
            if not active:
                group.set_active_subcategory(None)
                continue
            if not group.has_subcategories:
                group.set_active_subcategory(None)
                continue
            tab_index = self._current_nested_tab_index(stack_index)
            group.set_expanded(True)
            if tab_index is None or tab_index >= len(group.sub_buttons):
                group.set_active_subcategory(None)
            else:
                group.set_active_subcategory(tab_index)

    def _current_nested_tab_index(self, stack_index: int) -> int | None:
        if stack_index == 0:
            return self.dashboard_hub.currentIndex()
        if stack_index == 2:
            return self.inventory_matrix.session_tabs.currentIndex()
        if stack_index == 3:
            return self.bunjang_workspace.currentIndex()
        if stack_index == 4:
            return self.band_workspace.currentIndex()
        return None

    def _start_background_bunjang_prewarm(
        self, transport: object, runtime: object
    ) -> None:
        if self._prewarm_thread is not None and self._prewarm_thread.isRunning():
            return
        warm_cmd = getattr(runtime, "warm_bunjang_role_tabs", None)
        warm_band_cmd = getattr(runtime, "warm_band_sessions", None)
        store_label = "다미네옷가게" if self.store_profile_id == "damine" else "나인티나인"
        self._prewarm_thread = _SessionPrewarmTask(
            transport,
            self,
            warm_role_tabs=warm_cmd if callable(warm_cmd) else None,
            warm_band_sessions=warm_band_cmd if callable(warm_band_cmd) else None,
            store_label=store_label,
        )
        self._prewarm_thread.completed.connect(self._on_prewarm_completed)
        self._prewarm_thread.start()

    def _refresh_all_views_now(self, *_args: object) -> None:
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix._reload_bunjang_session()
            self.inventory_matrix._refresh_band_sold_table()
            if self.stack.currentWidget() is self.inventory_matrix:
                self.inventory_matrix.reload()
        if getattr(self.bunjang_intake_studio, "_initial_load_done", False):
            self.bunjang_intake_studio.refresh()
        if getattr(self.band_intake_studio, "_initial_load_done", False):
            self.band_intake_studio.refresh()
        if getattr(self.bunjang_studio, "_initial_load_done", False):
            self.bunjang_studio.refresh()
        self.bunjang_queue.refresh()
        ts = kst_now().strftime("%H:%M:%S")
        msg = f"전체 현황 새로고침 완료 ({ts})"
        if hasattr(self.dashboard, "command_status_label"):
            self.dashboard.command_status_label.setText(msg)
        self._show_error(msg)

    def _on_bunjang_studio_subtab_changed(self, subtab_index: int) -> None:
        if subtab_index == 0:
            self.bunjang_intake_studio.refresh()
        elif subtab_index == 1:
            self.bunjang_studio.refresh()

    def _open_bunjang_studio_for_sku(self, sku_id: str) -> None:
        self._open_workspace_tab(3, 0)
        self.bunjang_studio_tabs.setCurrentIndex(1)
        if sku_id:
            self.bunjang_studio.select_sku_by_id(sku_id)

    def _open_band_studio_for_sku(self, sku_id: str) -> None:
        self._open_workspace_tab(4, 0)
        self.band_intake_studio.refresh()

    def _on_bunjang_workspace_tab_changed(self, tab_index: int) -> None:
        if self.stack.currentWidget() is not self.bunjang_workspace:
            return
        if tab_index == 0:
            self._on_bunjang_studio_subtab_changed(
                self.bunjang_studio_tabs.currentIndex()
            )
        elif tab_index == 1:
            self.bunjang_queue.refresh()
        elif tab_index == 2:
            self.inventory_matrix._reload_bunjang_session()
        elif tab_index == 3:
            self.optimization.refresh()
        elif tab_index == 4:
            self.cashflow.reload()

    def _on_band_workspace_tab_changed(self, tab_index: int) -> None:
        if self.stack.currentWidget() is not self.band_workspace:
            return
        if tab_index == 0:
            self.band_intake_studio.refresh()
        elif tab_index == 1:
            self.inventory_matrix._refresh_band_sold_table()
        elif tab_index == 2:
            self.cashflow._refresh_band_candidates()

    def _toggle_mini_hud(self) -> None:
        if self.mini_hud.isVisible():
            self.mini_hud.hide()
            self.mini_hud_toggle.setText("📌 미니 HUD")
        else:
            self.mini_hud.show()
            self.mini_hud_toggle.setText("📌 미니 HUD 끄기")

    def _restore_main_window(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _on_session_attention(self, message: str) -> None:
        self._show_error(message)

    def _on_prewarm_completed(self, succeeded: bool, message: str) -> None:
        if succeeded:
            self._show_error(message)
        else:
            logger.warning("%s", message)

    def _set_optimization_pending_count(self, count: int) -> None:
        if hasattr(self, "bunjang_workspace"):
            self.bunjang_workspace.setTabText(
                3, f"📈 가격 · 노출 최적화 ({max(0, count)})"
            )

    def _set_exception_count(self, count: int) -> None:
        safe_count = max(0, count)
        self.dashboard_hub.set_exception_count(safe_count)
        self.nav_groups[0].set_header_label(
            f"📊 관제 대시보드 (⚠{safe_count})"
            if safe_count > 0
            else "📊 관제 대시보드"
        )
        self.nav_groups[0].set_subcategory_label(
            1, f"⚠ 예외 승인함 ({safe_count})"
        )

    def _prepare_channel_listing(self, sku_id: str, channel: str) -> None:
        if self._runtime is None:
            self._show_error("채널 준비 서비스가 연결되지 않았습니다.")
            return
        try:
            self._show_error(self._runtime.prepare_channel_listing(sku_id, channel))
        except Exception as exc:
            self._show_error(f"{type(exc).__name__}: {exc}")

    def _select_view(self, index: int) -> None:
        if index == 1:
            self._open_workspace_tab(3, 0)
            return
        self.stack.setCurrentIndex(index)
        snapshot = self._latest_snapshot
        if snapshot is not None and not self._bulk_work_running():
            if index == 0:
                self._bind_dashboard_snapshot(snapshot)
            self._bind_exception_snapshot(snapshot.exceptions)
        elif index == 2 and not self.inventory_matrix.has_running_task():
            self.inventory_matrix.reload()
        elif index == 3:
            self._on_bunjang_workspace_tab_changed(
                self.bunjang_workspace.currentIndex()
            )
        elif index == 4:
            self._on_band_workspace_tab_changed(self.band_workspace.currentIndex())
        elif index == 5 and not getattr(self.settings, "_login_status_loaded", True):
            self._refresh_settings_login_statuses_async()
        self._sync_sidebar_selection(index)

    def _refresh_settings_login_statuses_async(self) -> None:
        if self._login_status_task is not None and self._login_status_task.isRunning():
            return
        task = _RuntimeTask(
            lambda _report: self.settings.collect_login_statuses(),
            self,
            "채널 로그인 상태 확인 중…",
        )
        self._login_status_task = task
        task.completed.connect(self._finish_settings_login_statuses)
        task.finished.connect(task.deleteLater)
        task.start()

    def _finish_settings_login_statuses(self, succeeded: bool, result: object) -> None:
        self._login_status_task = None
        if succeeded and isinstance(result, dict):
            self.settings.apply_login_statuses(result)

    def _refresh_telemetry(self) -> None:
        """Ask the reader worker for a snapshot; in-flight ticks are dropped."""
        self._sync_force_stop_button()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)

    def _bulk_work_running(self) -> bool:
        bunjang_task = self._bunjang_task
        cashflow = getattr(self, "cashflow", None)
        return bool(
            self.bunjang_intake_studio.has_running_task()
            or self.band_intake_studio.has_running_task()
            or self.optimization.has_running_task()
            or (cashflow is not None and cashflow.has_running_task())
            or bunjang_task is not None
            or self._band_permission_task is not None
        )

    def _refresh_matrix_if_idle(self) -> None:
        """Avoid reloading the large matrix while hidden or while work is active."""
        if self.stack.currentWidget() is not self.inventory_matrix:
            return
        if self._bulk_work_running() or self.inventory_matrix.has_running_task():
            return
        self.inventory_matrix.reload()

    def _bind_snapshot(self, payload: object) -> None:
        if not isinstance(payload, MissionControlSnapshot):
            return
        snapshot = payload
        self._latest_snapshot = snapshot
        if not self._bulk_work_running():
            current_view = self.stack.currentIndex()
            if current_view == 0:
                self._bind_dashboard_snapshot(snapshot)
            self._bind_exception_snapshot(snapshot.exceptions)
        for bucket in ("intake", "ops"):
            item = snapshot.budget(bucket)
            self.budget_labels[bucket].setText(
                f"{'IN' if bucket == 'intake' else 'OPS'} "
                f"${item.spent_usd:.2f}/${item.limit_usd:.0f}"
            )
            gauge = self.budget_bars[bucket]
            gauge.setValue(item.utilization_percent)
            tint = (
                ERROR
                if item.mode == "BLOCKED_100"
                else WARNING
                if item.mode == "DEGRADED_80"
                else "#f4f4f5"
            )
            if gauge.property("chunk_tint") != tint:
                gauge.setProperty("chunk_tint", tint)
                gauge.setStyleSheet(
                    f"QProgressBar::chunk {{ background-color: {tint}; border-radius: 4px; }}"
                )
        self.gpu_label.setText(format_gpu_label(snapshot))
        self.game_yield_label.setVisible(snapshot.gpu_external_busy)
        self.gpu_label.setStyleSheet(
            f"color: {WARNING};" if snapshot.gpu_external_busy else ""
        )
        health_colors = {
            "success": SUCCESS,
            "warning": WARNING,
            "error": ERROR,
            "idle": MUTED,
        }
        channel_names = {
            "bunjang": "번개장터",
            "fruits": "후루츠",
            "band": "밴드",
        }
        active_channel_health = [
            state for state in snapshot.channel_health if state.channel_code != "fruits"
        ]
        for signal, state in zip(self.health_signals, active_channel_health, strict=False):
            signal.set_color(health_colors.get(state.status, MUTED))
            status_text = {
                "success": "정상 동기화",
                "warning": "보류",
                "error": "오류 확인 필요",
                "idle": "미설정 또는 대기",
            }.get(state.status, "상태 미확인")
            signal.setToolTip(
                f"{channel_names.get(state.channel_code, state.channel_code)} · {status_text}\n"
                f"활성 {state.active_count}건 / 동기화 {state.synced_count}건 / "
                f"대기 {state.pending_count}건 / 오류 {state.error_count}건"
            )
        channel_status_labels = {
            "success": "정상 동기화",
            "warning": "보류",
            "error": "오류 확인 필요",
            "idle": "미설정 또는 대기",
        }
        channel_status = " · ".join(
            f"{channel_names.get(state.channel_code, state.channel_code)}: "
            f"{channel_status_labels.get(state.status, '상태 미확인')}"
            for state in active_channel_health
        )
        self.channel_status_label.setToolTip(channel_status or "연결된 채널 없음")
        double_sale_warns = (
            self._clockwork_engine.count_double_sale_warnings()
            if self._clockwork_engine is not None
            else 0
        )
        self._set_exception_count(len(snapshot.exceptions) + double_sale_warns)
        self._set_optimization_pending_count(
            snapshot.business.optimization_pending_count
        )
        self.mini_hud.update_state(
            gpu_util_pct=snapshot.gpu_util_pct,
            game_yielding=snapshot.gpu_external_busy,
            daily_sales_krw=snapshot.business.daily_revenue_krw,
            pending_proposals=snapshot.business.optimization_pending_count,
        )

    def _bind_dashboard_snapshot(self, snapshot: MissionControlSnapshot) -> None:
        """Render nontrivial dashboard widgets only while that tab is visible."""
        self.dashboard.bind(snapshot)
        self.dashboard.set_market_warehouse_summary(
            snapshot.market_warehouse_total, snapshot.market_warehouse_sold
        )

    def _bind_exception_snapshot(self, entries: tuple[ExceptionItem, ...]) -> None:
        """Avoid recreating the exception list on unchanged background snapshots."""
        if entries == self._bound_exceptions:
            return
        self.exceptions.bind(entries)
        self._bound_exceptions = entries
        self._exception_items = {item.item_id: item for item in entries}

    def _handle_exception_action(self, item_id: str, action: str, payload: object) -> None:
        if action == "release_all_unlisted":
            released = 0
            failures: list[str] = []
            bulk_entries = tuple(self._exception_items.values())
            # Process outbox jobs first: releasing one can also remove its
            # reconciled channel listing. Remaining independent listings follow.
            ordered_entries = sorted(
                bulk_entries,
                key=lambda item: 0 if item.kind == "outbox" else 1,
            )
            for bulk_entry in ordered_entries:
                if (
                    not bulk_entry.reconcile_required
                    or bulk_entry.kind not in {"listing", "outbox"}
                    or bulk_entry.channel_code is None
                ):
                    continue
                if bulk_entry.kind == "outbox" and bulk_entry.job_id is None:
                    continue
                if bulk_entry.kind == "listing" and bulk_entry.listing_id is None:
                    continue
                if (
                    bulk_entry.kind == "listing"
                    and ListingRepository(self._db).get_listing(bulk_entry.listing_id or "") is None
                ):
                    continue
                try:
                    SkuRepository(self._db).release_unlisted_reconcile(
                        bulk_entry.sku_id,
                        ChannelCode(bulk_entry.channel_code),
                        listing_id=(
                            bulk_entry.listing_id if bulk_entry.kind == "listing" else None
                        ),
                        job_id=(bulk_entry.job_id if bulk_entry.kind == "outbox" else None),
                        actor="mission_control_hud_bulk_release",
                    )
                    released += 1
                except ValueError as exc:
                    failures.append(str(exc))
            self.studio.refresh()
            suffix = f" · 미처리 {len(failures)}건" if failures else ""
            self._show_error(f"미등록 출고 보류 전체 해제 · {released}건{suffix}")
            self._refresh_after_command()
            return
        entry = self._exception_items.get(item_id)
        if entry is None:
            self._refresh_after_command()
            return
        try:
            if action in {"confirm_sold", "confirm_bid"}:
                price: int | None
                if action == "confirm_bid":
                    if isinstance(payload, bool) or not isinstance(payload, int):
                        raise ValueError("낙찰가는 정수 KRW여야 합니다.")
                    price = payload
                else:
                    price = entry.price_krw
                if price is None:
                    raise ValueError("확정 가능한 판매가가 없습니다.")
                channel = ChannelCode(entry.channel_code or "band")
                self._uow.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=entry.sku_id,
                        sold_channel=channel,
                        final_sold_price=price,
                        actor="mission_control_hud",
                        sold_account_id="default",
                        winning_listing_id=entry.listing_id,
                        sold_reference_url=(
                            next(
                                (
                                    part
                                    for part in entry.evidence.splitlines()
                                    if part.startswith("http")
                                ),
                                None,
                            )
                        ),
                        price_source="HUD_MANUAL_CONFIRMATION",
                        winning_bidder_name=(
                            entry.evidence.splitlines()[0]
                            if entry.kind == "bid" and entry.evidence
                            else ""
                        ),
                        winning_comment_text=(
                            entry.evidence.splitlines()[1]
                            if entry.kind == "bid" and len(entry.evidence.splitlines()) > 1
                            else ""
                        ),
                    )
                )
            elif action == "requeue":
                if entry.job_id is None:
                    raise ValueError("복구할 outbox job이 없습니다.")
                self._outbox.requeue_for_reconcile(entry.job_id)
            elif action == "release_unlisted":
                if not entry.reconcile_required or entry.channel_code is None:
                    raise ValueError("미등록 확인이 가능한 출고 보류 항목이 아닙니다.")
                SkuRepository(self._db).release_unlisted_reconcile(
                    entry.sku_id,
                    ChannelCode(entry.channel_code),
                    listing_id=entry.listing_id,
                    job_id=entry.job_id,
                    actor="mission_control_hud",
                )
                self.studio.refresh()
            else:
                raise ValueError(f"지원하지 않는 명령: {action}")
        except (ValueError, InventoryAlreadyLockedError, RuntimeError) as exc:
            self._show_error(f"{type(exc).__name__}: {exc}")
        finally:
            self._refresh_after_command()

    def _run_catchup(self) -> None:
        if self._catchup_command is None:
            self._show_error("Catch-up orchestrator가 연결되지 않았습니다.")
            return
        try:
            self._catchup_command()
        except Exception as exc:
            self._show_error(f"{type(exc).__name__}: {exc}")
        finally:
            self._refresh_after_command()

    def _start_bunjang_task(
        self,
        label: str,
        operation: Callable[[], object],
        handler: Callable[[object], None],
        *,
        progress_operation: Callable[[ProgressReporter], object] | None = None,
    ) -> None:
        if self._bunjang_task is not None:
            QMessageBox.information(
                self,
                "작업 진행 중",
                "현재 번개장터 작업이 끝난 뒤 다시 시도해 주세요.",
            )
            return
        if self._runtime is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개장터 운영 서비스가 연결되지 않았습니다.",
            )
            return
        for button in self.dashboard.operation_buttons:
            button.setEnabled(False)
        self._show_error(label)
        def execute(report: ProgressReporter) -> object:
            if progress_operation is not None:
                return progress_operation(report)
            return operation()

        scope = "both" if ("밴드" in label and "번장" in label) else (
            "band" if "밴드" in label else "bunjang"
        )
        task = _RuntimeTask(
            execute,
            self,
            label,
            session_coordinator=self._session_coordinator,
            channel_scope=scope,
        )
        self._bunjang_task = task
        self._bunjang_task_handler = handler
        self._bunjang_task_label = label
        task.progress.connect(self.dashboard.show_command_progress)
        task.progress.connect(self._update_mini_hud_progress)
        task.completed.connect(self._finish_bunjang_task)
        task.finished.connect(task.deleteLater)
        self._sync_force_stop_button(force_enabled=True)
        task.start()

    def _finish_bunjang_task(self, succeeded: bool, result: object) -> None:
        self._bunjang_task = None
        self.dashboard.clear_command_progress()
        self.mini_hud.update_state(
            progress_label="대기 중",
            task_detail="실행 중인 백그라운드 작업이 없습니다.",
            progress_value=0,
            progress_total=0,
        )
        for button in self.dashboard.operation_buttons:
            button.setEnabled(True)
        self.settings.bunjang_recovery_button.setEnabled(True)
        self.settings.bunjang_live_crawl_button.setEnabled(True)
        self.settings.band_ledger_import_button.setEnabled(True)
        if not succeeded:
            self._bunjang_task_handler = None
            self._bunjang_task_label = ""
            prompt_open_failed_session(
                self,
                self._runtime,
                channel="bunjang",
                title="번개 운영 작업 실패",
                error_text=str(result),
            )
            return
        handler = self._bunjang_task_handler
        self._bunjang_task_handler = None
        payload = result if isinstance(result, dict) else {}
        failed_count = int(payload.get("failed_count", 0) or 0)
        if failed_count > 0:
            prompt_open_failed_session(
                self,
                self._runtime,
                channel="bunjang",
                title="번개 운영 작업 일부 실패",
                error_text=f"실패 {failed_count}건",
            )
        elif any(
            token in self._bunjang_task_label
            for token in ("동기화", "미반영", "반영")
        ):
            self._mark_session_verified("bunjang", "default")
        self._bunjang_task_label = ""
        if handler is not None:
            try:
                handler(result)
            except Exception as exc:
                self._show_error(f"{type(exc).__name__}: {exc}")
        self._refresh_after_command()

    def _refresh_skus_incrementally(self, payload: object) -> None:
        """Propagate local ledger changes cleanly across all 3 core views."""
        requested = _sku_ids_from_payload(payload)
        if requested:
            self.inventory_matrix.refresh_sku_ids(requested)
            self.optimization.refresh_for_skus(requested)
        self.inventory_matrix._reload_bunjang_session()
        self.inventory_matrix._refresh_band_sold_table()
        if getattr(self.bunjang_studio, "_initial_load_done", False):
            self.bunjang_studio.refresh()
        if getattr(self.band_intake_studio, "_initial_load_done", False):
            self.band_intake_studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)

    def _band_comment_completed_dates(self) -> dict[str, str]:
        """Read today's checkpoint dates for the Damine comment schedule."""
        repository = CheckpointRepository(self._db)
        completed: dict[str, str] = {}
        for key in (DAMINE_BAND_COMMENT_CLOSE_KEY, DAMINE_BAND_COMMENT_OPEN_KEY):
            checkpoint = repository.get_checkpoint(key)
            if checkpoint is not None and checkpoint.last_planned_for_date:
                completed[key] = str(checkpoint.last_planned_for_date)
        return completed

    def _run_damine_band_comment_schedule(self) -> None:
        """Pre-arm at 20:57:30/21:27:30 and fire at exact 21:00:00.000 / 21:30:00.000."""
        if self.store_profile_id != "damine" or self._runtime is None:
            return
        if self._band_permission_task is not None:
            return
        import time as _time

        if _time.monotonic() < getattr(self, "_damine_comment_retry_after", 0.0):
            return
        # Never let Bunjang tasks block Damine's top-priority 21:00 Band close.
        plan = damine_band_comment_plan(
            kst_now(), self._band_comment_completed_dates()
        )
        if plan is None:
            return
        checkpoint_key, target_label, execute_at_kst = plan
        command = getattr(self._runtime, "set_band_comment_permission", None)
        if not callable(command):
            return
        bg_mode = bool(getattr(self._runtime, "chrome_background_mode", False))
        task_label = (
            f"밴드 {execute_at_kst.strftime('%H:%M:%S')} 정각 장전 · {target_label}"
            if execute_at_kst is not None
            else f"밴드 댓글 권한 자동 변경 · {target_label}"
        )
        task = _RuntimeTask(
            lambda report: command(
                target_label,
                background=bg_mode,
                execute_at_kst=execute_at_kst,
                progress_callback=report,
            ),
            self,
            task_label,
            session_coordinator=self._session_coordinator,
            channel_scope="band",
        )
        self._band_permission_task = task
        task.progress.connect(self._on_damine_band_comment_progress)
        task.completed.connect(
            partial(
                self._finish_damine_band_comment_task,
                checkpoint_key,
                target_label,
            )
        )
        task.finished.connect(task.deleteLater)
        task.start()

    def _on_damine_band_comment_progress(
        self, _done: int, _total: int, message: str
    ) -> None:
        if not message:
            return
        label = getattr(self.inventory_matrix, "band_permission_status_label", None)
        if label is not None:
            label.setText(message)
        self.statusBar().showMessage(message, 3_000)

    def _start_band_winner_mentions(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Run manually confirmed winner comments away from the HUD thread."""
        if self.store_profile_id != "damine" or self._runtime is None:
            return
        if self._band_winner_mention_task is not None:
            self._show_error("낙찰자 댓글 등록 작업이 이미 실행 중입니다.")
            return
        command = getattr(self._runtime, "post_band_winner_mentions", None)
        if not callable(command):
            self._show_error("낙찰자 댓글 등록 런타임을 사용할 수 없습니다.")
            return
        selected_rows = tuple(dict(row) for row in rows)
        task = _RuntimeTask(
            lambda _report: command(selected_rows, account_id="default"),
            self,
            "다미네 밴드 낙찰자 댓글 등록 중...",
            session_coordinator=self._session_coordinator,
            channel_scope="band",
        )
        self._band_winner_mention_task = task
        task.completed.connect(self._finish_band_winner_mentions)
        task.finished.connect(task.deleteLater)
        task.start()

    def _finish_band_winner_mentions(
        self, succeeded: bool, result: object
    ) -> None:
        self._band_winner_mention_task = None
        if not succeeded:
            self._show_error(f"낙찰자 @멘션 댓글 등록 실패: {result}")
            return
        results = tuple(result) if isinstance(result, (tuple, list)) else ()
        posted = sum(getattr(item, "status", "") == "POSTED" for item in results)
        failed = sum(getattr(item, "status", "") == "FAILED" for item in results)
        skipped = sum(getattr(item, "status", "") == "SKIPPED" for item in results)
        message = (
            f"다미네 낙찰자 댓글 처리 완료 · 등록 {posted}건 · "
            f"실패 {failed}건 · 제외 {skipped}건"
        )
        if failed:
            self._show_error(message)
        else:
            self.statusBar().showMessage(message, 10_000)

    def _finish_damine_band_comment_task(
        self,
        checkpoint_key: str,
        target_label: str,
        succeeded: bool,
        result: object,
    ) -> None:
        """Persist today's checkpoint and surface the automatic result."""
        self._band_permission_task = None
        now = kst_now()
        detail: dict[str, Any] = {"permission": target_label}
        import time as _time

        if succeeded and isinstance(result, dict):
            detail["changed"] = bool(result.get("changed"))
            detail["already_set"] = bool(result.get("already_set"))
            if result.get("fired_at_kst"):
                detail["fired_at_kst"] = str(result["fired_at_kst"])
            if result.get("verified_at_kst"):
                detail["verified_at_kst"] = str(result["verified_at_kst"])
            if "clock_offset_ms" in result:
                detail["clock_offset_ms"] = int(result["clock_offset_ms"])
            self._damine_comment_retry_after = 0.0
        elif not succeeded:
            detail["error"] = str(result)
            # Retry automatically after 10s without locking today's checkpoint date.
            self._damine_comment_retry_after = _time.monotonic() + 10.0
        try:
            CheckpointRepository(self._db).upsert_checkpoint(
                checkpoint_key,
                status=(
                    SchedulerTaskStatus.SUCCEEDED
                    if succeeded
                    else SchedulerTaskStatus.FAILED
                ),
                last_planned_for_date=now.date().isoformat() if succeeded else "",
                last_started_at=now.isoformat(timespec="seconds"),
                last_succeeded_at=(
                    now.isoformat(timespec="seconds") if succeeded else None
                ),
                detail=detail,
            )
        except Exception as exc:
            self._show_error(f"밴드 댓글 권한 체크포인트 저장 실패: {exc}")
        if not succeeded:
            prompt_open_failed_session(
                self,
                self._runtime,
                channel="band",
                title="밴드 댓글 권한 자동 변경 실패",
                error_text=str(result),
            )
            return
        self._mark_session_verified("band", "default")
        already_set = isinstance(result, dict) and bool(result.get("already_set"))
        fired_at = (
            str(result.get("fired_at_kst") or "")[11:23]
            if isinstance(result, dict) and result.get("fired_at_kst")
            else ""
        )
        fired_suffix = f" ({fired_at} 클릭)" if fired_at else ""
        message = (
            f"밴드 댓글 권한 이미 {target_label} · 변경 없음"
            if already_set
            else f"밴드 댓글 권한 자동 변경 완료 · {target_label}{fired_suffix}"
        )
        self.inventory_matrix.band_permission_status_label.setText(message)
        self._show_error(message)

    def _run_bunjang_sync_sold(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "번개장터 전체 페이지 판매 동기화 중...",
            runtime.run_bunjang_sync_sold,
            self._show_bunjang_sync_result,
            progress_operation=lambda report: runtime.run_bunjang_sync_sold(
                progress_callback=report
            ),
        )

    def _run_bunjang_sync_list(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "번개장터 전체 리스트 동기화 중...",
            runtime.sync_bunjang_live_listings,
            self._show_bunjang_list_sync_result,
            progress_operation=lambda report: runtime.sync_bunjang_live_listings(
                progress_callback=report
            ),
        )

    def _run_bunjang_recovery_import(self, folder: str) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 원장 인입 서비스가 연결되지 않았습니다.")
            return
        self.settings.bunjang_recovery_button.setEnabled(False)
        self._start_bunjang_task(
            "번개장터 복구 원장 인입 중...",
            lambda: runtime.import_bunjang_recovery_folder(Path(folder)),
            self._show_bunjang_recovery_result,
        )

    def _run_bunjang_live_crawl(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 원장 수집 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "번장 프로샵 전체 원장 새로 긁어오기",
            "현재 번개장터 프로샵(판매중·숨김)의 전체 상품 정보와 이미지를 수집해\n"
            "새 백업 폴더를 만들고 OS 원장에 1:1 등록합니다.\n"
            "(이미 연결된 PID는 건너뛰므로 중단 후 재실행해도 안전합니다.)\n\n"
            "진행할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.settings.bunjang_live_crawl_button.setEnabled(False)
        self._start_bunjang_task(
            "번장 프로샵 전체 원장 수집 및 백업 중...",
            runtime.crawl_and_rebuild_bunjang_ledger,
            self._show_bunjang_live_crawl_result,
            progress_operation=lambda report: runtime.crawl_and_rebuild_bunjang_ledger(
                progress_callback=report
            ),
        )

    def _show_bunjang_live_crawl_result(self, payload: object) -> None:
        self.settings.bunjang_live_crawl_button.setEnabled(True)
        result = payload if isinstance(payload, dict) else {}
        imported = int(result.get("imported_count", 0))
        visible = int(result.get("visible_count", 0))
        hidden = int(result.get("hidden_count", 0))
        skipped = int(result.get("skipped_existing", 0))
        failed = int(result.get("failed_count", 0))
        total_photos = int(result.get("total_photos", 0))
        empty_photo_count = int(result.get("empty_photo_count", 0))
        backup_dir = str(result.get("backup_dir") or "")
        message = (
            f"번장 프로샵 원장 재구축 완료\n"
            f"신규 등록 {imported:,}벌 (판매중 {visible:,} · 숨김 {hidden:,})\n"
            f"사진 {total_photos:,}장 저장"
            + (f" · 사진 0장 상품 {empty_photo_count:,}개" if empty_photo_count else "")
            + "\n"
            f"기존 중복 건너뜀 {skipped:,}벌 · 실패 {failed:,}건"
        )
        if backup_dir:
            message += f"\n\n새 백업 폴더:\n{backup_dir}"
        QMessageBox.information(self, "번장 프로샵 전체 원장 긁어오기", message)

    def _run_band_ledger_import(self) -> None:
        runtime = self._runtime
        if runtime is None or not callable(getattr(runtime, "import_band_30d_ledger", None)):
            self._show_error("네이버밴드 원장 불러오기 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "네이버밴드 30일 원장 불러오기",
            "최근 30일간 네이버밴드 내 게시글·댓글·낙찰 내역을 수집해\n"
            "OS 원장 상품과 1급 채널 연결을 구축합니다.\n"
            "(읽기 전용 수집이며 밴드 게시글을 삭제하거나 수정하지 않습니다.)\n\n"
            "진행할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.settings.band_ledger_import_button.setEnabled(False)
        self._start_bunjang_task(
            "네이버밴드 30일 원장 수집 및 연결 중...",
            runtime.import_band_30d_ledger,
            self._show_band_ledger_import_result,
            progress_operation=lambda report: runtime.import_band_30d_ledger(
                days=30,
                progress_callback=report,
            ),
        )

    def _show_band_ledger_import_result(self, payload: object) -> None:
        self.settings.band_ledger_import_button.setEnabled(True)
        result = payload if isinstance(payload, dict) else {}
        total_posts = int(result.get("total_posts", 0))
        matched_skus = int(result.get("matched_skus", 0))
        linked_listings = int(result.get("linked_listings", 0))
        confirmed_sold = int(result.get("confirmed_sold", 0))
        bid_candidates = int(result.get("bid_candidates", 0))
        QMessageBox.information(
            self,
            "네이버밴드 30일 원장 불러오기 완료",
            f"최근 30일 밴드 게시글 {total_posts:,}건을 스캔했습니다.\n"
            f"• OS 원장 매칭 상품: {matched_skus:,}벌\n"
            f"• 신규 1급 채널 연결: {linked_listings:,}건\n"
            f"• 낙찰 확정 감지: {confirmed_sold:,}건 · 입찰 후보: {bid_candidates:,}건",
        )

    def _show_bunjang_list_sync_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        QMessageBox.information(
            self,
            "번개 리스트 동기화",
            "전체 리스트 동기화 완료\n"
            f"확인 {result.get('matched_count', 0)}건 · "
            f"신규 자동 연결 {result.get('auto_linked_count', 0)}건 · "
            f"노출 {result.get('visible_count', 0)}건 · "
            f"숨김 {result.get('hidden_count', 0)}건 · "
            f"미등록 PID {result.get('unregistered_count', 0)}건 · "
            f"미확인 {result.get('unconfirmed_count', 0)}건 · "
            f"계정 오류 {result.get('failed_count', 0)}건",
        )

    def _run_bunjang_diagnosis(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "전체 상품 가격·노출 진단 중...",
            runtime.diagnose_bunjang_optimizations,
            self._show_bunjang_diagnosis_result,
            progress_operation=lambda report: runtime.diagnose_bunjang_optimizations(
                progress_callback=report
            ),
        )

    def _show_bunjang_diagnosis_result(self, payload: object) -> None:
        count = len(payload) if isinstance(payload, (list, tuple)) else 0
        QMessageBox.information(
            self,
            "가격·노출 진단",
            f"진단 완료 · 신규/갱신 제안 {count:,}건\n가격 · 노출 관리 화면에서 확인해 주세요.",
        )
        self.optimization.refresh()
        self._set_optimization_pending_count(self.optimization.optimization_pending_count)

    def _run_bunjang_apply_dirty(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "미반영 번개 상품 확인 및 반영 중...",
            runtime.push_all_dirty_bunjang_updates,
            self._show_bunjang_apply_dirty_result,
            progress_operation=lambda report: runtime.push_all_dirty_bunjang_updates(
                progress_callback=report
            ),
        )

    def _run_market_harvest(self) -> None:
        runtime = self._runtime
        harvester = (
            getattr(runtime, "market_warehouse_harvester", None)
            if runtime is not None
            else None
        )
        if harvester is None:
            self._show_error("시세 웨어하우스 수집 서비스가 연결되지 않았습니다.")
            return
        if self._bunjang_task is not None:
            self._show_error("다른 백그라운드 마켓 작업이 끝난 뒤 다시 시도해 주세요.")
            return
        self.dashboard.market_harvest_button.setEnabled(False)
        self.dashboard.show_market_harvest_progress(0, 0, "대상 시세 버킷 확인 중")

        def operation(report: ProgressReporter) -> object:
            return harvester.harvest(progress_callback=report)

        task = _RuntimeTask(
            operation,
            self,
            "우리 상점 브랜드 시세 DB 보강 중...",
            session_coordinator=self._session_coordinator,
            channel_scope="bunjang",
        )
        self._bunjang_task = task
        task.progress.connect(self.dashboard.show_market_harvest_progress)
        task.completed.connect(self._finish_market_harvest)
        task.finished.connect(task.deleteLater)
        self._sync_force_stop_button(force_enabled=True)
        task.start()

    def _finish_market_harvest(self, succeeded: bool, result: object) -> None:
        self._bunjang_task = None
        self._clear_mini_hud_task()
        self.dashboard.market_harvest_button.setEnabled(True)
        self.dashboard.clear_market_harvest_progress()
        if not succeeded:
            self._show_error(f"시세 DB 보강 실패: {result}")
            return
        payload = result if isinstance(result, dict) else {}
        self.dashboard.set_market_warehouse_summary(
            int(payload.get("warehouse_count", 0)),
            int(payload.get("sold_count", 0)),
        )
        self._show_error(
            f"우리 상점 브랜드 시세 DB 보강 완료 · "
            f"{int(payload.get('observed_count', 0)):,}건 수집"
        )

    def _open_unified_inventory_channel(self, channel: str) -> None:
        self._open_workspace_tab(2, 0)
        self.inventory_matrix.set_channel_filter(channel)

    def _open_registered_product(self, sku_id: str) -> None:
        """Navigate to platform management and open the focused product dialog."""
        if not sku_id:
            return
        self._select_view(2)
        dialog = IntegratedProductDialog(
            self._db,
            sku_id,
            self._runtime,
            self,
        )
        dialog.exec()
        self.inventory_matrix.reload()
        self.studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)

    def _show_bunjang_sync_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        titles = result.get("newly_sold_titles", [])
        title_text = "\n".join(f"• {title}" for title in titles[:8])
        if len(titles) > 8:
            title_text += f"\n외 {len(titles) - 8}건"
        message = (
            f"전체 페이지 판매 동기화 완료\n"
            f"스캔 페이지 {result.get('scanned_pages', 0)}개 · "
            f"스캔 행 {result.get('scanned_rows', 0)}개 · "
            f"신규 판매 {result.get('newly_sold_count', 0)}건 · "
            f"계정 오류 {result.get('failed_count', 0)}건"
        )
        if title_text:
            message += f"\n\n{title_text}"
        QMessageBox.information(self, "번개 판매 동기화", message)

    def _show_bunjang_recovery_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        imported = int(result.get("imported_count", 0))
        skipped_existing = int(result.get("skipped_existing", 0))
        skipped_invalid = int(result.get("skipped_invalid", 0))
        message = (
            f"번개 원장 인입 완료 · 신규 연결 {imported}벌 / "
            f"기존 중복 {skipped_existing}벌"
        )
        if skipped_invalid:
            message += f" · 유효하지 않아 건너뜀 {skipped_invalid}벌"
        QMessageBox.information(self, "번개 원장 1:1 불러오기", message)

    def _show_bunjang_apply_dirty_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        message = (
            "수정 반영 작업 완료 · "
            f"적용 {result.get('applied_count', 0)}건 · "
            f"확인 필요 {result.get('failed_count', 0)}건 · "
            f"건너뜀 {result.get('skipped_count', 0)}건"
        )
        details = result.get("skipped_details", ())
        if isinstance(details, (list, tuple)) and details:
            reasons = [
                str(item.get("reason", ""))
                for item in details[:10]
                if isinstance(item, dict) and item.get("reason")
            ]
            if reasons:
                message += "\n\n" + "\n".join(dict.fromkeys(reasons))
        QMessageBox.information(
            self,
            "미반영 상품 번개 반영 결과",
            message,
        )

    def _run_intake(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        if self._intake_command is None:
            self.intake.status_label.setText("Intake orchestrator 미연결")
            return
        self.intake.run_button.setEnabled(False)
        try:
            result = self._intake_command(payload)
            if isinstance(result, dict):
                intake_result = result.get("intake")
                reports = result.get("dispatch_reports", ())
                created = len(getattr(intake_result, "created_sku_ids", ()))
                completed = sum(len(getattr(report, "completed", ())) for report in reports)
                quarantined = sum(len(getattr(report, "quarantined", ())) for report in reports)
                self.intake.status_label.setText(
                    f"사입 {created}벌 · 채널 출고 {completed}건 · 확인 필요 {quarantined}건"
                )
            else:
                self.intake.status_label.setText("완료")
        except Exception as exc:
            self.intake.status_label.setText(f"{type(exc).__name__}: {exc}")
        finally:
            self.intake.run_button.setEnabled(True)
            self._refresh_after_command()

    def _refresh_after_command(self) -> None:
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        self._refresh_matrix_if_idle()
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix._reload_bunjang_session()

    def _refresh_after_ledger_reset(self, _counts: object) -> None:
        self.bunjang_intake_studio.refresh()
        self.band_intake_studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix._reload_bunjang_session()

    def _show_error(self, message: str) -> None:
        status_bar = self.statusBar()
        if status_bar is not None:
            status_bar.showMessage(message, 8_000)

    def _mark_session_verified(self, channel: str, account: str) -> None:
        marker = getattr(self._runtime, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker(channel, account)
            except Exception as exc:
                self._show_error(f"로그인 확인 시각 저장 실패: {exc}")

    def _sync_clockwork_dashboard_gauge(self, *, active_gear_label: str = "") -> None:
        if self._clockwork_engine is None:
            return
        updater = getattr(self.dashboard, "update_clockwork_telemetry", None)
        if callable(updater):
            updater(
                self._clockwork_engine.telemetry_status(
                    active_gear_label=active_gear_label,
                )
            )

    def _tick_clockwork_engine(self) -> None:
        if self._clockwork_engine is None:
            return
        if self._clockwork_worker is not None and self._clockwork_worker.isRunning():
            return
        self._sync_clockwork_dashboard_gauge()
        if self._prewarm_thread is not None and self._prewarm_thread.isRunning():
            return
        if self._has_any_running_task():
            return
        gear = self._clockwork_engine.pick_next_due_gear()
        if gear is None:
            return
        self._clockwork_status_text = f"자율 실행: {gear.label}"
        self._sync_clockwork_dashboard_gauge(active_gear_label=gear.label)
        worker = _ClockworkWorker(self._clockwork_engine, gear, self)
        worker.finished_result.connect(self._on_clockwork_finished)
        worker.finished.connect(worker.deleteLater)
        self._clockwork_worker = worker
        worker.start()

    def _broadcast_ledger_change(self, summary: str = "") -> None:
        """Refresh every live HUD surface after autonomous background mutations."""
        self._refresh_telemetry()
        if summary and hasattr(self.dashboard, "command_status_label"):
            self.dashboard.command_status_label.setText(f"⚙ {summary}")
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix.reload()
            for method_name in (
                "_reload_bunjang_session",
                "_refresh_band_sold_table",
                "_reload_sold_reconcile_tab",
            ):
                refresher = getattr(self.inventory_matrix, method_name, None)
                if callable(refresher):
                    try:
                        refresher()
                    except Exception:
                        continue

    def _on_clockwork_finished(self, payload: object) -> None:
        self._clockwork_worker = None
        if isinstance(payload, ClockworkRunResult):
            ts = kst_now().strftime("%H:%M")
            if payload.status == "OK":
                self._clockwork_status_text = f"{payload.summary} ({ts})"
                self._show_error(f"⚙ {self._clockwork_status_text}")
                if hasattr(self.dashboard, "command_status_label"):
                    self.dashboard.command_status_label.setText(
                        f"⚙ {self._clockwork_status_text}"
                    )
            elif payload.status == "ERROR":
                self._clockwork_status_text = f"{payload.summary} ({ts})"
            if payload.mutated:
                self._broadcast_ledger_change(self._clockwork_status_text)
        self._sync_clockwork_dashboard_gauge()

    def _has_any_running_task(self, *, include_clockwork: bool = True) -> bool:
        bunjang_running = self._bunjang_task is not None and self._bunjang_task.isRunning()
        band_perm_running = (
            self._band_permission_task is not None
            and self._band_permission_task.isRunning()
        )
        clockwork_running = (
            include_clockwork
            and self._clockwork_worker is not None
            and self._clockwork_worker.isRunning()
        )
        if bunjang_running or band_perm_running or clockwork_running:
            return True
        for view in (
            self.bunjang_intake_studio,
            self.band_intake_studio,
            self.inventory_matrix,
            self.cashflow,
            self.optimization,
            self.bunjang_studio,
            self.bunjang_queue,
        ):
            checker = getattr(view, "has_running_task", None)
            if callable(checker) and checker():
                return True
        return False

    def _sync_force_stop_button(self, *, force_enabled: bool | None = None) -> None:
        button = getattr(self, "force_stop_button", None)
        if button is None:
            return
        active = (
            bool(force_enabled)
            if force_enabled is not None
            else self._has_any_running_task(include_clockwork=False)
        )
        button.setEnabled(active)

    def _force_stop_active_tasks(self) -> None:
        """Force-stop whichever OS background task is currently executing."""
        stopped: list[str] = []
        if self._bunjang_task is not None:
            task = self._bunjang_task
            self._bunjang_task = None
            self._bunjang_task_handler = None
            self._bunjang_task_label = ""
            for sig_handler in (
                (task.completed, self._finish_bunjang_task),
                (task.completed, self._finish_market_harvest),
                (task.progress, self.dashboard.show_command_progress),
                (task.progress, self.dashboard.show_market_harvest_progress),
                (task.progress, self._update_mini_hud_progress),
            ):
                try:
                    sig_handler[0].disconnect(sig_handler[1])
                except Exception:
                    pass
            if task.isRunning():
                task.requestInterruption()
                task.terminate()
                task.wait(1_500)
            self.dashboard.clear_command_progress()
            self.dashboard.clear_market_harvest_progress()
            for button in self.dashboard.operation_buttons:
                button.setEnabled(True)
            self.dashboard.market_harvest_button.setEnabled(True)
            self.settings.bunjang_recovery_button.setEnabled(True)
            self.settings.bunjang_live_crawl_button.setEnabled(True)
            self.settings.band_ledger_import_button.setEnabled(True)
            stopped.append("대시보드/마켓 작업")

        if self._band_permission_task is not None:
            perm_task = self._band_permission_task
            self._band_permission_task = None
            if perm_task.isRunning():
                perm_task.requestInterruption()
                perm_task.terminate()
                perm_task.wait(1_500)
            stopped.append("밴드 댓글 권한 작업")

        for label, view in (
            ("번장 작업실", self.bunjang_intake_studio),
            ("밴드 작업실", self.band_intake_studio),
            ("통합/플랫폼 관리", self.inventory_matrix),
            ("예약·로테이션/현금흐름", self.cashflow),
        ):
            canceller = getattr(view, "cancel_running_task", None)
            if callable(canceller) and canceller():
                stopped.append(label)

        for label, view in (
            ("최적화 센터", self.optimization),
            ("번장 상세 스튜디오", self.bunjang_studio),
            ("번장 대기열", self.bunjang_queue),
        ):
            checker = getattr(view, "has_running_task", None)
            if callable(checker) and checker():
                task = getattr(view, "_task", None)
                if task is not None:
                    view._task = None
                    if task.isRunning():
                        task.requestInterruption()
                        task.terminate()
                        task.wait(1_500)
                    stopped.append(label)

        self._clear_mini_hud_task()
        self._sync_force_stop_button(force_enabled=False)
        if stopped:
            self._show_error(f"현재 작업 강제 중지 완료: {', '.join(stopped)}")
        else:
            self._show_error("현재 실행 중인 작업이 없습니다.")

    def _update_mini_hud_progress(self, completed: int, total: int, label: str) -> None:
        self._sync_force_stop_button(force_enabled=True)
        self.mini_hud.update_state(
            progress_label=label,
            task_detail=label,
            progress_value=completed,
            progress_total=total,
        )

    def _clear_mini_hud_task(self) -> None:
        self._sync_force_stop_button()
        self.mini_hud.update_state(
            progress_label="대기 중",
            task_detail="실행 중인 백그라운드 작업이 없습니다.",
            progress_value=0,
            progress_total=0,
        )

    def closeEvent(self, event: object) -> None:
        bunjang_task_running = (
            self._bunjang_task is not None and self._bunjang_task.isRunning()
        )
        if (
            not self.inventory_matrix.prepare_shutdown()
            or self.bunjang_intake_studio.has_running_task()
            or self.band_intake_studio.has_running_task()
            or bunjang_task_running
        ):
            QMessageBox.information(
                self,
                "번개 운영 작업 진행 중",
                "재고 관리의 일괄 작업이 끝난 뒤 프로그램을 닫아 주세요.",
            )
            event.ignore()  # type: ignore[attr-defined]
            return
        self._refresh_timer.stop()
        self._matrix_refresh_timer.stop()
        if self._clockwork_timer is not None:
            self._clockwork_timer.stop()
        if self._damine_comment_timer is not None:
            self._damine_comment_timer.stop()
        if self._prewarm_delay_timer is not None:
            self._prewarm_delay_timer.stop()
        if self._db_backup_delay_timer is not None:
            self._db_backup_delay_timer.stop()

        # Bounded non-freezing wait on background threads (never block UI thread indefinitely).
        for bg_thread in (
            self._login_status_task,
            self._prewarm_thread,
            self._db_backup_task,
            self._clockwork_worker,
        ):
            if bg_thread is not None and bg_thread.isRunning():
                bg_thread.requestInterruption()
                bg_thread.wait(500)

        self.mini_hud.close()
        self.view_model.close()

        def _run_bounded_cleanup(fn: Callable[[], object], timeout_sec: float = 2.5) -> None:
            t = threading.Thread(target=fn, daemon=True)
            t.start()
            t.join(timeout=timeout_sec)

        if self._session_shutdown_command is not None:
            _run_bounded_cleanup(self._session_shutdown_command, timeout_sec=2.0)
        if self._shutdown_command is not None:
            _run_bounded_cleanup(self._shutdown_command, timeout_sec=2.5)
        else:
            self._db.close()
        super().closeEvent(event)  # type: ignore[arg-type]


_STORE_ACCENTS: dict[str, tuple[str, str, str]] = {
    "ninety_nine": ("#10B981", "#0E1A17", "#123D32"),
    "damine": ("#F59E0B", "#1C1710", "#3A2A12"),
}

_STORE_TITLES: dict[str, str] = {
    "ninety_nine": "Ninety-Nine OS · 나인티나인",
    "damine": "Ninety-Nine OS · 다미네옷가게 (격리 세션)",
}


class MultiStoreShellWindow(QMainWindow):
    """Single OS window hosting two isolated, 1:1 mirrored store sessions."""

    def __init__(
        self,
        master_storage: StorageConfig | None = None,
        parent: QWidget | None = None,
        *,
        runtime_factory: Callable[..., NnosRuntime] | None = None,
        master_runtime: NnosRuntime | None = None,
        prewarm_cdp: bool = False,
        eager_init_damine: bool = False,
    ) -> None:
        super().__init__(parent)
        self.master_storage = master_storage or StorageConfig.load()
        self.store_profiles: dict[str, StoreProfile] = {
            profile.profile_id: profile
            for profile in get_store_profiles(self.master_storage)
        }
        self.profiles = self.store_profiles
        self.store_windows: dict[str, MissionControlWindow] = {}
        self.store_storages: dict[str, StorageConfig] = {}
        self.store_buttons: dict[str, QPushButton] = {}
        self.ninety_nine_window: MissionControlWindow | None = None
        self.damine_window: MissionControlWindow | None = None
        self._runtime_factory = runtime_factory or build_runtime
        self._prewarm_cdp = prewarm_cdp
        self._active_profile_id = "ninety_nine"

        self.setMinimumSize(640, 420)
        self.resize(1280, 800)

        central = QWidget()
        outer = QVBoxLayout(central)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.store_bar = self._build_store_bar()
        outer.addWidget(self.store_bar)
        self.store_stack = QStackedWidget()
        outer.addWidget(self.store_stack, 1)
        self.setCentralWidget(central)

        ninety_nine_runtime = master_runtime or self._build_store_runtime(
            "ninety_nine", self.master_storage
        )
        self._mount_store("ninety_nine", ninety_nine_runtime, self.master_storage)
        self.switch_store("ninety_nine")
        if eager_init_damine:
            # Defer Damine mount until event loop starts so Mini HUD appears immediately.
            QTimer.singleShot(250, self._ensure_damine_initialized_background)

        self.shell_mini_hud = ShellMiniHudOverlay()
        self.shell_mini_hud.open_maximized_requested.connect(self.show_maximized_store)
        self.shell_mini_hud.stop_tasks_requested.connect(self._force_stop_all_stores)
        self.shell_mini_hud.quit_requested.connect(self._quit_from_mini_hud)
        self._mini_hud_sync_timer = QTimer(self)
        self._mini_hud_sync_timer.setInterval(2_000)
        self._mini_hud_sync_timer.timeout.connect(self._sync_shell_mini_hud)
        self._mini_hud_sync_timer.start()
        self._sync_shell_mini_hud()

    def _build_store_bar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("storeSwitchBar")
        bar.setFixedHeight(42)
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(12, 4, 12, 4)
        layout.setSpacing(8)

        self.store_button_group = QButtonGroup(self)
        self.store_button_group.setExclusive(True)
        for profile_id in ("ninety_nine", "damine"):
            profile = self.store_profiles[profile_id]
            button = QPushButton(f"🏪 {profile.display_name}")
            button.setCheckable(True)
            button.setFixedHeight(30)
            button.setMinimumWidth(132)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setProperty("storeTab", True)
            button.clicked.connect(
                lambda checked=False, pid=profile_id: self._on_store_tab_clicked(pid, checked)
            )
            self.store_button_group.addButton(button)
            self.store_buttons[profile_id] = button
            layout.addWidget(button)

        layout.addStretch(1)
        self.store_badge = QLabel()
        self.store_badge.setObjectName("storeBadge")
        self.store_badge.setFixedHeight(28)
        layout.addWidget(self.store_badge)

        self.collapse_to_hud_button = QPushButton("📌 미니 HUD")
        self.collapse_to_hud_button.setFixedHeight(28)
        self.collapse_to_hud_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.collapse_to_hud_button.setProperty("storeTab", True)
        self.collapse_to_hud_button.setToolTip("메인 창을 접고 반투명 미니 HUD로 전환")
        self.collapse_to_hud_button.clicked.connect(self.show_mini_hud)
        layout.addWidget(self.collapse_to_hud_button)
        return bar

    def _on_store_tab_clicked(self, profile_id: str, checked: bool) -> None:
        if not checked:
            return
        try:
            self.switch_store(profile_id)
        except Exception as exc:
            self.store_buttons[self._active_profile_id].setChecked(True)
            status_bar = self.statusBar()
            if status_bar is not None:
                status_bar.showMessage(
                    f"{profile_id} 스토어를 열지 못했습니다 · {type(exc).__name__}: {exc}",
                    10_000,
                )

    def _build_store_runtime(
        self,
        profile_id: str,
        storage: StorageConfig,
    ) -> NnosRuntime:
        profile = self.store_profiles[profile_id]
        return self._runtime_factory(
            storage,
            plain_description=profile.plain_description,
            force_disable_watermark=profile.force_disable_watermark,
            shared_secrets_path=profile.shared_secrets_path,
            store_id=profile_id,
        )

    def _mount_store(
        self,
        profile_id: str,
        runtime: NnosRuntime,
        storage: StorageConfig,
    ) -> None:
        profile = self.store_profiles[profile_id]
        window = MissionControlWindow(
            runtime.db,
            parent=self.store_stack,
            catchup_command=lambda: runtime.run_catchup(PowerEvent.COLD_BOOT),
            intake_command=runtime.run_intake,
            shutdown_command=partial(runtime.shutdown, close_transports=False),
            session_shutdown_command=runtime.close_transports,
            runtime=runtime,
            storage=storage,
            shared_secrets_path=profile.shared_secrets_path,
            prewarm_cdp=self._prewarm_cdp,
            store_profile_id=profile_id,
            window_flags=Qt.WindowType.Widget,
        )
        window.setWindowTitle(_STORE_TITLES[profile_id])
        self.store_stack.addWidget(window)
        self.store_windows[profile_id] = window
        self.store_storages[profile_id] = storage
        if profile_id == "ninety_nine":
            self.ninety_nine_window = window
        elif profile_id == "damine":
            self.damine_window = window

    def _initialize_store(self, profile_id: str) -> None:
        profile = self.store_profiles[profile_id]
        if profile_id == "damine":
            initialize_store_profile(profile, self.master_storage)
            storage = StorageConfig.load(
                app_root=profile.app_root,
                model_cache_root=profile.model_cache_root,
                environ={},
            )
        else:
            storage = self.master_storage
        storage.ensure_directories()
        runtime = self._build_store_runtime(profile_id, storage)
        try:
            self._mount_store(profile_id, runtime, storage)
        except Exception:
            runtime.shutdown()
            raise

    def switch_store(self, profile_id: str) -> None:
        """Switch to an already-mounted store or lazily build Damine once."""
        if profile_id not in self.store_profiles:
            raise ValueError(f"알 수 없는 스토어 프로필입니다: {profile_id}")
        if profile_id not in self.store_windows:
            self._initialize_store(profile_id)
        window = self.store_windows[profile_id]
        self.store_stack.setCurrentWidget(window)
        self._active_profile_id = profile_id
        for pid, button in self.store_buttons.items():
            button.setChecked(pid == profile_id)
        self._apply_store_accent(profile_id)
        self.store_badge.setText(self._store_badge_text(profile_id))
        self.setWindowTitle(_STORE_TITLES[profile_id])

    def _apply_store_accent(self, profile_id: str) -> None:
        accent, bar_background, checked_background = _STORE_ACCENTS[profile_id]
        self.store_bar.setStyleSheet(
            f"""
            QFrame#storeSwitchBar {{
                background: {bar_background};
                border-bottom: 2px solid {accent};
            }}
            QPushButton[storeTab="true"] {{
                color: #D1D5DB;
                background: transparent;
                border: 1px solid #333A45;
                border-radius: 8px;
                padding: 4px 14px;
                font-weight: 700;
            }}
            QPushButton[storeTab="true"]:hover {{
                color: #FFFFFF;
                border-color: {accent};
            }}
            QPushButton[storeTab="true"]:checked {{
                color: #FFFFFF;
                background: {checked_background};
                border: 1px solid {accent};
            }}
            """
        )
        self.store_badge.setStyleSheet(
            f"color: {accent}; background: {checked_background}; "
            f"border: 1px solid {accent}; border-radius: 9px; "
            "padding: 4px 10px; font-size: 11px; font-weight: 700;"
        )

    def _store_badge_text(self, profile_id: str) -> str:
        profile = self.store_profiles[profile_id]
        if profile_id == "damine":
            return f"{profile.display_name} · 격리 세션 (무워터마크 · 무헤더 · 공용 API키)"
        return f"{profile.display_name} · {self.master_storage.app_root}"

    def _ensure_damine_initialized_background(self) -> None:
        if "damine" in self.store_windows:
            return
        try:
            self._initialize_store("damine")
            self._sync_shell_mini_hud()
        except Exception as exc:
            logger.warning("다미네옷가게 백그라운드 세션 초기화 보류: %s", exc)

    def is_store_initialized(self, profile_id: str) -> bool:
        return profile_id in self.store_windows

    def show_mini_hud(self) -> None:
        """Hide the main shell window and show the compact translucent floating HUD."""
        self._sync_shell_mini_hud()
        self.hide()
        self.shell_mini_hud.show()
        self.shell_mini_hud.raise_()

    def show_maximized_store(self, profile_id: str | None = None) -> None:
        """Hide the mini HUD, switch to ``profile_id``, and open the OS maximized."""
        target = profile_id if profile_id in self.store_profiles else self._active_profile_id
        if target in self.store_profiles:
            self.switch_store(target)
        self.shell_mini_hud.hide()
        self.setWindowState(
            (self.windowState() & ~Qt.WindowState.WindowMinimized)
            | Qt.WindowState.WindowMaximized
        )
        self.showMaximized()
        self.raise_()
        self.activateWindow()

    def _force_stop_all_stores(self) -> None:
        for window in tuple(self.store_windows.values()):
            stop_fn = getattr(window, "_force_stop_active_tasks", None)
            if callable(stop_fn):
                stop_fn()
        self._sync_shell_mini_hud()

    def _quit_from_mini_hud(self) -> None:
        self.shell_mini_hud.hide()
        if self.close():
            app = QApplication.instance()
            if app is not None:
                app.quit()

    def _sync_shell_mini_hud(self) -> None:
        if not hasattr(self, "shell_mini_hud"):
            return
        gpu_pct = 0
        total_sales = 0
        active_task = False
        status_text = "자율 가동 중"
        detail_text = "나인티나인 · 다미네 자율 동기화 엔진 대기 중"
        damine_schedule_text = "다미네 21:00 정각 마감 대기"
        latest_clockwork_detail = ""

        for pid, win in self.store_windows.items():
            store_name = "다미네" if pid == "damine" else "나인티나인"
            snap = getattr(win, "_latest_snapshot", None)
            if snap is not None:
                gpu_pct = max(gpu_pct, int(getattr(snap, "gpu_util_pct", 0) or 0))
                total_sales += int(getattr(snap, "daily_sales_krw", 0) or 0)
            cw_label = str(getattr(win, "_clockwork_status_text", "") or "").strip()
            if cw_label:
                latest_clockwork_detail = f"⚙ [{store_name}] {cw_label}"
            has_task_fn = getattr(win, "_has_any_running_task", None)
            if callable(has_task_fn) and has_task_fn():
                active_task = True
                label = str(getattr(win, "_bunjang_task_label", "") or "").strip()
                status_text = label or cw_label or f"{store_name} 작업 중"
                detail_text = f"[{store_name}] {status_text}"
            if pid == "damine":
                perm_label = getattr(
                    getattr(win, "inventory_matrix", None),
                    "band_permission_status_label",
                    None,
                )
                if perm_label is not None and perm_label.text().strip():
                    damine_schedule_text = perm_label.text().strip()
                    if getattr(win, "_band_permission_task", None) is not None:
                        active_task = True
                        status_text = "21:00 마감 장전 중"
                        detail_text = damine_schedule_text

        if not active_task and latest_clockwork_detail:
            detail_text = latest_clockwork_detail

        self.shell_mini_hud.update_state(
            active_store_id=self._active_profile_id,
            gpu_util_pct=gpu_pct,
            status_text=status_text,
            detail_text=detail_text,
            damine_schedule_text=damine_schedule_text,
            daily_sales_krw=total_sales,
            has_active_task=active_task,
        )

    def closeEvent(self, event: object) -> None:
        if hasattr(self, "_mini_hud_sync_timer"):
            self._mini_hud_sync_timer.stop()
        if hasattr(self, "shell_mini_hud"):
            self.shell_mini_hud.hide()
            self.shell_mini_hud.close()
        self.hide()
        app_inst = QApplication.instance()
        if app_inst is not None:
            app_inst.processEvents()
        for window in tuple(self.store_windows.values()):
            if not window.close():
                self.show()
                event.ignore()  # type: ignore[attr-defined]
                return
        super().closeEvent(event)  # type: ignore[arg-type]
        app = QApplication.instance()
        if app is not None and not app.quitOnLastWindowClosed():
            app.quit()


def _sku_ids_from_payload(payload: object) -> tuple[str, ...]:
    if isinstance(payload, str):
        return (payload,) if payload else ()
    if isinstance(payload, (list, tuple, set, frozenset)):
        return tuple(dict.fromkeys(str(item) for item in payload if str(item)))
    return ()


def _single_instance_server_name(app_root: Path) -> str:
    digest = hashlib.sha1(str(app_root.resolve()).encode("utf-8")).hexdigest()[:12]
    return f"nnos-hud-{digest}"


def _try_activate_existing_instance(
    server_name: str,
    *,
    payload: bytes = b"SHOW_MAXIMIZED\n",
    timeout_ms: int = 400,
) -> bool:
    socket = QLocalSocket()
    socket.connectToServer(server_name)
    if not socket.waitForConnected(timeout_ms):
        socket.abort()
        return False
    socket.write(payload)
    socket.flush()
    socket.waitForBytesWritten(timeout_ms)
    socket.disconnectFromServer()
    return True


def _start_single_instance_server(
    server_name: str,
    on_activate: Callable[[], None],
    parent: QApplication,
) -> QLocalServer | None:
    QLocalServer.removeServer(server_name)
    server = QLocalServer(parent)
    if not server.listen(server_name):
        logger.warning("단일 인스턴스 소켓 바인딩 실패 (%s): %s", server_name, server.errorString())
        return None

    def _handle_new_connection() -> None:
        while server.hasPendingConnections():
            conn = server.nextPendingConnection()
            if conn is None:
                continue
            conn.waitForReadyRead(100)
            _ = bytes(conn.readAll())
            conn.close()
            conn.deleteLater()
        on_activate()

    server.newConnection.connect(_handle_new_connection)
    parent.aboutToQuit.connect(server.close)
    return server


def main(argv: Sequence[str] | None = None) -> int:
    """Launch the HUD, or perform a clean offscreen creation smoke test."""
    parser = argparse.ArgumentParser(prog="python -m nnos.hud.app")
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args(argv)
    if args.smoke_test:
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        temporary = tempfile.TemporaryDirectory(prefix="nnos-hud-smoke-")
        db_path = Path(temporary.name) / "smoke.sqlite3"
        storage = StorageConfig.load(
            app_root=temporary.name,
            ledger_db_path=db_path,
        )
    else:
        storage = StorageConfig.load()
        temporary = None

    application: QApplication = QApplication.instance() or QApplication(list(sys.argv[:1]))
    server_name: str | None = None
    if not args.smoke_test:
        server_name = _single_instance_server_name(storage.app_root)
        if _try_activate_existing_instance(server_name):
            logger.info("이미 실행 중인 Ninety-Nine OS 창을 활성화하고 종료합니다.")
            return 0
    application.setStyleSheet(DARK_MONOCHROME_QSS)
    if not args.smoke_test:
        # Keep the event loop alive while main shell is hidden behind Mini HUD.
        application.setQuitOnLastWindowClosed(False)
    try:
        window = MultiStoreShellWindow(
            master_storage=storage,
            prewarm_cdp=not args.smoke_test,
            eager_init_damine=not args.smoke_test,
        )
        if args.smoke_test:
            window.show()
        else:
            if server_name is not None:
                instance_server = _start_single_instance_server(
                    server_name,
                    window.show_maximized_store,
                    application,
                )
                application.setProperty("_nnos_instance_server", instance_server)
            window.show_mini_hud()
    except Exception as exc:
        import traceback

        trace_text = traceback.format_exc()
        logger.exception("Ninety-Nine OS HUD 시작 실패: %s", exc)
        try:
            log_dir = storage.app_root / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)
            (log_dir / "hud_startup_error.log").write_text(trace_text, encoding="utf-8")
        except Exception:
            pass
        if not args.smoke_test:
            QMessageBox.critical(
                None,
                "Ninety-Nine OS 시작 오류",
                f"프로그램을 시작하지 못했습니다:\n{type(exc).__name__}: {exc}\n\n"
                f"상세 로그: {storage.app_root / 'logs' / 'hud_startup_error.log'}",
            )
        return 1
    if args.smoke_test:
        application.processEvents()
        window.close()
        if temporary is not None:
            temporary.cleanup()
        return 0
    return application.exec()


if __name__ == "__main__":
    raise SystemExit(main())

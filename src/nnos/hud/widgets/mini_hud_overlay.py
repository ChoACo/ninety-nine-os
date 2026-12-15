"""Always-on-top compact telemetry overlay for background operations."""

from __future__ import annotations

import threading
from collections.abc import Sequence

from PyQt6.QtCore import QEvent, QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import DARK_MONOCHROME_QSS, MUTED, SUCCESS, WARNING

MIN_HUD_OPACITY_PCT = 30
MAX_HUD_OPACITY_PCT = 100
DEFAULT_HUD_OPACITY_PCT = 80


def clamp_hud_opacity_pct(percent: int) -> int:
    """Clamp user-selected HUD opacity percentage into [30, 100]."""
    return max(MIN_HUD_OPACITY_PCT, min(MAX_HUD_OPACITY_PCT, int(percent)))


def _normalize_store_badge(store_id: str, store_name: str = "") -> tuple[str, str]:
    normalized_id = "damine" if str(store_id or "").strip().lower() == "damine" else "ninety_nine"
    if store_name.strip():
        return normalized_id, store_name.strip()
    return normalized_id, ("다미네" if normalized_id == "damine" else "나인티나인")


class MiniHudOverlay(QWidget):
    """Draggable, translucent overlay with compact and expanded layouts."""

    main_window_requested = pyqtSignal(arguments=())
    dismissed = pyqtSignal(arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        flags = (
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        super().__init__(parent)  # type: ignore[arg-type]
        self.setWindowFlags(flags)
        self.setObjectName("miniHudOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._opacity_pct = 86
        self.setWindowOpacity(self._opacity_pct / 100.0)
        self.setStyleSheet(
            DARK_MONOCHROME_QSS
            + " QWidget#miniHudOverlay { background: rgba(16, 19, 26, 224);"
            " border: 1px solid rgba(255, 255, 255, 0.14); border-radius: 14px; }"
        )
        self._expanded = False
        self._drag_origin: QPoint | None = None
        self._gpu_util_pct = 0
        self._game_yielding = False
        self._task_label = "대기 중"
        self._task_detail = "실행 중인 백그라운드 작업이 없습니다."
        self._progress_value = 0
        self._progress_total = 0
        self._daily_sales = 0
        self._pending_proposals = 0
        self.setFixedSize(360, 46)

        root = QVBoxLayout(self)
        root.setContentsMargins(9, 5, 7, 5)
        root.setSpacing(3)
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(7)
        self.brand_label = QLabel("99 OS")
        self.brand_label.setStyleSheet(f"color: {SUCCESS}; font-weight: 800;")
        top.addWidget(self.brand_label)
        self.gpu_label = QLabel("GPU 0%")
        self.gpu_label.setStyleSheet(f"color: {MUTED};")
        top.addWidget(self.gpu_label)
        self.task_label = QLabel("대기 중")
        self.task_label.setMinimumWidth(90)
        self.task_label.setStyleSheet("font-size: 11px;")
        top.addWidget(self.task_label, 1)
        self.expand_button = QPushButton("▾")
        self.expand_button.setFixedSize(30, 30)
        self.expand_button.clicked.connect(self.toggle_expanded)
        top.addWidget(self.expand_button)
        self.main_button = QPushButton("↗")
        self.main_button.setToolTip("메인 창 열기")
        self.main_button.setFixedSize(30, 30)
        self.main_button.clicked.connect(self.main_window_requested.emit)
        top.addWidget(self.main_button)
        self.close_button = QPushButton("×")
        self.close_button.setToolTip("미니 HUD 닫기")
        self.close_button.setFixedSize(30, 30)
        self.close_button.clicked.connect(self._dismiss)
        top.addWidget(self.close_button)
        root.addLayout(top)

        self.details = QFrame()
        self.details.setObjectName("card")
        detail_layout = QVBoxLayout(self.details)
        detail_layout.setContentsMargins(8, 5, 8, 6)
        detail_layout.setSpacing(4)
        self.detail_label = QLabel(self._task_detail)
        self.detail_label.setWordWrap(True)
        detail_layout.addWidget(self.detail_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedHeight(8)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setVisible(False)
        detail_layout.addWidget(self.progress_bar)
        summary = QHBoxLayout()
        self.sales_label = QLabel("오늘 매출 ₩0")
        self.pending_label = QLabel("대기 제안 0건")
        summary.addWidget(self.sales_label)
        summary.addStretch(1)
        summary.addWidget(self.pending_label)
        detail_layout.addLayout(summary)
        open_main = QPushButton("메인 창 열기")
        open_main.setProperty("variant", "subtle")
        open_main.clicked.connect(self.main_window_requested.emit)
        detail_layout.addWidget(open_main)
        self.details.setVisible(False)
        root.addWidget(self.details)



    def set_opacity_percent(self, percent: int) -> int:
        """Apply user-selected HUD opacity (30%–100%) immediately."""
        clamped = clamp_hud_opacity_pct(percent)
        self._opacity_pct = clamped
        self.setWindowOpacity(clamped / 100.0)
        return clamped

    def opacity_percent(self) -> int:
        return self._opacity_pct

    def toggle_expanded(self) -> None:
        """Toggle between the 360×46 slim bar and 360×150 detail card."""
        self._expanded = not self._expanded
        self.details.setVisible(self._expanded)
        self.expand_button.setText("▴" if self._expanded else "▾")
        self.setFixedSize(360, 150 if self._expanded else 46)

    def _dismiss(self) -> None:
        self.hide()
        self.dismissed.emit()

    def update_state(
        self,
        *,
        gpu_util_pct: int | None = None,
        progress_label: str | None = None,
        task_detail: str | None = None,
        progress_value: int | None = None,
        progress_total: int | None = None,
        game_yielding: bool | None = None,
        daily_sales_krw: int | None = None,
        pending_proposals: int | None = None,
    ) -> None:
        """Update only provided telemetry fields, retaining other values."""
        if gpu_util_pct is not None:
            self._gpu_util_pct = min(100, max(0, gpu_util_pct))
        if progress_label is not None:
            self._task_label = progress_label or "대기 중"
        if task_detail is not None:
            self._task_detail = task_detail
        if progress_value is not None:
            self._progress_value = max(0, progress_value)
        if progress_total is not None:
            self._progress_total = max(0, progress_total)
        if game_yielding is not None:
            self._game_yielding = game_yielding
        if daily_sales_krw is not None:
            self._daily_sales = max(0, daily_sales_krw)
        if pending_proposals is not None:
            self._pending_proposals = max(0, pending_proposals)

        game_text = " · 🎮 양보중" if self._game_yielding else ""
        self.gpu_label.setText(f"GPU {self._gpu_util_pct}%{game_text}")
        self.gpu_label.setStyleSheet(f"color: {WARNING if self._game_yielding else MUTED};")
        has_active = self._progress_total > 0 or self._task_label != "대기 중"
        if self._progress_total > 0:
            percent = min(100, self._progress_value * 100 // self._progress_total)
            self.task_label.setText(
                f"{self._task_label} {self._progress_value}/{self._progress_total} "
                f"· {percent}%"
            )
            self.progress_bar.setRange(0, self._progress_total)
            self.progress_bar.setValue(min(self._progress_value, self._progress_total))
        else:
            self.task_label.setText(self._task_label)
            self.progress_bar.setRange(0, 0 if has_active else 100)
            self.progress_bar.setValue(0)
        self.progress_bar.setVisible(has_active)
        self.detail_label.setText(self._task_detail)
        self.sales_label.setText(f"오늘 매출 ₩{self._daily_sales:,}")
        self.pending_label.setText(f"대기 제안 {self._pending_proposals:,}건")

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        self._drag_origin = None
        if event is None:
            return
        super().mouseReleaseEvent(event)


class ShellMiniHudOverlay(QWidget):
    """High-end translucent floating HUD for dual-store OS control.

    Starts discreetly in the top-right corner of the desktop at user-configured
    opacity, fades crisply on hover, and launches the main OS window maximized on click.
    Task progress gauge bars are dynamically added only while a task is actively running,
    labeled with the owning store ([나인티나인] or [다미네]).
    """

    open_maximized_requested = pyqtSignal(str, arguments=())
    stop_tasks_requested = pyqtSignal(arguments=())
    quit_requested = pyqtSignal(arguments=())
    remote_update_requested = pyqtSignal()
    _remote_update_done = pyqtSignal(bool, str)

    COMPACT_WIDTH = 408
    COMPACT_HEIGHT = 44
    EXPANDED_IDLE_HEIGHT = 138
    ACTIVE_TASK_ROW_HEIGHT = 44
    EXPANDED_HEIGHT = 166
    IDLE_OPACITY = 0.80
    HOVER_OPACITY = 0.96

    def __init__(self, parent: QWidget | None = None) -> None:
        flags = (
            Qt.WindowType.Window
            | Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
        )
        super().__init__(parent)  # type: ignore[arg-type]
        self.setWindowFlags(flags)
        self.setWindowTitle("Ninety-Nine OS · Mini HUD")
        self.setObjectName("shellMiniHud")
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._opacity_pct = DEFAULT_HUD_OPACITY_PCT
        self._idle_opacity = self.IDLE_OPACITY
        self._hover_opacity = self.HOVER_OPACITY
        self._hovered = False
        self.setWindowOpacity(self._idle_opacity)
        self.setMouseTracking(True)

        self._expanded = False
        self._drag_origin: QPoint | None = None
        self._positioned = False
        self._active_store_id = "ninety_nine"
        self._gpu_util_pct = 0
        self._status_text = "대기 중"
        self._detail_text = "나인티나인 · 다미네 듀얼 세션 백그라운드 가동 중"
        self._damine_schedule_text = "다미네 21:00 정각 마감 대기"
        self._daily_sales_krw = 0
        self._progress_value = 0
        self._progress_total = 0
        self._has_active_task = False
        self._active_tasks: list[dict[str, object]] = []
        self._active_task_rows: list[tuple[QFrame, QLabel, QProgressBar]] = []
        self._active_task_signature: tuple[tuple[str, str, str], ...] = ()

        self.setFixedSize(self.COMPACT_WIDTH, self.COMPACT_HEIGHT)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self.surface = QFrame()
        self.surface.setObjectName("shellMiniHudSurface")
        self.surface.setStyleSheet(
            """
            QFrame#shellMiniHudSurface {
                background: qlineargradient(
                    x1: 0, y1: 0, x2: 1, y2: 1,
                    stop: 0 rgba(16, 20, 28, 232),
                    stop: 1 rgba(10, 13, 19, 238)
                );
                border: 1px solid rgba(255, 255, 255, 0.14);
                border-radius: 22px;
            }
            QFrame#shellMiniHudCard {
                background: rgba(255, 255, 255, 0.04);
                border: 1px solid rgba(255, 255, 255, 0.08);
                border-radius: 12px;
            }
            QFrame[hudTaskRow="true"] {
                background: rgba(255, 255, 255, 0.05);
                border: 1px solid rgba(255, 255, 255, 0.09);
                border-radius: 8px;
            }
            QPushButton[hudChip="true"] {
                background: rgba(255, 255, 255, 0.06);
                color: #E5E7EB;
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 11px;
                padding: 2px 8px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton[hudChip="true"]:hover {
                background: rgba(255, 255, 255, 0.14);
                color: #FFFFFF;
                border-color: rgba(255, 255, 255, 0.28);
            }
            QPushButton[hudIcon="true"] {
                background: rgba(255, 255, 255, 0.06);
                color: #D1D5DB;
                border: 1px solid rgba(255, 255, 255, 0.10);
                border-radius: 13px;
                font-size: 13px;
                font-weight: 700;
                padding: 0px;
            }
            QPushButton[hudIcon="true"]:hover {
                background: rgba(255, 255, 255, 0.18);
                color: #FFFFFF;
                border-color: rgba(255, 255, 255, 0.30);
            }
            QPushButton[hudPrimary="true"] {
                background: rgba(16, 185, 129, 0.22);
                color: #34D399;
                border: 1px solid rgba(16, 185, 129, 0.55);
                border-radius: 13px;
                font-size: 13px;
                font-weight: 800;
                padding: 0px;
            }
            QPushButton[hudPrimary="true"]:hover {
                background: rgba(16, 185, 129, 0.38);
                color: #FFFFFF;
                border-color: #10B981;
            }
            QPushButton[hudDanger="true"] {
                background: rgba(239, 68, 68, 0.16);
                color: #FCA5A5;
                border: 1px solid rgba(239, 68, 68, 0.42);
                border-radius: 9px;
                padding: 4px 10px;
                font-size: 11px;
                font-weight: 700;
            }
            QPushButton[hudDanger="true"]:hover {
                background: rgba(239, 68, 68, 0.30);
                color: #FFFFFF;
            }
            QProgressBar[hudTaskBar="ninety_nine"] {
                background: rgba(255, 255, 255, 0.08);
                border: none;
                border-radius: 3px;
            }
            QProgressBar[hudTaskBar="ninety_nine"]::chunk {
                background: #10B981;
                border-radius: 3px;
            }
            QProgressBar[hudTaskBar="damine"] {
                background: rgba(255, 255, 255, 0.08);
                border: none;
                border-radius: 3px;
            }
            QProgressBar[hudTaskBar="damine"]::chunk {
                background: #F59E0B;
                border-radius: 3px;
            }
            """
        )
        outer.addWidget(self.surface)

        root = QVBoxLayout(self.surface)
        root.setContentsMargins(12, 7, 8, 7)
        root.setSpacing(8)

        # Compact floating pill bar
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)

        self.live_dot = QLabel("●")
        self.live_dot.setStyleSheet("color: #10B981; font-size: 10px; background: transparent;")
        top.addWidget(self.live_dot)

        self.brand_label = QLabel("99 OS")
        self.brand_label.setStyleSheet(
            "color: #F9FAFB; font-weight: 800; font-size: 12px; background: transparent;"
        )
        top.addWidget(self.brand_label)

        self.nn_chip = QPushButton("99")
        self.nn_chip.setProperty("hudChip", True)
        self.nn_chip.setFixedHeight(22)
        self.nn_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.nn_chip.setToolTip("나인티나인 최대창으로 열기")
        self.nn_chip.clicked.connect(
            lambda: self.open_maximized_requested.emit("ninety_nine")
        )
        top.addWidget(self.nn_chip)

        self.damine_chip = QPushButton("다미네")
        self.damine_chip.setProperty("hudChip", True)
        self.damine_chip.setFixedHeight(22)
        self.damine_chip.setCursor(Qt.CursorShape.PointingHandCursor)
        self.damine_chip.setToolTip("다미네옷가게 최대창으로 열기")
        self.damine_chip.clicked.connect(
            lambda: self.open_maximized_requested.emit("damine")
        )
        top.addWidget(self.damine_chip)

        self.status_label = QLabel("GPU 0% · 대기 중")
        self.status_label.setStyleSheet(
            "color: #9CA3AF; font-size: 11px; font-weight: 600; background: transparent;"
        )
        top.addWidget(self.status_label, 1)

        self.expand_button = QPushButton("▾")
        self.expand_button.setProperty("hudIcon", True)
        self.expand_button.setFixedSize(26, 26)
        self.expand_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.expand_button.setToolTip("상세 패널 펼치기/접기")
        self.expand_button.clicked.connect(self.toggle_expanded)
        top.addWidget(self.expand_button)

        self.maximize_button = QPushButton("⛶")
        self.maximize_button.setProperty("hudPrimary", True)
        self.maximize_button.setFixedSize(28, 26)
        self.maximize_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.maximize_button.setToolTip("OS 메인 창 최대화 열기")
        self.maximize_button.clicked.connect(
            lambda: self.open_maximized_requested.emit(self._active_store_id)
        )
        top.addWidget(self.maximize_button)

        self.quit_button = QPushButton("×")
        self.quit_button.setProperty("hudIcon", True)
        self.quit_button.setFixedSize(26, 26)
        self.quit_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.quit_button.setToolTip("Ninety-Nine OS 종료")
        self.quit_button.clicked.connect(self.quit_requested.emit)
        top.addWidget(self.quit_button)

        root.addLayout(top)

        # Expandable glass detail card
        self.details = QFrame()
        self.details.setObjectName("shellMiniHudCard")
        detail_layout = QVBoxLayout(self.details)
        detail_layout.setContentsMargins(10, 8, 10, 8)
        detail_layout.setSpacing(6)

        self.detail_label = QLabel(self._detail_text)
        self.detail_label.setStyleSheet(
            "color: #E5E7EB; font-size: 11px; background: transparent;"
        )
        self.detail_label.setWordWrap(True)
        detail_layout.addWidget(self.detail_label)

        # Dynamic active-task gauge container: hidden when idle, created only per running task
        self.active_tasks_container = QWidget()
        self.active_tasks_container.setObjectName("shellMiniHudActiveTasks")
        self.active_tasks_container.setStyleSheet("background: transparent;")
        self.active_tasks_layout = QVBoxLayout(self.active_tasks_container)
        self.active_tasks_layout.setContentsMargins(0, 0, 0, 0)
        self.active_tasks_layout.setSpacing(5)
        self.active_tasks_container.setVisible(False)
        detail_layout.addWidget(self.active_tasks_container)

        meta_row = QHBoxLayout()
        meta_row.setContentsMargins(0, 0, 0, 0)
        self.sales_label = QLabel("오늘 매출 ₩0")
        self.sales_label.setStyleSheet(
            "color: #10B981; font-size: 11px; font-weight: 700; background: transparent;"
        )
        meta_row.addWidget(self.sales_label)
        meta_row.addStretch(1)
        self.schedule_label = QLabel(self._damine_schedule_text)
        self.schedule_label.setStyleSheet(
            "color: #F59E0B; font-size: 11px; font-weight: 600; background: transparent;"
        )
        meta_row.addWidget(self.schedule_label)
        detail_layout.addLayout(meta_row)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 2, 0, 0)
        actions_row.setSpacing(6)
        self.open_main_button = QPushButton("⛶ 최대창 열기")
        self.open_main_button.setProperty("hudChip", True)
        self.open_main_button.setFixedHeight(26)
        self.open_main_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.open_main_button.clicked.connect(
            lambda: self.open_maximized_requested.emit(self._active_store_id)
        )
        actions_row.addWidget(self.open_main_button, 1)

        self.remote_update_button = QPushButton("🔄 원격 업데이트")
        self.remote_update_button.setProperty("hudChip", True)
        self.remote_update_button.setFixedHeight(26)
        self.remote_update_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.remote_update_button.clicked.connect(self._on_remote_update_clicked)
        self._remote_update_done.connect(self._on_remote_update_finished)
        actions_row.addWidget(self.remote_update_button)

        self.stop_button = QPushButton("⏹ 작업 중지")
        self.stop_button.setProperty("hudDanger", True)
        self.stop_button.setFixedHeight(26)
        self.stop_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.stop_button.setVisible(False)
        self.stop_button.clicked.connect(self.stop_tasks_requested.emit)
        actions_row.addWidget(self.stop_button)
        detail_layout.addLayout(actions_row)

        self.details.setVisible(False)
        root.addWidget(self.details)

    def _on_remote_update_clicked(self) -> None:
        self.remote_update_requested.emit()
        self.remote_update_button.setEnabled(False)
        self.remote_update_button.setText("⏳ 업데이트 중...")

        def _worker() -> None:
            try:
                from nnos.config.paths import StorageConfig
                from nnos.config.secure_store import SecureStore, default_secure_store_path
                from nnos.hub.sync_client import RemoteHubClient

                store = SecureStore(default_secure_store_path(StorageConfig.load()))
                url = str(store.get("remote_hub_url") or "").strip()
                token = str(store.get("remote_hub_token") or "").strip()
                if not url:
                    self._remote_update_done.emit(False, "허브 주소 미설정")
                    return
                client = RemoteHubClient(url, api_token=token)
                res = client.trigger_self_update(force_restart=True)
                after = str(res.get("after_commit") or "").strip()
                msg = f"✓ 완료 ({after})" if after else "✓ 업데이트 완료"
                self._remote_update_done.emit(True, msg)
            except Exception as exc:
                self._remote_update_done.emit(False, f"실패: {type(exc).__name__}")

        threading.Thread(target=_worker, name="nnos-minihud-update", daemon=True).start()

    def _on_remote_update_finished(self, ok: bool, label: str) -> None:
        self.remote_update_button.setText(label)
        self.remote_update_button.setEnabled(True)
        QTimer.singleShot(
            4000,
            lambda: self.remote_update_button.setText("🔄 원격 업데이트"),
        )

    def set_opacity_percent(self, percent: int) -> int:
        """Apply user-selected HUD opacity (30%–100%) immediately."""
        clamped = clamp_hud_opacity_pct(percent)
        self._opacity_pct = clamped
        self._idle_opacity = clamped / 100.0
        self._hover_opacity = min(1.0, max(self._idle_opacity, self._idle_opacity + 0.14))
        self.setWindowOpacity(self._hover_opacity if self._hovered else self._idle_opacity)
        return clamped

    def opacity_percent(self) -> int:
        return self._opacity_pct

    def _computed_expanded_height(self) -> int:
        row_count = len(self._active_tasks)
        if row_count <= 0:
            return self.EXPANDED_IDLE_HEIGHT
        return self.EXPANDED_IDLE_HEIGHT + row_count * self.ACTIVE_TASK_ROW_HEIGHT

    def _sync_window_size(self) -> None:
        target_height = (
            self._computed_expanded_height() if self._expanded else self.COMPACT_HEIGHT
        )
        self.setFixedSize(self.COMPACT_WIDTH, target_height)

    def _clear_active_task_rows(self) -> None:
        for row_frame, _pct_label, _bar in self._active_task_rows:
            self.active_tasks_layout.removeWidget(row_frame)
            row_frame.setParent(None)
            row_frame.deleteLater()
        self._active_task_rows.clear()
        self._active_task_signature = ()

    @staticmethod
    def _format_task_progress(value: int, total: int) -> str:
        if total > 0:
            clamped = min(max(0, value), total)
            pct = min(100, clamped * 100 // total)
            return f"{pct}% ({clamped}/{total})"
        return "진행 중"

    def _sync_active_task_rows(self, tasks: list[dict[str, object]]) -> None:
        self._active_tasks = tasks
        if not tasks:
            if self._active_task_rows:
                self._clear_active_task_rows()
            self.active_tasks_container.setVisible(False)
            self._sync_window_size()
            return

        signature = tuple(
            (
                str(item.get("store_id") or "ninety_nine"),
                str(item.get("store_name") or ""),
                str(item.get("label") or ""),
            )
            for item in tasks
        )
        if signature == self._active_task_signature and len(self._active_task_rows) == len(tasks):
            for item, (_row, pct_label, bar) in zip(tasks, self._active_task_rows, strict=True):
                val = max(0, int(item.get("value") or 0))
                tot = max(0, int(item.get("total") or 0))
                pct_label.setText(self._format_task_progress(val, tot))
                if tot > 0:
                    bar.setRange(0, tot)
                    bar.setValue(min(val, tot))
                else:
                    bar.setRange(0, 0)
            self.active_tasks_container.setVisible(True)
            return

        self._clear_active_task_rows()
        for item in tasks:
            store_id, store_name = _normalize_store_badge(
                str(item.get("store_id") or "ninety_nine"),
                str(item.get("store_name") or ""),
            )
            label_text = str(item.get("label") or f"{store_name} 작업 중").strip()
            val = max(0, int(item.get("value") or 0))
            tot = max(0, int(item.get("total") or 0))

            row_frame = QFrame()
            row_frame.setProperty("hudTaskRow", True)
            row_layout = QVBoxLayout(row_frame)
            row_layout.setContentsMargins(8, 5, 8, 6)
            row_layout.setSpacing(4)

            header = QHBoxLayout()
            header.setContentsMargins(0, 0, 0, 0)
            header.setSpacing(6)

            badge = QLabel(store_name)
            if store_id == "damine":
                badge_style = (
                    "background: rgba(245, 158, 11, 0.20); color: #FBBF24; "
                    "border: 1px solid rgba(245, 158, 11, 0.48); border-radius: 6px; "
                    "padding: 1px 6px; font-size: 10px; font-weight: 800;"
                )
            else:
                badge_style = (
                    "background: rgba(16, 185, 129, 0.20); color: #34D399; "
                    "border: 1px solid rgba(16, 185, 129, 0.48); border-radius: 6px; "
                    "padding: 1px 6px; font-size: 10px; font-weight: 800;"
                )
            badge.setStyleSheet(badge_style)
            header.addWidget(badge)

            title = QLabel(label_text)
            title.setStyleSheet(
                "color: #F3F4F6; font-size: 11px; font-weight: 600; background: transparent;"
            )
            header.addWidget(title, 1)

            pct_label = QLabel(self._format_task_progress(val, tot))
            pct_label.setStyleSheet(
                "color: #9CA3AF; font-size: 10px; font-weight: 700; background: transparent;"
            )
            header.addWidget(pct_label)
            row_layout.addLayout(header)

            bar = QProgressBar()
            bar.setProperty("hudTaskBar", store_id)
            bar.setFixedHeight(6)
            bar.setTextVisible(False)
            if tot > 0:
                bar.setRange(0, tot)
                bar.setValue(min(val, tot))
            else:
                bar.setRange(0, 0)
            row_layout.addWidget(bar)

            self.active_tasks_layout.addWidget(row_frame)
            self._active_task_rows.append((row_frame, pct_label, bar))

        self._active_task_signature = signature
        self.active_tasks_container.setVisible(True)
        self._sync_window_size()

    def position_top_right(self) -> None:
        """Place the floating HUD cleanly near the top-right edge of the primary screen."""
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        x = max(geo.left() + 12, geo.right() - self.width() - 18)
        y = max(geo.top() + 12, geo.top() + 18)
        self.move(x, y)
        self._positioned = True

    def showEvent(self, event: object) -> None:
        if not self._positioned:
            self.position_top_right()
        super().showEvent(event)  # type: ignore[arg-type]

    def toggle_expanded(self) -> None:
        self._expanded = not self._expanded
        self.details.setVisible(self._expanded)
        self.expand_button.setText("▴" if self._expanded else "▾")
        radius = 16 if self._expanded else 22
        self.surface.setStyleSheet(
            self.surface.styleSheet().replace(
                f"border-radius: {22 if self._expanded else 16}px;",
                f"border-radius: {radius}px;",
                1,
            )
        )
        self._sync_window_size()

    def update_state(
        self,
        *,
        active_store_id: str | None = None,
        gpu_util_pct: int | None = None,
        status_text: str | None = None,
        detail_text: str | None = None,
        damine_schedule_text: str | None = None,
        daily_sales_krw: int | None = None,
        progress_value: int | None = None,
        progress_total: int | None = None,
        has_active_task: bool | None = None,
        active_tasks: Sequence[dict[str, object]] | None = None,
    ) -> None:
        if active_store_id is not None:
            self._active_store_id = active_store_id
        if gpu_util_pct is not None:
            self._gpu_util_pct = min(100, max(0, gpu_util_pct))
        if status_text is not None:
            self._status_text = status_text.strip() or "대기 중"
        if detail_text is not None:
            self._detail_text = detail_text
        if damine_schedule_text is not None:
            self._damine_schedule_text = damine_schedule_text
        if daily_sales_krw is not None:
            self._daily_sales_krw = max(0, daily_sales_krw)
        if progress_value is not None:
            self._progress_value = max(0, progress_value)
        if progress_total is not None:
            self._progress_total = max(0, progress_total)

        resolved_tasks: list[dict[str, object]]
        if active_tasks is not None:
            resolved_tasks = [dict(item) for item in active_tasks]
            self._has_active_task = (
                bool(has_active_task) if has_active_task is not None else bool(resolved_tasks)
            )
        else:
            if has_active_task is not None:
                self._has_active_task = bool(has_active_task)
            if self._has_active_task:
                sid, sname = _normalize_store_badge(self._active_store_id)
                resolved_tasks = [
                    {
                        "store_id": sid,
                        "store_name": sname,
                        "label": self._status_text,
                        "value": self._progress_value,
                        "total": self._progress_total,
                    }
                ]
            else:
                resolved_tasks = []

        self._sync_active_task_rows(resolved_tasks)

        dot_color = "#F59E0B" if self._has_active_task else "#10B981"
        self.live_dot.setStyleSheet(
            f"color: {dot_color}; font-size: 10px; background: transparent;"
        )
        if resolved_tasks:
            if len(resolved_tasks) == 1:
                first = resolved_tasks[0]
                _sid, sname = _normalize_store_badge(
                    str(first.get("store_id") or self._active_store_id),
                    str(first.get("store_name") or ""),
                )
                label = str(first.get("label") or self._status_text)
                val = max(0, int(first.get("value") or 0))
                tot = max(0, int(first.get("total") or 0))
                if tot > 0:
                    pct = min(100, val * 100 // tot)
                    self.status_label.setText(f"[{sname}] {label} {pct}%")
                else:
                    self.status_label.setText(f"[{sname}] {label}")
            else:
                store_names: list[str] = []
                for item in resolved_tasks:
                    _sid, sname = _normalize_store_badge(
                        str(item.get("store_id") or "ninety_nine"),
                        str(item.get("store_name") or ""),
                    )
                    if sname not in store_names:
                        store_names.append(sname)
                prefix = "·".join(store_names)
                self.status_label.setText(f"[{prefix}] 작업 {len(resolved_tasks)}건 진행 중")
        else:
            self.status_label.setText(f"GPU {self._gpu_util_pct}% · {self._status_text}")

        self.detail_label.setText(self._detail_text)
        self.sales_label.setText(f"오늘 매출 ₩{self._daily_sales_krw:,}")
        self.schedule_label.setText(self._damine_schedule_text)
        self.stop_button.setVisible(self._has_active_task)

    def enterEvent(self, event: QEvent | None) -> None:
        self._hovered = True
        self.setWindowOpacity(self._hover_opacity)
        super().enterEvent(event)  # type: ignore[arg-type]

    def leaveEvent(self, event: QEvent | None) -> None:
        self._hovered = False
        self.setWindowOpacity(self._idle_opacity)
        super().leaveEvent(event)  # type: ignore[arg-type]

    def mouseDoubleClickEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self.open_maximized_requested.emit(self._active_store_id)
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent | None) -> None:
        if event is None:
            return
        if self._drag_origin is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_origin)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent | None) -> None:
        self._drag_origin = None
        if event is None:
            return
        super().mouseReleaseEvent(event)

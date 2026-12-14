"""Always-on-top compact telemetry overlay for background operations."""

from __future__ import annotations

from PyQt6.QtCore import QEvent, QPoint, Qt, pyqtSignal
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
        self.setWindowOpacity(0.86)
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
            self.progress_bar.setRange(0, 0 if self._task_label != "대기 중" else 100)
            self.progress_bar.setValue(0)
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

    Starts discreetly in the top-right corner of the desktop at low idle opacity,
    fades crisply on hover, and launches the main OS window maximized on click.
    """

    open_maximized_requested = pyqtSignal(str, arguments=())
    stop_tasks_requested = pyqtSignal(arguments=())
    quit_requested = pyqtSignal(arguments=())

    COMPACT_WIDTH = 408
    COMPACT_HEIGHT = 44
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
        self.setWindowOpacity(self.IDLE_OPACITY)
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
            QProgressBar#shellMiniHudProgress {
                background: rgba(255, 255, 255, 0.08);
                border: none;
                border-radius: 3px;
            }
            QProgressBar#shellMiniHudProgress::chunk {
                background: #10B981;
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

        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("shellMiniHudProgress")
        self.progress_bar.setFixedHeight(6)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        detail_layout.addWidget(self.progress_bar)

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
        self.setFixedSize(
            self.COMPACT_WIDTH,
            self.EXPANDED_HEIGHT if self._expanded else self.COMPACT_HEIGHT,
        )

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
        if has_active_task is not None:
            self._has_active_task = bool(has_active_task)

        dot_color = "#F59E0B" if self._has_active_task else "#10B981"
        self.live_dot.setStyleSheet(
            f"color: {dot_color}; font-size: 10px; background: transparent;"
        )
        if self._has_active_task and self._progress_total > 0:
            pct = min(100, self._progress_value * 100 // self._progress_total)
            self.status_label.setText(f"{self._status_text} {pct}%")
            self.progress_bar.setRange(0, self._progress_total)
            self.progress_bar.setValue(min(self._progress_value, self._progress_total))
        elif self._has_active_task:
            self.status_label.setText(self._status_text)
            self.progress_bar.setRange(0, 0)
        else:
            self.status_label.setText(f"GPU {self._gpu_util_pct}% · {self._status_text}")
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
        self.detail_label.setText(self._detail_text)
        self.sales_label.setText(f"오늘 매출 ₩{self._daily_sales_krw:,}")
        self.schedule_label.setText(self._damine_schedule_text)
        self.stop_button.setVisible(self._has_active_task)

    def enterEvent(self, event: QEvent | None) -> None:
        self.setWindowOpacity(self.HOVER_OPACITY)
        super().enterEvent(event)  # type: ignore[arg-type]

    def leaveEvent(self, event: QEvent | None) -> None:
        self.setWindowOpacity(self.IDLE_OPACITY)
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

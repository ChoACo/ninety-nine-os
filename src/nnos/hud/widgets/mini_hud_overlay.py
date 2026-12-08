"""Always-on-top compact telemetry overlay for background operations."""

from __future__ import annotations

from PyQt6.QtCore import QPoint, Qt, pyqtSignal
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import (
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
        self.setWindowOpacity(0.92)
        self.setStyleSheet(
            DARK_MONOCHROME_QSS
            + " QWidget#miniHudOverlay { background: #15171C; border: 1px solid #3A414E;"
            " border-radius: 10px; }"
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

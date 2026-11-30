"""Dark monochrome theme primitives for the mission-control HUD."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QLabel, QWidget

BACKGROUND = "#121212"
CARD = "#1a1a1d"
BUTTON = "#242428"
FOREGROUND = "#f4f4f5"
MUTED = "#8b8b92"
SUCCESS = "#10b981"
WARNING = "#f59e0b"
ERROR = "#ef4444"

DARK_MONOCHROME_QSS = f"""
QWidget {{
    background-color: {BACKGROUND};
    color: {FOREGROUND};
    font-family: "Segoe UI", "Noto Sans KR", sans-serif;
    font-size: 13px;
}}
QFrame#card, QWidget#card {{
    background-color: {CARD}; border: 1px solid #29292d; border-radius: 10px;
}}
QPushButton {{
    background-color: {BUTTON}; color: {FOREGROUND}; border: 1px solid #333338;
    border-radius: 7px; padding: 8px 12px;
}}
QPushButton:hover {{ background-color: #303036; }}
QPushButton:pressed {{ background-color: #3a3a42; }}
QPushButton:disabled {{ color: #626269; background-color: #1b1b1f; }}
QLineEdit, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QListWidget, QComboBox, QTreeWidget {{
    background-color: #18181b; color: {FOREGROUND}; border: 1px solid #333338;
    border-radius: 6px; padding: 6px;
}}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; }}
QProgressBar {{
    background-color: #29292d; color: {FOREGROUND}; border: 0; border-radius: 4px;
    text-align: center; height: 8px;
}}
QProgressBar::chunk {{ background-color: {FOREGROUND}; border-radius: 4px; }}
QScrollBar:vertical {{ background: {BACKGROUND}; width: 8px; }}
QScrollBar::handle:vertical {{ background: #3b3b42; min-height: 24px; border-radius: 4px; }}
QHeaderView::section {{ background: {CARD}; color: {MUTED}; border: 0; padding: 6px; }}
QToolTip {{ background: {CARD}; color: {FOREGROUND}; border: 1px solid #444; }}
"""

_STATUS_COLORS = {
    "success": SUCCESS,
    "succeeded": SUCCESS,
    "done": SUCCESS,
    "normal": SUCCESS,
    "warning": WARNING,
    "running": WARNING,
    "degraded_80": WARNING,
    "error": ERROR,
    "failed": ERROR,
    "blocked_100": ERROR,
    "interrupted_by_sleep": ERROR,
}


def status_color(status: str) -> str:
    """Resolve a state tint; unknown and idle states stay neutral."""
    return _STATUS_COLORS.get(status.casefold(), MUTED)


class StatusBadge(QLabel):
    """Compact state label with a monochrome surface and state-only tint."""

    def __init__(self, status: str, parent: QWidget | None = None) -> None:
        super().__init__(status.replace("_", " "), parent)
        self.set_status(status)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setContentsMargins(8, 3, 8, 3)

    def set_status(self, status: str) -> None:
        self.setText(status.replace("_", " "))
        self.setStyleSheet(
            f"color: {status_color(status)}; background: #222226; "
            "border: 1px solid #333338; border-radius: 9px; font-size: 11px;"
        )


class HealthSignal(QWidget):
    """Tiny status light used in the master bar."""

    def __init__(self, color: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._color = QColor(color)
        self.setFixedSize(10, 10)

    def set_color(self, color: str) -> None:
        self._color = QColor(color)
        self.update()

    def paintEvent(self, event: object) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(self._color)
        painter.drawEllipse(1, 1, 8, 8)
        painter.end()

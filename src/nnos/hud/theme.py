"""Shared premium dark theme, semantic state labels, and status pills."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QLabel, QWidget

BASE = "#0D0E11"
SURFACE = "#15171C"
ELEVATED = "#1C1F26"
BORDER = "#262A34"
BACKGROUND = BASE
CARD = SURFACE
BUTTON = ELEVATED
FOREGROUND = "#F4F5F7"
MUTED = "#9CA3AF"
SUCCESS = "#10B981"
WARNING = "#F59E0B"
ERROR = "#EF4444"
BLUE = "#60A5FA"
CYAN = "#22D3EE"
GOLD = "#D4A853"

DARK_MONOCHROME_QSS = f"""
QWidget {{
    background-color: {BASE}; color: {FOREGROUND};
    font-family: "Segoe UI", "Noto Sans KR", sans-serif; font-size: 13px;
}}
QFrame#card, QWidget#card {{
    background-color: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px;
}}
QPushButton {{
    background-color: {ELEVATED}; color: {FOREGROUND}; border: 1px solid #2E3340;
    border-radius: 7px; padding: 7px 11px;
}}
QPushButton:hover {{ background-color: #292D37; border-color: #414858; }}
QPushButton:pressed {{ background-color: #323846; }}
QPushButton:disabled {{ color: #626977; background-color: #17191E; border-color: #242731; }}
QPushButton[variant="primary"] {{
    background-color: #10B981; border: 1px solid #10B981; color: #FFFFFF; font-weight: 700;
}}
QPushButton[variant="primary"]:hover {{ background-color: #059669; border-color: #059669; }}
QPushButton[variant="ai"] {{
    background-color: #1E2235; border: 1px solid #4F46E5; color: #C7D2FE;
}}
QPushButton[variant="ai"]:hover {{ background-color: #292D48; }}
QPushButton[variant="danger"] {{
    background-color: #26171A; border: 1px solid #7F1D1D; color: #FCA5A5;
}}
QPushButton[variant="danger"]:hover {{
    background-color: #DC2626; border-color: #DC2626; color: #FFFFFF;
}}
QPushButton[variant="subtle"] {{ background-color: {ELEVATED}; border-color: #2E3340; }}
QPushButton[navActive="true"] {{
    background-color: #232A30; border: 1px solid #303A3F; border-left: 3px solid #10B981;
    color: #ECFDF5; font-weight: 700; text-align: left; padding-left: 10px;
}}
QLineEdit, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit, QListWidget,
QComboBox, QTreeWidget {{
    background-color: #111318; color: {FOREGROUND}; border: 1px solid #2E3340;
    border-radius: 6px; padding: 6px;
}}
QSpinBox, QDoubleSpinBox {{ qproperty-alignment: AlignRight; padding-right: 8px; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ width: 0px; border: none; }}
QCheckBox {{ spacing: 8px; }}
QCheckBox::indicator {{ width: 15px; height: 15px; }}
QProgressBar {{
    background-color: #292D37; color: {FOREGROUND}; border: 0; border-radius: 4px;
    text-align: center; height: 8px;
}}
QProgressBar::chunk {{ background-color: {SUCCESS}; border-radius: 4px; }}
QScrollBar:vertical {{ background: {BASE}; width: 8px; }}
QScrollBar::handle:vertical {{ background: #3B414E; min-height: 24px; border-radius: 4px; }}
QHeaderView::section {{ background: {SURFACE}; color: {MUTED}; border: 0; padding: 6px; }}
QToolTip {{ background: {SURFACE}; color: {FOREGROUND}; border: 1px solid #444B59; }}
"""

_STATUS_LABELS: dict[str, tuple[str, str]] = {
    "MEN": ("남성", BLUE),
    "WOMEN": ("여성", "#F472B6"),
    "UNISEX": ("공용", CYAN),
    "KIDS": ("아동", GOLD),
    "LISTED": ("판매중", SUCCESS),
    "ACTIVE": ("판매중", SUCCESS),
    "LISTED_ACTIVE": ("판매중", SUCCESS),
    "ROTATING": ("순환 판매중", SUCCESS),
    "VISIBLE": ("판매중", SUCCESS),
    "AVAILABLE": ("판매중", SUCCESS),
    "SELLING": ("판매중", SUCCESS),
    "HIDDEN": ("숨김", MUTED),
    "DELISTED": ("숨김", MUTED),
    "SOLD": ("판매완료", BLUE),
    "SOLD_HERE": ("판매완료", BLUE),
    "DRAFT": ("미등록", MUTED),
    "SOURCED": ("사입 완료", MUTED),
    "PHOTOGRAPHED": ("촬영 완료", BLUE),
    "ANALYZED": ("분석 완료", BLUE),
    "LIQUIDATED": ("처분 완료", MUTED),
    "RESERVED": ("등록 대기", WARNING),
    "DELIST_QUEUED": ("숨김 처리 중", WARNING),
    "RECONCILE_REQUIRED": ("확인 필요", ERROR),
    "READY": ("미등록", MUTED),
    "UNLISTED": ("미등록", MUTED),
    "DIRTY": ("수정 미반영", WARNING),
    "CLEAN": ("동기화됨", SUCCESS),
    "SYNCED": ("동기화됨", SUCCESS),
    "PEAK": ("제철", BLUE),
    "SHOULDER": ("환절기", CYAN),
    "OFF_SEASON": ("역시즌", MUTED),
    "HIGH_END": ("고가", GOLD),
    "MAINSTREAM": ("주류", BLUE),
    "NON_MAINSTREAM": ("비주류", MUTED),
    "SUCCEEDED": ("완료", SUCCESS),
    "SUCCESS": ("완료", SUCCESS),
    "FAILED": ("실패", ERROR),
    "PENDING": ("대기", WARNING),
    "APPROVED": ("승인됨", SUCCESS),
    "APPLIED": ("반영완료", SUCCESS),
    "REJECTED": ("반려됨", ERROR),
    "IDLE": ("대기 중", MUTED),
    "RUNNING": ("진행 중", WARNING),
    "ERROR": ("오류", ERROR),
    "SKIPPED": ("건너뜀", MUTED),
    "NOT_APPLIED": ("미적용", MUTED),
    "NORMAL": ("정상", SUCCESS),
    "DEGRADED_80": ("예산 주의", WARNING),
    "BLOCKED_100": ("예산 초과", ERROR),
    "INTERRUPTED_BY_SLEEP": ("수면 중 중단", ERROR),
    "ALL_SEASON": ("사계절", CYAN),
}


def status_label(status: str) -> str:
    """Return a Korean display label for known enum values."""
    normalized = status.strip().upper()
    return _STATUS_LABELS.get(normalized, (status.replace("_", " "), MUTED))[0]


def status_color(status: str) -> str:
    """Resolve a semantic tint; unknown and idle states stay neutral."""
    normalized = status.strip().upper()
    return _STATUS_LABELS.get(normalized, ("", MUTED))[1]


class StatusBadge(QLabel):
    """Compact Korean state label with a semantic pill tint."""

    def __init__(self, status: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.set_status(status)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setContentsMargins(8, 3, 8, 3)

    def set_status(self, status: str) -> None:
        self.setText(status_label(status))
        tint = status_color(status)
        self.setStyleSheet(
            f"color: {tint}; background: #20232B; border: 1px solid {tint}; "
            "border-radius: 9px; font-size: 11px; font-weight: 600;"
        )


class HealthSignal(QWidget):
    """Tiny status light used in the telemetry bar."""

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

"""Shared premium dark theme, semantic state labels, and status pills.

PR-31.5 unifies every HUD screen on this single palette. Views should prefer
semantic ``role`` / ``variant`` properties over ad-hoc inline stylesheets.
"""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor, QPainter
from PyQt6.QtWidgets import QLabel, QWidget

# ---------------------------------------------------------------- palette
BASE = "#0E1015"  # application canvas
SURFACE = "#14171E"  # surface cards
ELEVATED = "#1A1E28"  # inputs and secondary surfaces
BORDER = "#252A36"
BACKGROUND = BASE
CARD = SURFACE
BUTTON = ELEVATED
FOREGROUND = "#ECEFF4"
MUTED = "#8B93A7"
SUCCESS = "#10B981"
ACCENT = SUCCESS
ACCENT_HOVER = "#059669"
WARNING = "#F59E0B"
ERROR = "#EF4444"
BLUE = "#60A5FA"
CYAN = "#22D3EE"
GOLD = "#D4A853"

# Backwards-compatible aliases used by older widgets.
PRIMARY = ACCENT
PRIMARY_HOVER = ACCENT_HOVER

DARK_MONOCHROME_QSS = f"""
QWidget {{
    background-color: {BASE}; color: {FOREGROUND};
    font-family: "Segoe UI", "Noto Sans KR", sans-serif; font-size: 13px;
}}

/* ------------------------------------------------------ surfaces */
QFrame#card, QWidget#card,
QFrame[role="surfaceCard"], QFrame[role="kpiCard"], QFrame[role="toolbarCard"] {{
    background-color: {SURFACE}; border: 1px solid {BORDER}; border-radius: 10px;
}}
QFrame[role="kpiCard"] {{ border-radius: 10px; }}
QFrame[role="toolbarCard"] {{ background-color: {ELEVATED}; }}
QFrame[role="dangerCard"] {{
    background-color: #1C1519; border: 1px solid #6B3038; border-radius: 10px;
}}

/* ------------------------------------------------ typography roles */
QLabel {{ background: transparent; }}
QLabel[role="pageTitle"] {{
    color: {FOREGROUND}; font-size: 18px; font-weight: 700;
    padding: 0; background: transparent;
}}
QLabel[role="pageSubtitle"] {{
    color: {MUTED}; font-size: 12px; font-weight: 400;
    padding: 0; background: transparent;
}}
QLabel[role="sectionTitle"] {{
    color: {FOREGROUND}; font-size: 13px; font-weight: 700;
    padding: 0; background: transparent;
}}
QLabel[role="caption"] {{ color: {MUTED}; font-size: 11px; background: transparent; }}
QLabel[role="metricValue"] {{
    color: {FOREGROUND}; font-size: 22px; font-weight: 700; background: transparent;
}}
QLabel[tone="positive"] {{ color: {SUCCESS}; }}
QLabel[tone="negative"] {{ color: {ERROR}; }}
QLabel[tone="warning"] {{ color: {WARNING}; }}
QLabel[role="emptyState"] {{
    background-color: {SURFACE}; border: 1px solid {BORDER};
    border-radius: 10px; padding: 36px; color: {SUCCESS};
    font-size: 18px; font-weight: 700;
}}
QLabel[role="statusPill"] {{
    color: {MUTED}; background-color: {ELEVATED}; border: 1px solid {BORDER};
    border-radius: 6px; padding: 4px 8px; font-size: 11px;
}}
QLabel[role="badge"] {{
    color: {MUTED}; background-color: {ELEVATED}; border: 1px solid {BORDER};
    border-radius: 6px; padding: 5px 7px; font-size: 11px;
}}
QPushButton[role="listAction"] {{
    text-align: left; font-size: 11px; padding: 4px 8px;
}}
QPushButton[role="chip"] {{ padding: 5px 8px; border-radius: 12px; }}
QPushButton[role="chip"]:checked {{
    background-color: #242C39; border-color: #44516A; color: {FOREGROUND};
}}

/* ------------------------------------------------------- buttons */
QPushButton {{
    background-color: {ELEVATED}; color: {FOREGROUND}; border: 1px solid #2E3340;
    border-radius: 7px; padding: 7px 11px;
}}
QPushButton:hover {{ background-color: #232936; border-color: #3A4254; }}
QPushButton:pressed {{ background-color: #2A3140; }}
QPushButton:disabled {{ color: #626977; background-color: #171A21; border-color: #242731; }}
QPushButton[variant="primary"] {{
    background-color: {ACCENT}; border: 1px solid {ACCENT}; color: #FFFFFF;
    font-weight: 700;
}}
QPushButton[variant="primary"]:hover {{
    background-color: {ACCENT_HOVER}; border-color: {ACCENT_HOVER};
}}
QPushButton[variant="subtle"] {{
    background-color: transparent; border-color: {BORDER}; color: {MUTED};
}}
QPushButton[variant="subtle"]:hover {{
    background-color: {ELEVATED}; border-color: #3A4254; color: {FOREGROUND};
}}
QPushButton[variant="danger"] {{
    background-color: #26171A; border: 1px solid #7F1D1D; color: #FCA5A5;
}}
QPushButton[variant="danger"]:hover {{
    background-color: #DC2626; border-color: #DC2626; color: #FFFFFF;
}}
QPushButton[variant="ai"] {{
    background-color: #1E2235; border: 1px solid #4F46E5; color: #C7D2FE;
}}
QPushButton[variant="ai"]:hover {{ background-color: #292D48; }}
QPushButton[navActive="true"] {{
    background-color: #1B2430; border: 1px solid #2C3A46;
    border-left: 3px solid {ACCENT}; color: #ECFDF5; font-weight: 700;
    text-align: left; padding-left: 10px;
}}
QPushButton[subNavActive="true"] {{
    color: {FOREGROUND}; background-color: #1D2532;
    border-left: 2px solid {ACCENT}; font-weight: 700;
}}
QPushButton[accordionHeader="true"] {{ text-align: left; padding: 0 8px; }}
QPushButton[subNavButton="true"] {{
    text-align: left; padding: 0 8px 0 12px; border: 0;
    border-left: 2px solid transparent; border-radius: 0 5px 5px 0;
    color: {MUTED}; background: transparent;
}}
QPushButton[subNavButton="true"]:hover {{
    color: {FOREGROUND}; background-color: {ELEVATED};
}}

/* -------------------------------------------------------- inputs */
QLineEdit, QSpinBox, QDoubleSpinBox, QPlainTextEdit, QTextEdit, QListWidget,
QComboBox, QTreeWidget {{
    background-color: {ELEVATED}; color: {FOREGROUND}; border: 1px solid #2E3340;
    border-radius: 6px; padding: 6px; selection-background-color: {ACCENT};
}}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QPlainTextEdit:focus,
QTextEdit:focus, QComboBox:focus {{
    border-color: {ACCENT};
}}
QSpinBox, QDoubleSpinBox {{ qproperty-alignment: AlignRight; padding-right: 8px; }}
QAbstractSpinBox::up-button, QAbstractSpinBox::down-button {{ width: 0px; border: none; }}
QCheckBox {{ spacing: 8px; background: transparent; }}
QCheckBox::indicator {{ width: 15px; height: 15px; }}
QComboBox QAbstractItemView {{
    background-color: {SURFACE}; border: 1px solid {BORDER};
    selection-background-color: {ELEVATED};
}}

/* ------------------------------------------------------ progress */
QProgressBar {{
    background-color: {ELEVATED}; color: {FOREGROUND};
    border: 1px solid {BORDER}; border-radius: 6px;
    text-align: center; min-height: 20px;
    font-size: 11px; font-weight: 600;
}}
QProgressBar::chunk {{ background-color: {ACCENT}; border-radius: 5px; }}

/* --------------------------------------------------------- tabs */
QTabWidget::pane {{ border: 1px solid {BORDER}; border-radius: 8px; top: -1px; }}
QTabBar::tab {{
    background: transparent; color: {MUTED}; padding: 7px 12px;
    border: 1px solid transparent; border-bottom: 2px solid transparent;
}}
QTabBar::tab:selected {{ color: {FOREGROUND}; border-bottom: 2px solid {ACCENT}; }}
QTabBar::tab:hover {{ color: {FOREGROUND}; }}

/* ------------------------------------------------------- tables */
QTableWidget, QTableView {{
    background-color: {SURFACE}; alternate-background-color: #171B23;
    color: {FOREGROUND}; border: 1px solid {BORDER}; border-radius: 8px;
    gridline-color: {BORDER}; selection-background-color: #1F2937;
    selection-color: {FOREGROUND}; outline: 0;
}}
QTableWidget::item, QTableView::item {{ padding: 4px 6px; border-bottom: 1px solid {BORDER}; }}
QTableWidget::item:hover, QTableView::item:hover {{ background-color: #1C222D; }}
QTableWidget::item:selected, QTableView::item:selected {{
    background-color: #202B38; color: {FOREGROUND};
}}
QHeaderView {{ background-color: {SURFACE}; border: 0; }}
QHeaderView::section {{
    background-color: {SURFACE}; color: {MUTED}; border: 0;
    border-bottom: 1px solid {BORDER}; border-right: 1px solid {BORDER};
    padding: 0 8px; height: 34px; font-size: 11px; font-weight: 600;
}}
QHeaderView::section:hover {{ color: {FOREGROUND}; background-color: {ELEVATED}; }}
QTableCornerButton::section {{ background-color: {SURFACE}; border: 0; }}

/* ------------------------------------------------------ scrollbars */
QScrollBar:vertical {{ background: {BASE}; width: 8px; margin: 0; }}
QScrollBar::handle:vertical {{
    background: #333B4A; min-height: 24px; border-radius: 4px;
}}
QScrollBar::handle:vertical:hover {{ background: #414B5E; }}
QScrollBar:horizontal {{ background: {BASE}; height: 8px; margin: 0; }}
QScrollBar::handle:horizontal {{
    background: #333B4A; min-width: 24px; border-radius: 4px;
}}
QScrollBar::handle:horizontal:hover {{ background: #414B5E; }}
QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; border: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* --------------------------------------------------------- misc */
QSplitter::handle {{ background-color: {BORDER}; }}
QToolTip {{
    background-color: {SURFACE}; color: {FOREGROUND};
    border: 1px solid #444B59; padding: 4px;
}}
QListWidget::item {{ border-radius: 6px; }}
QListWidget::item:selected {{ background-color: #202B38; color: {FOREGROUND}; }}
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
            f"color: {tint}; background: {ELEVATED}; border: 1px solid {tint}; "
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

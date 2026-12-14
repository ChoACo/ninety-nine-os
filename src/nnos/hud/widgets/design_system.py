"""Shared HUD design-system primitives introduced in PR-31.5.

Screens use semantic QSS roles instead of ad-hoc inline stylesheets so the
palette and spacing stay consistent across every workspace.
"""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QTableView,
    QTableWidget,
    QWidget,
)

PAGE_MARGINS = (16, 14, 16, 14)
SECTION_SPACING = 12
TABLE_HEADER_HEIGHT = 34
TABLE_ROW_HEIGHT = 30
TABLE_ROW_HEIGHT_WITH_THUMBNAILS = 58
PROGRESS_BAR_HEIGHT = 22

TableLike = QTableWidget | QTableView


class PageHeader(QWidget):
    """Title/subtitle row with right-aligned action slot for page toolbars."""

    def __init__(self, title: str, subtitle: str = "") -> None:
        super().__init__()
        self.setObjectName("pageHeader")
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(10)

        self.title_label = QLabel(title)
        self.title_label.setObjectName("pageTitleLabel")
        self.title_label.setProperty("role", "pageTitle")
        self.row.addWidget(self.title_label)

        self.subtitle_label = QLabel(subtitle)
        self.subtitle_label.setObjectName("pageSubtitleLabel")
        self.subtitle_label.setProperty("role", "pageSubtitle")
        self.subtitle_label.setVisible(bool(subtitle))
        self.row.addWidget(self.subtitle_label)
        self.row.addStretch(1)

    def add_action(self, widget: QWidget) -> None:
        """Place an action (refresh button, badge, ...) at the right edge."""
        self.row.addWidget(widget)


def make_page_header(title: str, subtitle: str = "") -> QWidget:
    """Return the unified page header widget used by every HUD screen."""
    return PageHeader(title, subtitle)


def _repolish(widget: QWidget) -> None:
    style = widget.style()
    if style is not None:
        style.unpolish(widget)
        style.polish(widget)
    widget.update()


def apply_unified_table_style(
    table: TableLike, *, with_thumbnails: bool = False
) -> None:
    """Apply consistent table chrome without touching data or selection logic."""
    table.setProperty("unifiedTable", True)
    table.setShowGrid(True)
    table.setAlternatingRowColors(True)
    table.setWordWrap(False)
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)

    vertical_header = table.verticalHeader()
    if vertical_header is not None:
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(
            TABLE_ROW_HEIGHT_WITH_THUMBNAILS
            if with_thumbnails
            else TABLE_ROW_HEIGHT
        )

    horizontal_header = table.horizontalHeader()
    if horizontal_header is not None:
        horizontal_header.setFixedHeight(TABLE_HEADER_HEIGHT)
        horizontal_header.setHighlightSections(False)
        horizontal_header.setDefaultAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )

    _repolish(table)


def set_button_variant(button: QPushButton, variant: str = "subtle") -> None:
    """Assign a semantic QSS variant (primary/subtle/danger/ai)."""
    button.setProperty("variant", variant)
    _repolish(button)


def style_surface_card(frame: QFrame, role: str = "surfaceCard") -> None:
    """Mark a frame as a semantic surface card (kpiCard/toolbarCard/...)."""
    frame.setProperty("role", role)
    _repolish(frame)


def set_badge_tint(label: QLabel, tint: str) -> None:
    """Tint a semantic badge while keeping the shared badge surface."""
    label.setProperty("role", "badge")
    label.setStyleSheet(f"color: {tint};")


def set_list_action(button: QPushButton) -> None:
    """Style a card list row button as a left-aligned list action."""
    button.setProperty("role", "listAction")
    button.setProperty("variant", "subtle")
    _repolish(button)


def style_caption(label: QLabel) -> QLabel:
    """Apply the muted caption role and return the label for chaining."""
    label.setProperty("role", "caption")
    return label


def style_section_title(label: QLabel) -> QLabel:
    """Apply the section-title role and return the label for chaining."""
    label.setProperty("role", "sectionTitle")
    return label


def style_metric_value(label: QLabel) -> QLabel:
    """Apply the large metric-value role and return the label for chaining."""
    label.setProperty("role", "metricValue")
    return label


def set_label_tone(label: QLabel, tone: str) -> None:
    """Apply a semantic positive/negative/warning text tone."""
    if tone not in {"positive", "negative", "warning"}:
        raise ValueError(f"Unsupported label tone: {tone}")
    label.setProperty("tone", tone)
    _repolish(label)


def format_progress_text(
    current: int,
    total: int,
    label: str = "",
    *,
    indeterminate: bool = False,
) -> str:
    """Format a clear progress string with percentage and current/total counts."""
    clean_label = str(label or "").strip()
    if total > 0 and not indeterminate:
        clamped = min(max(int(current), 0), int(total))
        pct = int(round((clamped / total) * 100))
        counter = f"{clamped:,}/{total:,} ({pct}%)"
        return f"{clean_label} · {counter}" if clean_label else counter
    if total > 0 and current > 0:
        counter = f"({int(current):,}/{int(total):,}) 진행 중…"
        return f"{clean_label} · {counter}" if clean_label else counter
    if current > 0:
        counter = f"{int(current):,}건 진행 중…"
        return f"{clean_label} · {counter}" if clean_label else counter
    return f"{clean_label} · 진행 중…" if clean_label else "진행 중…"


def style_progress_bar(
    bar: QProgressBar,
    *,
    height: int = PROGRESS_BAR_HEIGHT,
    min_width: int | None = None,
) -> QProgressBar:
    """Apply consistent high-visibility progress bar geometry and centered text."""
    bar.setFixedHeight(height)
    bar.setTextVisible(True)
    bar.setAlignment(Qt.AlignmentFlag.AlignCenter)
    if min_width is not None:
        bar.setMinimumWidth(min_width)
    return bar


def apply_progress_state(
    bar: QProgressBar,
    current: int,
    total: int,
    label: str = "",
    *,
    status_label: QLabel | None = None,
    indeterminate: bool = False,
) -> str:
    """Update a QProgressBar (and optional companion status label) uniformly."""
    is_indeterminate = indeterminate or total <= 0
    text = format_progress_text(
        current,
        total,
        label,
        indeterminate=is_indeterminate,
    )
    bar.setTextVisible(True)
    if is_indeterminate:
        bar.setRange(0, 0)
    else:
        safe_total = max(1, int(total))
        safe_current = min(max(int(current), 0), safe_total)
        bar.setRange(0, safe_total)
        bar.setValue(safe_current)
    if status_label is not None:
        status_label.setText(text)
        if is_indeterminate:
            bar.setFormat("진행 중...")
        else:
            pct = round((safe_current / safe_total) * 100)
            bar.setFormat(f"{safe_current}/{safe_total} ({pct}%)")
    else:
        bar.setFormat(text)
    return text


__all__ = [
    "PAGE_MARGINS",
    "PROGRESS_BAR_HEIGHT",
    "SECTION_SPACING",
    "TABLE_HEADER_HEIGHT",
    "TABLE_ROW_HEIGHT",
    "TABLE_ROW_HEIGHT_WITH_THUMBNAILS",
    "PageHeader",
    "apply_progress_state",
    "apply_unified_table_style",
    "format_progress_text",
    "make_page_header",
    "set_badge_tint",
    "set_button_variant",
    "set_label_tone",
    "set_list_action",
    "style_caption",
    "style_metric_value",
    "style_progress_bar",
    "style_section_title",
    "style_surface_card",
]

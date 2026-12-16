"""Horizontal photo filmstrip with clickable scissors cut/merge handles (PR-198).

Ported from ninety-nine-seller-mvp's ``TimelineCutView`` concept for Main PC
intake grouping review. Strictly UI-only (zero SQLite/raw SQL).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

_GROUP_COLORS = (
    "#38bdf8",
    "#34d399",
    "#fbbf24",
    "#f472b6",
    "#a78bfa",
    "#fb923c",
)


@dataclass(frozen=True)
class TimelineCutItem:
    photo_path: str
    captured_label: str = ""
    group_index: int = 0
    time_gap_sec: float = 0.0
    visual_similarity: float = 1.0


class TimelineCutView(QWidget):
    """Interactive horizontal timeline strip for one-click photo group split/merge."""

    boundary_toggled = pyqtSignal(int, bool, float, float)
    groups_changed = pyqtSignal(object)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._items: list[TimelineCutItem] = []
        self._cuts: list[bool] = []
        self._initial_cuts: list[bool] = []

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(8)

        header = QHBoxLayout()
        header.setSpacing(8)
        self.summary_label = QLabel(
            "타임라인 컷 뷰: 사진을 불러오면 그룹 경계를 1클릭으로 분할/병합할 수 있습니다."
        )
        self.summary_label.setStyleSheet("font-size: 12px; color: #94a3b8;")
        header.addWidget(self.summary_label, 1)

        self.reset_button = QPushButton("경계 초기화")
        self.reset_button.setFixedHeight(26)
        self.reset_button.clicked.connect(self.reset_boundaries)
        header.addWidget(self.reset_button)
        root.addLayout(header)

        self.scroll_area = QScrollArea()
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFixedHeight(168)
        self.scroll_area.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll_area.setFrameShape(QFrame.Shape.NoFrame)

        self._strip_host = QWidget()
        self._strip_layout = QHBoxLayout(self._strip_host)
        self._strip_layout.setContentsMargins(4, 4, 4, 4)
        self._strip_layout.setSpacing(6)
        self._strip_layout.addStretch(1)
        self.scroll_area.setWidget(self._strip_host)
        root.addWidget(self.scroll_area)

    def set_items(self, items: list[TimelineCutItem]) -> None:
        self._items = list(items)
        self._cuts = []
        for idx in range(max(0, len(self._items) - 1)):
            is_cut = self._items[idx].group_index != self._items[idx + 1].group_index
            self._cuts.append(is_cut)
        self._initial_cuts = list(self._cuts)
        self._rebuild_strip()

    def current_groups(self) -> list[list[str]]:
        if not self._items:
            return []
        groups: list[list[str]] = [[self._items[0].photo_path]]
        for idx, is_cut in enumerate(self._cuts):
            next_path = self._items[idx + 1].photo_path
            if is_cut:
                groups.append([next_path])
            else:
                groups[-1].append(next_path)
        return groups

    def toggle_boundary(self, boundary_index: int) -> None:
        if not (0 <= boundary_index < len(self._cuts)):
            return
        self._cuts[boundary_index] = not self._cuts[boundary_index]
        is_cut = self._cuts[boundary_index]
        nxt = self._items[boundary_index + 1]
        self._rebuild_strip()
        self.boundary_toggled.emit(
            boundary_index,
            is_cut,
            float(nxt.time_gap_sec),
            float(nxt.visual_similarity),
        )
        self.groups_changed.emit(self.current_groups())

    def reset_boundaries(self) -> None:
        if not self._items:
            return
        self._cuts = list(self._initial_cuts)
        self._rebuild_strip()
        self.groups_changed.emit(self.current_groups())

    def _rebuild_strip(self) -> None:
        while self._strip_layout.count():
            child = self._strip_layout.takeAt(0)
            w = child.widget()
            if w is not None:
                w.deleteLater()

        if not self._items:
            self.summary_label.setText(
                "타임라인 컷 뷰: 사진을 불러오면 그룹 경계를 1클릭으로 분할/병합할 수 있습니다."
            )
            self._strip_layout.addStretch(1)
            return

        group_idx = 0
        for idx, item in enumerate(self._items):
            if idx > 0 and self._cuts[idx - 1]:
                group_idx += 1
            color = _GROUP_COLORS[group_idx % len(_GROUP_COLORS)]

            card = QFrame()
            card.setFixedSize(112, 144)
            card.setStyleSheet(
                f"QFrame {{ border: 2px solid {color}; border-radius: 8px; "
                "background: #111827; }}"
            )
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(4, 4, 4, 4)
            card_layout.setSpacing(2)

            badge = QLabel(f"#{group_idx + 1} · {Path(item.photo_path).name[:10]}")
            badge.setStyleSheet(
                f"color: {color}; font-size: 10px; font-weight: 700; border: none;"
            )
            card_layout.addWidget(badge)

            thumb = QLabel()
            thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
            thumb.setFixedSize(100, 96)
            thumb.setStyleSheet("border: none; background: #1f2937; border-radius: 4px;")
            pix = QPixmap(item.photo_path)
            if not pix.isNull():
                thumb.setPixmap(
                    pix.scaled(
                        100,
                        96,
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
            else:
                thumb.setText(f"IMG {idx + 1}")
            card_layout.addWidget(thumb)

            cap = QLabel(item.captured_label or f"+{item.time_gap_sec:.0f}s")
            cap.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cap.setStyleSheet("color: #94a3b8; font-size: 10px; border: none;")
            card_layout.addWidget(cap)
            self._strip_layout.addWidget(card)

            if idx < len(self._cuts):
                is_cut = self._cuts[idx]
                btn = QPushButton("✂" if is_cut else "🔗")
                btn.setObjectName(f"timelineCutBtn_{idx}")
                btn.setFixedSize(30, 88)
                btn.setToolTip(
                    "현재 분할됨 (클릭하면 같은 상품으로 병합)"
                    if is_cut
                    else "현재 같은 상품 (클릭하면 여기서 새 상품으로 분할)"
                )
                btn.setStyleSheet(
                    "QPushButton { background: #ef4444; color: white; border-radius: 6px; "
                    "font-weight: 700; }"
                    if is_cut
                    else "QPushButton { background: #1e293b; color: #94a3b8; "
                    "border: 1px solid #334155; border-radius: 6px; }"
                )
                btn.clicked.connect(lambda _checked=False, b_idx=idx: self.toggle_boundary(b_idx))
                self._strip_layout.addWidget(btn)

        self._strip_layout.addStretch(1)
        group_count = len(self.current_groups())
        self.summary_label.setText(
            f"타임라인 컷 뷰: 총 {len(self._items)}장 · {group_count}벌 그룹 "
            "(✂ 분할 / 🔗 병합 버튼 클릭으로 즉시 조정)"
        )


__all__ = [
    "TimelineCutItem",
    "TimelineCutView",
]

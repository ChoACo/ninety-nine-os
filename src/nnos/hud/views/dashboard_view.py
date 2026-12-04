"""Inventory funnel and catch-up runbook dashboard."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import MUTED, StatusBadge
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    MissionControlSnapshot,
)

_STATE_LABELS = {
    "SOURCED": "사입",
    "PHOTOGRAPHED": "촬영",
    "ANALYZED": "분석",
    "LISTED": "등록",
    "ROTATING": "순환",
    "SOLD": "판매",
    "LIQUIDATED": "폐기",
}
_CHECKPOINT_LABELS = {
    "SYNC_SOLD_ALL": "전 채널 판매 동기화",
    "LIQUIDATE_14D": "14일 경과 재고 폐기",
    "PRICE_MARKDOWN": "가격 인하",
    "BAND_NEXT_DAY_10AM_RESERVE": "익일 10:00 밴드 예약",
    "IDLE_MAINTENANCE": "유휴 정비",
}


class DashboardView(QWidget):
    """Snapshot-bound inventory and scheduled-catchup dashboard."""

    catchup_requested = pyqtSignal(arguments=())
    bunjang_sync_sold_requested = pyqtSignal(arguments=())
    bunjang_markdowns_requested = pyqtSignal(arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QVBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 22)
        root.setSpacing(16)
        self.funnel_cards: dict[str, QLabel] = {}

        funnel = QGridLayout()
        funnel.setSpacing(10)
        for index, state in enumerate(_STATE_LABELS):
            card = QFrame()
            card.setObjectName("card")
            card_layout = QVBoxLayout(card)
            card_layout.setContentsMargins(14, 12, 14, 12)
            label = QLabel(_STATE_LABELS[state])
            label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
            count = QLabel("0")
            count.setStyleSheet("font-size: 24px; font-weight: 600;")
            card_layout.addWidget(label)
            card_layout.addWidget(count)
            self.funnel_cards[state] = count
            funnel.addWidget(card, index // 4, index % 4)
        root.addLayout(funnel)

        margin_card = QFrame()
        margin_card.setObjectName("card")
        margin_layout = QHBoxLayout(margin_card)
        margin_layout.setContentsMargins(18, 14, 18, 14)
        margin_layout.addWidget(QLabel("누적 매출"))
        self.revenue_label = QLabel("₩0")
        margin_layout.addWidget(self.revenue_label)
        margin_layout.addSpacing(18)
        margin_layout.addWidget(QLabel("판매 원가"))
        self.cost_label = QLabel("₩0")
        margin_layout.addWidget(self.cost_label)
        margin_layout.addStretch(1)
        self.margin_label = QLabel("순마진  ₩0")
        self.margin_label.setStyleSheet("font-size: 18px; font-weight: 600;")
        margin_layout.addWidget(self.margin_label)
        root.addWidget(margin_card)

        runbook = QFrame()
        runbook.setObjectName("card")
        runbook_layout = QVBoxLayout(runbook)
        runbook_layout.setContentsMargins(18, 16, 18, 16)
        header = QHBoxLayout()
        title = QLabel("오늘의 저녁 캐치업")
        title.setStyleSheet("font-size: 16px; font-weight: 600;")
        header.addWidget(title)
        header.addStretch(1)
        self.catchup_button = QPushButton("지금 캐치업 실행")
        self.catchup_button.clicked.connect(self.catchup_requested.emit)
        header.addWidget(self.catchup_button)
        runbook_layout.addLayout(header)
        self.checkpoint_rows: dict[str, tuple[QLabel, StatusBadge]] = {}
        for key in CHECKPOINT_KEYS:
            row = QHBoxLayout()
            label = QLabel(_CHECKPOINT_LABELS[key])
            badge = StatusBadge("IDLE")
            row.addWidget(label)
            row.addStretch(1)
            row.addWidget(badge)
            runbook_layout.addLayout(row)
            self.checkpoint_rows[key] = (label, badge)
        root.addWidget(runbook)

        bunjang_ops = QFrame()
        bunjang_ops.setObjectName("card")
        ops_layout = QVBoxLayout(bunjang_ops)
        ops_layout.setContentsMargins(18, 14, 18, 14)
        ops_title = QLabel("번개장터 운영")
        ops_title.setStyleSheet("font-size: 16px; font-weight: 600;")
        ops_layout.addWidget(ops_title)
        actions = QHBoxLayout()
        self.bunjang_sync_sold_button = QPushButton("🔄 번개 판매 동기화 (전 페이지)")
        self.bunjang_sync_sold_button.clicked.connect(
            self.bunjang_sync_sold_requested.emit
        )
        actions.addWidget(self.bunjang_sync_sold_button)
        self.bunjang_markdowns_button = QPushButton("📉 번개 D+3/D+6 가격인하")
        self.bunjang_markdowns_button.clicked.connect(
            self.bunjang_markdowns_requested.emit
        )
        actions.addWidget(self.bunjang_markdowns_button)
        actions.addStretch(1)
        ops_layout.addLayout(actions)
        root.addWidget(bunjang_ops)
        root.addStretch(1)

    def bind(self, snapshot: MissionControlSnapshot) -> None:
        """Render all KPI and catch-up values from a single immutable snapshot."""
        for state, value in self.funnel_cards.items():
            value.setText(f"{snapshot.inventory.count(state):,}")
        self.revenue_label.setText(f"₩{snapshot.inventory.revenue_krw:,}")
        self.cost_label.setText(f"₩{snapshot.inventory.cost_krw:,}")
        self.margin_label.setText(f"순마진  ₩{snapshot.inventory.net_margin_krw:,}")
        checkpoints = {item.task_key: item for item in snapshot.checkpoints}
        for key, (label, badge) in self.checkpoint_rows.items():
            checkpoint = checkpoints[key]
            status = checkpoint.status
            detail = checkpoint.detail.strip() if status == "FAILED" else ""
            if key == "BAND_NEXT_DAY_10AM_RESERVE" and checkpoint.succeeded:
                date_suffix = (
                    f" · {checkpoint.last_planned_for_date}"
                    if checkpoint.last_planned_for_date
                    else ""
                )
                label_text = f"{_CHECKPOINT_LABELS[key]}{date_suffix}"
            else:
                label_text = _CHECKPOINT_LABELS[key]
            if detail:
                short_detail = detail if len(detail) <= 90 else f"{detail[:87]}…"
                label_text = f"{label_text} · {short_detail}"
            label.setText(label_text)
            label.setToolTip(detail)
            badge.setToolTip(detail)
            badge.set_status(status)
        self.catchup_button.setEnabled(True)

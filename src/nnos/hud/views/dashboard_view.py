"""Executive operating dashboard and one-click Bunjang command center."""

from __future__ import annotations

from datetime import datetime

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QMouseEvent
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import MUTED, StatusBadge
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    ActionSkuSnapshot,
    MissionControlSnapshot,
)


class _ClickableLabel(QLabel):
    clicked = pyqtSignal(arguments=())

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


_CHECKPOINT_LABELS = {
    "SYNC_SOLD_ALL": "전 채널 판매 동기화",
    "LIQUIDATE_14D": "14일 경과 재고 정리",
    "PRICE_MARKDOWN": "가격 인하",
    "BAND_NEXT_DAY_10AM_RESERVE": "밴드 10:00 예약",
    "IDLE_MAINTENANCE": "유휴 정비",
}
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}


class DashboardView(QWidget):
    """KPI-first dashboard with direct navigation and asynchronous commands."""

    catchup_requested = pyqtSignal(arguments=())
    bunjang_sync_list_requested = pyqtSignal(arguments=())
    bunjang_sync_sold_requested = pyqtSignal(arguments=())
    bunjang_diagnose_requested = pyqtSignal(arguments=())
    bunjang_apply_dirty_requested = pyqtSignal(arguments=())
    optimization_requested = pyqtSignal(arguments=())
    sku_open_requested = pyqtSignal(str, arguments=())
    auto_sync_changed = pyqtSignal(bool, int, arguments=())
    market_harvest_requested = pyqtSignal(arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QVBoxLayout(self)
        root.setContentsMargins(20, 16, 20, 16)
        root.setSpacing(10)
        heading = QLabel("관제 대시보드 v2 · 운영 현황")
        heading.setStyleSheet("font-size: 20px; font-weight: 700;")
        root.addWidget(heading)

        cards = QGridLayout()
        cards.setSpacing(8)
        self.kpi_values: dict[str, QLabel] = {}
        kpi_names = (
            ("inventory", "활성 재고 · 평가액"),
            ("sales", "최근 30일 실매출"),
            ("learning", "누적 판매 학습"),
            ("sync", "번개 동기화"),
            ("optimization", "가격·노출 대기"),
            ("season", "제철 · 역시즌"),
        )
        for index, (key, title) in enumerate(kpi_names):
            card = QFrame()
            card.setObjectName("card")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(12, 9, 12, 9)
            label = QLabel(title)
            label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
            value: QLabel = _ClickableLabel("—") if key == "optimization" else QLabel("—")
            value.setStyleSheet("font-size: 16px; font-weight: 650;")
            value.setWordWrap(True)
            layout.addWidget(label)
            layout.addWidget(value)
            self.kpi_values[key] = value
            cards.addWidget(card, index // 3, index % 3)
        root.addLayout(cards)
        self.kpi_values["optimization"].setToolTip("클릭하면 가격·노출 관리 화면으로 이동")
        optimization_label = self.kpi_values["optimization"]
        if isinstance(optimization_label, _ClickableLabel):
            optimization_label.clicked.connect(self.optimization_requested.emit)
            optimization_label.setCursor(Qt.CursorShape.PointingHandCursor)

        warehouse_card = QFrame()
        warehouse_card.setObjectName("card")
        warehouse_layout = QHBoxLayout(warehouse_card)
        warehouse_layout.setContentsMargins(12, 8, 12, 8)
        self.market_warehouse_summary = QLabel("🌐 시세 DB: 누적 0건 (판매완료 0건)")
        self.market_warehouse_summary.setStyleSheet("font-size: 13px; font-weight: 600;")
        warehouse_layout.addWidget(self.market_warehouse_summary, 1)
        self.market_harvest_button = QPushButton("📥 우리 상점 브랜드 시세 DB 보강")
        self.market_harvest_button.clicked.connect(self.market_harvest_requested.emit)
        warehouse_layout.addWidget(self.market_harvest_button)
        root.addWidget(warehouse_card)
        self.market_harvest_progress = QProgressBar()
        self.market_harvest_progress.setTextVisible(True)
        self.market_harvest_progress.setVisible(False)
        root.addWidget(self.market_harvest_progress)

        self.portfolio_frame = QFrame()
        self.portfolio_frame.setObjectName("card")
        portfolio_layout = QVBoxLayout(self.portfolio_frame)
        portfolio_layout.setContentsMargins(12, 8, 12, 8)
        portfolio_layout.addWidget(QLabel("3-Tier 재고 포트폴리오 · 건수 / 평가액 비율"))
        self.portfolio_label = QLabel("비주류 0건 · 주류 0건 · 고가 0건")
        self.portfolio_label.setStyleSheet("font-size: 13px; font-weight: 600;")
        portfolio_layout.addWidget(self.portfolio_label)
        root.addWidget(self.portfolio_frame)

        action_lists = QHBoxLayout()
        self.stale_frame, self.stale_layout, self.stale_buttons = self._action_list(
            "장기 정체 재고 TOP 5"
        )
        self.views_frame, self.views_layout, self.views_buttons = self._action_list(
            "고조회수 미판매 TOP 5"
        )
        action_lists.addWidget(self.stale_frame, 1)
        action_lists.addWidget(self.views_frame, 1)
        root.addLayout(action_lists)

        self.checkpoint_frame = QFrame()
        self.checkpoint_frame.setObjectName("card")
        runbook_layout = QVBoxLayout(self.checkpoint_frame)
        runbook_layout.setContentsMargins(12, 8, 12, 8)
        runbook_header = QHBoxLayout()
        runbook_header.addWidget(QLabel("Catch-up · 운영 체크포인트"))
        runbook_header.addStretch(1)
        self.catchup_button = QPushButton("지금 캐치업 실행")
        self.catchup_button.clicked.connect(self.catchup_requested.emit)
        runbook_header.addWidget(self.catchup_button)
        runbook_layout.addLayout(runbook_header)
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
        root.addWidget(self.checkpoint_frame)

        operations = QFrame()
        operations.setObjectName("card")
        operations_layout = QVBoxLayout(operations)
        operations_layout.setContentsMargins(12, 8, 12, 8)
        operations_layout.addWidget(QLabel("번개 원클릭 운영 커맨드"))
        buttons = QHBoxLayout()
        self.bunjang_sync_list_button = QPushButton("🔄 번개 리스트 동기화")
        self.bunjang_sync_sold_button = QPushButton("🔄 번개 판매 동기화")
        self.bunjang_diagnose_button = QPushButton("🔍 전체 가격·노출 진단")
        self.bunjang_apply_dirty_button = QPushButton("🚀 미반영 전체 반영")
        self.bunjang_sync_list_button.clicked.connect(self.bunjang_sync_list_requested.emit)
        self.bunjang_sync_sold_button.clicked.connect(self.bunjang_sync_sold_requested.emit)
        self.bunjang_diagnose_button.clicked.connect(self.bunjang_diagnose_requested.emit)
        self.bunjang_apply_dirty_button.clicked.connect(self.bunjang_apply_dirty_requested.emit)
        for button in (
            self.bunjang_sync_list_button,
            self.bunjang_sync_sold_button,
            self.bunjang_diagnose_button,
            self.bunjang_apply_dirty_button,
        ):
            buttons.addWidget(button)
        self.operation_buttons = (
            self.bunjang_sync_list_button,
            self.bunjang_sync_sold_button,
            self.bunjang_diagnose_button,
            self.bunjang_apply_dirty_button,
        )
        operations_layout.addLayout(buttons)
        auto_sync_row = QHBoxLayout()
        self.auto_sync_toggle = QCheckBox("⏱ 자동 동기화 (30분)")
        self.auto_sync_toggle.setChecked(True)
        self.auto_sync_toggle.setToolTip(
            "30분마다 번개 판매·리스트를 백그라운드에서 자동 동기화합니다."
        )
        auto_sync_row.addWidget(self.auto_sync_toggle)
        self.auto_sync_interval = QComboBox()
        for interval_label, interval_minutes in (
            ("15분", 15),
            ("30분", 30),
            ("60분", 60),
            ("사용 안 함", 0),
        ):
            self.auto_sync_interval.addItem(interval_label, interval_minutes)
        self.auto_sync_interval.setCurrentIndex(1)
        auto_sync_row.addWidget(self.auto_sync_interval)
        self.auto_sync_status = QLabel("마지막 자동 동기화 — · 다음 예정 —")
        self.auto_sync_status.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        auto_sync_row.addWidget(self.auto_sync_status, 1)
        operations_layout.addLayout(auto_sync_row)
        self.auto_sync_toggle.toggled.connect(self._emit_auto_sync_changed)
        self.auto_sync_interval.currentIndexChanged.connect(self._emit_auto_sync_changed)
        self.command_progress = QProgressBar()
        self.command_progress.setTextVisible(True)
        self.command_progress.setVisible(False)
        operations_layout.addWidget(self.command_progress)
        root.addWidget(operations)

    @property
    def auto_sync_settings(self) -> tuple[bool, int]:
        minutes = int(self.auto_sync_interval.currentData() or 0)
        return self.auto_sync_toggle.isChecked(), minutes

    def _emit_auto_sync_changed(self, *_args: object) -> None:
        enabled, minutes = self.auto_sync_settings
        self.auto_sync_toggle.setText(
            f"⏱ 자동 동기화 ({minutes}분)" if enabled and minutes > 0 else "⏱ 자동 동기화 (꺼짐)"
        )
        self.auto_sync_interval.setEnabled(enabled)
        self.auto_sync_changed.emit(enabled, minutes)

    def set_auto_sync_status(
        self,
        last_run: datetime | None,
        next_run: datetime | None,
        *,
        skipped: bool = False,
    ) -> None:
        last_text = last_run.strftime("%H:%M") if last_run is not None else "—"
        next_text = next_run.strftime("%H:%M") if next_run is not None else "—"
        suffix = " · 이번 회차 건너뜀" if skipped else ""
        self.auto_sync_status.setText(
            f"마지막 자동 동기화 {last_text} · 다음 예정 {next_text}{suffix}"
        )

    def _action_list(self, title: str) -> tuple[QFrame, QVBoxLayout, list[QPushButton]]:
        frame = QFrame()
        frame.setObjectName("card")
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.addWidget(QLabel(title))
        buttons: list[QPushButton] = []
        for _ in range(5):
            button = QPushButton("데이터 없음")
            button.setEnabled(False)
            button.clicked.connect(
                lambda _checked=False, target=button: self.sku_open_requested.emit(
                    str(target.property("sku_id") or "")
                )
            )
            layout.addWidget(button)
            buttons.append(button)
        return frame, layout, buttons

    def bind(self, snapshot: MissionControlSnapshot) -> None:
        """Render all executive KPIs and actionable inventory links."""
        business = snapshot.business
        self.kpi_values["inventory"].setText(
            f"{business.inventory_count:,}벌 · ₩{business.inventory_value_krw:,}\n"
            f"노출 {business.visible_count:,} / 숨김 {business.hidden_count:,}"
        )
        self.kpi_values["sales"].setText(
            f"₩{business.recent_revenue_krw:,} · {business.recent_sale_count:,}건\n"
            f"평균 객단가 ₩{business.average_ticket_krw:,}"
        )
        average_days = (
            f"평균 {business.average_days_to_sell:.1f}일"
            if business.average_days_to_sell is not None
            else "판매일 정보 없음"
        )
        self.kpi_values["learning"].setText(f"{business.learned_sale_count:,}건 · {average_days}")
        self.kpi_values["sync"].setText(
            f"완료 {business.synced_count:,} · 미반영 {business.dirty_count:,}\n"
            f"오류 {business.sync_error_count:,}"
        )
        self.kpi_values["optimization"].setText(
            f"{business.optimization_pending_count:,}건 · 클릭하여 관리"
        )
        seasonal_total = business.peak_count + business.shoulder_count + business.off_season_count
        seasonal_percent = (
            100 * (business.peak_count + business.shoulder_count) / seasonal_total
            if seasonal_total
            else 0.0
        )
        self.kpi_values["season"].setText(
            f"제철 {business.peak_count + business.shoulder_count:,}벌 ({seasonal_percent:.0f}%) · "
            f"역시즌 {business.off_season_count:,}벌"
        )
        portfolio = {item.market_tier: item for item in snapshot.portfolio}
        portfolio_text = []
        for tier in ("NON_MAINSTREAM", "MAINSTREAM", "HIGH_END"):
            item = portfolio.get(tier)
            if item is None:
                portfolio_text.append(f"{_TIER_LABELS[tier]} 0건 · 0%")
            else:
                portfolio_text.append(
                    f"{_TIER_LABELS[tier]} {item.inventory_count:,}건 · "
                    f"₩{item.inventory_value_krw:,} ({item.value_share_percent:.1f}%)"
                )
        self.portfolio_label.setText("     |     ".join(portfolio_text))
        self._bind_action_list(self.stale_buttons, snapshot.stale_inventory, "age")
        self._bind_action_list(self.views_buttons, snapshot.high_view_inventory, "views")

        checkpoints = {item.task_key: item for item in snapshot.checkpoints}
        for key, (label, badge) in self.checkpoint_rows.items():
            checkpoint = checkpoints[key]
            status = checkpoint.status
            detail = checkpoint.detail.strip() if status == "FAILED" else ""
            if key == "BAND_NEXT_DAY_10AM_RESERVE" and checkpoint.succeeded:
                planned_date = checkpoint.last_planned_for_date
                if planned_date:
                    day_label = (
                        "오늘"
                        if planned_date == snapshot.captured_at.date().isoformat()
                        else "익일"
                    )
                    label_text = f"{day_label} 10:00 밴드 예약 · {planned_date}"
                else:
                    label_text = _CHECKPOINT_LABELS[key]
            else:
                label_text = _CHECKPOINT_LABELS[key]
            if detail:
                label_text = f"{label_text} · {detail[:90]}"
            label.setText(label_text)
            label.setToolTip(detail)
            badge.setToolTip(detail)
            badge.set_status(status)

    def _bind_action_list(
        self,
        buttons: list[QPushButton],
        items: tuple[ActionSkuSnapshot, ...],
        metric: str,
    ) -> None:
        for index, button in enumerate(buttons):
            if index >= len(items):
                button.setText("데이터 없음")
                button.setEnabled(False)
                button.setProperty("sku_id", "")
                continue
            item = items[index]
            code = f"PID {item.pid} · " if item.pid else ""
            suffix = f"등록 {item.age_days}일" if metric == "age" else f"조회 {item.views:,}회"
            button.setText(f"{code}{item.title} · {suffix} · ₩{item.price_krw:,}")
            button.setToolTip(f"{item.title} · {suffix}")
            button.setProperty("sku_id", item.sku_id)
            button.setEnabled(True)

    def show_command_progress(self, completed: int, total: int, label: str) -> None:
        """Render worker progress without moving work onto the GUI thread."""
        self.command_progress.setVisible(True)
        if total <= 0:
            self.command_progress.setRange(0, 0)
            self.command_progress.setFormat(f"{label} · {completed:,}")
            return
        self.command_progress.setRange(0, total)
        self.command_progress.setValue(min(completed, total))
        self.command_progress.setFormat(f"{label} · {completed:,}/{total:,}")

    def clear_command_progress(self) -> None:
        self.command_progress.setVisible(False)
        self.command_progress.setRange(0, 100)
        self.command_progress.setValue(0)

    def set_market_warehouse_summary(self, total: int, sold: int) -> None:
        """Render accumulated market listing and sold-observation totals."""
        self.market_warehouse_summary.setText(
            f"🌐 시세 DB: 누적 {max(0, total):,}건 (판매완료 {max(0, sold):,}건)"
        )

    def show_market_harvest_progress(self, completed: int, total: int, label: str) -> None:
        """Render background target-harvest progress."""
        self.market_harvest_progress.setVisible(True)
        if total <= 0:
            self.market_harvest_progress.setRange(0, 0)
            self.market_harvest_progress.setFormat(label)
            return
        self.market_harvest_progress.setRange(0, total)
        self.market_harvest_progress.setValue(min(completed, total))
        self.market_harvest_progress.setFormat(f"{label} · {completed:,}/{total:,}")

    def clear_market_harvest_progress(self) -> None:
        """Hide target-harvest progress after completion."""
        self.market_harvest_progress.setVisible(False)
        self.market_harvest_progress.setRange(0, 100)
        self.market_harvest_progress.setValue(0)


__all__ = ["DashboardView"]

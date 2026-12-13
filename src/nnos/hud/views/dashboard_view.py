"""Executive operating dashboard and one-click Bunjang command center."""

from __future__ import annotations

from datetime import datetime

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter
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

from nnos.hud.theme import BLUE, GOLD, MUTED, StatusBadge
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    ActionSkuSnapshot,
    MissionControlSnapshot,
)
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    make_page_header,
    set_list_action,
    style_caption,
    style_metric_value,
    style_progress_bar,
    style_section_title,
    style_surface_card,
)


class _ClickableLabel(QLabel):
    clicked = pyqtSignal(arguments=())

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        if event is not None and event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)


class _PortfolioStackBar(QWidget):
    """Paint a compact proportional three-tier inventory value bar."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._shares: tuple[float, float, float] = (0.0, 0.0, 0.0)
        self.setFixedHeight(12)

    def set_shares(self, non_mainstream: float, mainstream: float, high_end: float) -> None:
        self._shares = (
            max(0.0, non_mainstream),
            max(0.0, mainstream),
            max(0.0, high_end),
        )
        self.update()

    def paintEvent(self, event: object) -> None:
        del event
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        x = 0
        total = sum(self._shares)
        colors = (MUTED, BLUE, GOLD)
        if total <= 0:
            painter.setBrush(Qt.GlobalColor.darkGray)
            painter.drawRoundedRect(self.rect(), 5, 5)
        else:
            for share, color in zip(self._shares, colors, strict=True):
                width = round(self.width() * share / total)
                if width > 0:
                    painter.setBrush(QColor(color))
                    painter.drawRect(x, 1, width, max(1, self.height() - 2))
                    x += width
        painter.end()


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
    band_sync_ledger_requested = pyqtSignal(arguments=())
    band_cleanup_3d_requested = pyqtSignal(arguments=())
    bunjang_queue_sync_requested = pyqtSignal(arguments=())
    dashboard_refresh_requested = pyqtSignal(arguments=())
    optimization_requested = pyqtSignal(arguments=())
    sku_open_requested = pyqtSignal(str, arguments=())
    studio_requested = pyqtSignal(arguments=())
    auto_sync_changed = pyqtSignal(bool, int, arguments=())
    market_harvest_requested = pyqtSignal(arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("관제 대시보드 v2 · 운영 현황"))

        cards = QGridLayout()
        cards.setSpacing(8)
        self.kpi_values: dict[str, QLabel] = {}
        self.kpi_supporting_values: dict[str, QLabel] = {}
        kpi_names = (
            ("inventory", "플랫폼 통합 운영 중"),
            ("workshop", "신규 작업실 대기"),
            ("sales", "최근 30일 실매출"),
            ("learning", "누적 판매 학습"),
            ("sync", "번개 동기화"),
            ("optimization", "가격·노출 대기"),
            ("season", "제철 · 역시즌"),
        )
        for index, (key, title) in enumerate(kpi_names):
            card = QFrame()
            card.setObjectName("card")
            style_surface_card(card, "kpiCard")
            layout = QVBoxLayout(card)
            layout.setContentsMargins(12, 9, 12, 9)
            label = style_caption(QLabel(title))
            value: QLabel = (
                _ClickableLabel("—")
                if key in {"optimization", "workshop"}
                else QLabel("—")
            )
            style_metric_value(value)
            value.setWordWrap(True)
            supporting = style_caption(QLabel("—"))
            supporting.setWordWrap(True)
            layout.addWidget(label)
            layout.addWidget(value)
            layout.addWidget(supporting)
            self.kpi_values[key] = value
            self.kpi_supporting_values[key] = supporting
            cards.addWidget(card, index // 4, index % 4)
        root.addLayout(cards)
        self.kpi_values["optimization"].setToolTip("클릭하면 가격·노출 관리 화면으로 이동")
        optimization_label = self.kpi_values["optimization"]
        if isinstance(optimization_label, _ClickableLabel):
            optimization_label.clicked.connect(self.optimization_requested.emit)
            optimization_label.setCursor(Qt.CursorShape.PointingHandCursor)
        workshop_label = self.kpi_values["workshop"]
        if isinstance(workshop_label, _ClickableLabel):
            workshop_label.clicked.connect(self.studio_requested.emit)
            workshop_label.setCursor(Qt.CursorShape.PointingHandCursor)

        warehouse_card = QFrame()
        warehouse_card.setObjectName("card")
        style_surface_card(warehouse_card, "toolbarCard")
        warehouse_layout = QHBoxLayout(warehouse_card)
        warehouse_layout.setContentsMargins(12, 8, 12, 8)
        self.market_warehouse_summary = style_section_title(
            QLabel("🌐 시세 DB: 누적 0건 (판매완료 0건)")
        )
        warehouse_layout.addWidget(self.market_warehouse_summary, 1)
        self.market_harvest_button = QPushButton("📥 우리 상점 브랜드 시세 DB 보강")
        self.market_harvest_button.clicked.connect(self.market_harvest_requested.emit)
        warehouse_layout.addWidget(self.market_harvest_button)
        root.addWidget(warehouse_card)
        self.market_harvest_progress = style_progress_bar(QProgressBar())
        self.market_harvest_progress.setVisible(False)
        root.addWidget(self.market_harvest_progress)

        self.portfolio_frame = QFrame()
        self.portfolio_frame.setObjectName("card")
        style_surface_card(self.portfolio_frame)
        portfolio_layout = QVBoxLayout(self.portfolio_frame)
        portfolio_layout.setContentsMargins(12, 8, 12, 8)
        portfolio_layout.addWidget(
            style_section_title(
                QLabel("3-Tier 재고 포트폴리오 · 건수 / 평가액 비율")
            )
        )
        self.portfolio_bar = _PortfolioStackBar()
        portfolio_layout.addWidget(self.portfolio_bar)
        self.portfolio_label = style_caption(
            QLabel("비주류 0건 · 주류 0건 · 고가 0건")
        )
        portfolio_layout.addWidget(self.portfolio_label)
        root.addWidget(self.portfolio_frame)

        action_lists = QHBoxLayout()
        self.stale_frame, self.stale_layout, self.stale_buttons = self._action_list(
            "장기 정체 재고 TOP 5"
        )
        self.views_frame, self.views_layout, self.views_buttons = self._action_list(
            "고조회수 미판매 TOP 5"
        )
        self.dirty_frame, self.dirty_layout, self.dirty_buttons = self._action_list(
            "수정 미반영 TOP 5"
        )
        action_lists.addWidget(self.stale_frame, 1)
        action_lists.addWidget(self.views_frame, 1)
        action_lists.addWidget(self.dirty_frame, 1)
        root.addLayout(action_lists)

        self.checkpoint_frame = QFrame()
        self.checkpoint_frame.setObjectName("card")
        style_surface_card(self.checkpoint_frame)
        runbook_layout = QVBoxLayout(self.checkpoint_frame)
        runbook_layout.setContentsMargins(12, 8, 12, 8)
        runbook_header = QHBoxLayout()
        runbook_header.addWidget(
            style_section_title(QLabel("일일 자동 운영 체크포인트"))
        )
        runbook_header.addStretch(1)
        self.catchup_button = QPushButton("지금 캐치업 실행")
        self.catchup_button.setProperty("variant", "primary")
        self.catchup_button.clicked.connect(self.catchup_requested.emit)
        runbook_header.addWidget(self.catchup_button)
        self.catchup_button.setVisible(False)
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
        self.checkpoint_frame.setVisible(False)
        root.addWidget(self.checkpoint_frame)

        operations = QFrame()
        self.bunjang_operations_panel = operations
        operations.setObjectName("card")
        style_surface_card(operations)
        operations_layout = QVBoxLayout(operations)
        operations_layout.setContentsMargins(12, 8, 12, 8)
        ops_header = QHBoxLayout()
        ops_header.addWidget(
            style_section_title(QLabel("플랫폼 통합 원클릭 운영 커맨드 (번개장터 · 네이버밴드)"))
        )
        ops_header.addStretch(1)
        self.command_status_label = style_caption(QLabel("대기 중"))
        ops_header.addWidget(self.command_status_label)
        operations_layout.addLayout(ops_header)

        buttons = QHBoxLayout()
        self.bunjang_sync_list_button = QPushButton("🔄 번장 재고 동기화")
        self.bunjang_sync_sold_button = QPushButton("🧾 번장 판매완료 동기화")
        self.bunjang_apply_dirty_button = QPushButton("🚀 번장 미반영 전체 반영")
        self.bunjang_apply_dirty_button.setProperty("variant", "primary")
        self.bunjang_diagnose_button = QPushButton("🔍 번장 가격·노출 진단")
        self.bunjang_sync_list_button.clicked.connect(self.bunjang_sync_list_requested.emit)
        self.bunjang_sync_sold_button.clicked.connect(self.bunjang_sync_sold_requested.emit)
        self.bunjang_apply_dirty_button.clicked.connect(self.bunjang_apply_dirty_requested.emit)
        self.bunjang_diagnose_button.clicked.connect(self.bunjang_diagnose_requested.emit)
        for button in (
            self.bunjang_sync_list_button,
            self.bunjang_sync_sold_button,
            self.bunjang_apply_dirty_button,
            self.bunjang_diagnose_button,
        ):
            buttons.addWidget(button)
        operations_layout.addLayout(buttons)

        band_buttons = QHBoxLayout()
        self.band_sync_ledger_button = QPushButton("🟢 밴드 원장 최신화 (계정1+2)")
        self.band_cleanup_3d_button = QPushButton("🧹 밴드 판매 3일 경과 번장 정리")
        self.bunjang_queue_sync_button = QPushButton("⏳ 번장 등록 대기열 대조")
        self.dashboard_refresh_button = QPushButton("🔄 전체 새로고침")
        self.dashboard_refresh_button.setProperty("variant", "subtle")
        self.band_sync_ledger_button.clicked.connect(self.band_sync_ledger_requested.emit)
        self.band_cleanup_3d_button.clicked.connect(self.band_cleanup_3d_requested.emit)
        self.bunjang_queue_sync_button.clicked.connect(self.bunjang_queue_sync_requested.emit)
        self.dashboard_refresh_button.clicked.connect(self.dashboard_refresh_requested.emit)
        for button in (
            self.band_sync_ledger_button,
            self.band_cleanup_3d_button,
            self.bunjang_queue_sync_button,
            self.dashboard_refresh_button,
        ):
            band_buttons.addWidget(button)
        operations_layout.addLayout(band_buttons)

        self.operation_buttons = (
            self.bunjang_sync_list_button,
            self.bunjang_sync_sold_button,
            self.bunjang_apply_dirty_button,
            self.bunjang_diagnose_button,
            self.band_sync_ledger_button,
            self.band_cleanup_3d_button,
            self.bunjang_queue_sync_button,
        )
        auto_sync_row = QHBoxLayout()
        self.auto_sync_toggle = QCheckBox("⏱ 자동 동기화 (꺼짐)")
        self.auto_sync_toggle.setChecked(False)
        self.auto_sync_toggle.setToolTip(
            "기본은 수동 전용입니다. 체크하면 선택한 주기마다 번개 판매·리스트를 "
            "백그라운드에서 자동 동기화합니다."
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
        self.auto_sync_interval.setEnabled(False)
        auto_sync_row.addWidget(self.auto_sync_interval)
        self.auto_sync_status = style_caption(
            QLabel("마지막 자동 동기화 — · 다음 예정 —")
        )
        auto_sync_row.addWidget(self.auto_sync_status, 1)
        operations_layout.addLayout(auto_sync_row)
        # Compatibility-only controls: synchronization is manual-only.
        self.auto_sync_toggle.setVisible(False)
        self.auto_sync_interval.setVisible(False)
        self.auto_sync_status.setVisible(False)
        self.command_progress = style_progress_bar(QProgressBar())
        self.command_progress.setVisible(False)
        operations_layout.addWidget(self.command_progress)
        root.addWidget(operations)

    def take_bunjang_operations_panel(self) -> QWidget:
        """Move Bunjang-only controls into the Bunjang channel workspace."""
        layout = self.layout()
        if layout is not None:
            layout.removeWidget(self.bunjang_operations_panel)
        self.bunjang_operations_panel.setParent(None)
        return self.bunjang_operations_panel

    @property
    def auto_sync_settings(self) -> tuple[bool, int]:
        return False, 0

    def _emit_auto_sync_changed(self, *_args: object) -> None:
        """Retained as a no-op for callers from older dashboard integrations."""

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
        style_surface_card(frame)
        frame.setMinimumHeight(230)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        layout.addWidget(style_section_title(QLabel(title)))
        buttons: list[QPushButton] = []
        for _ in range(5):
            button = QPushButton("데이터 없음")
            button.setEnabled(False)
            button.clicked.connect(
                lambda _checked=False, target=button: self.sku_open_requested.emit(
                    str(target.property("sku_id") or "")
                )
            )
            button.setMinimumHeight(44)
            set_list_action(button)
            layout.addWidget(button)
            buttons.append(button)
        return frame, layout, buttons

    def bind(self, snapshot: MissionControlSnapshot) -> None:
        """Render all executive KPIs and actionable inventory links."""
        business = snapshot.business
        self.kpi_values["inventory"].setText(f"₩{business.inventory_value_krw:,}")
        self.kpi_supporting_values["inventory"].setText(
            f"운영 {business.platform_count:,}벌 · 판매중 {business.platform_selling_count:,} · "
            f"숨김 {business.platform_hidden_count:,} · 미반영 {business.platform_dirty_count:,}"
        )
        self.kpi_values["workshop"].setText(f"{business.unlisted_count:,}벌")
        self.kpi_supporting_values["workshop"].setText("상품화 대기 · 클릭하여 작업실 열기")
        self.kpi_values["sales"].setText(f"₩{business.recent_revenue_krw:,}")
        self.kpi_supporting_values["sales"].setText(
            f"최근 30일 {business.recent_sale_count:,}건 · "
            f"평균 객단가 ₩{business.average_ticket_krw:,}"
        )
        average_days = (
            f"평균 {business.average_days_to_sell:.1f}일"
            if business.average_days_to_sell is not None
            else "판매일 정보 없음"
        )
        self.kpi_values["learning"].setText(f"{business.learned_sale_count:,}건")
        self.kpi_supporting_values["learning"].setText(average_days)
        self.kpi_values["sync"].setText(f"{business.synced_count:,}건")
        self.kpi_supporting_values["sync"].setText(
            f"미반영 {business.platform_dirty_count:,}건 · 오류 {business.sync_error_count:,}건"
        )
        self.kpi_values["optimization"].setText(f"{business.optimization_pending_count:,}건")
        self.kpi_supporting_values["optimization"].setText("승인 대기 제안 · 클릭하여 관리")
        seasonal_total = business.peak_count + business.shoulder_count + business.off_season_count
        seasonal_percent = (
            100 * (business.peak_count + business.shoulder_count) / seasonal_total
            if seasonal_total
            else 0.0
        )
        self.kpi_values["season"].setText(
            f"{business.peak_count + business.shoulder_count:,}벌"
        )
        self.kpi_supporting_values["season"].setText(
            f"제철 비율 {seasonal_percent:.0f}% · 역시즌 {business.off_season_count:,}벌"
        )
        portfolio = {item.market_tier: item for item in snapshot.portfolio}
        def share(tier: str) -> float:
            item = portfolio.get(tier)
            return item.value_share_percent if item is not None else 0.0

        self.portfolio_bar.set_shares(
            share("NON_MAINSTREAM"), share("MAINSTREAM"), share("HIGH_END")
        )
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
        self._bind_action_list(self.dirty_buttons, snapshot.dirty_inventory, "dirty")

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
            brand_title = f"[{item.brand}] {item.title}" if item.brand else item.title
            activity = (
                f"조회 {item.views:,}회" if metric == "views" else "수정 미반영"
                if metric == "dirty" else f"경과 {item.age_days}일"
            )
            button.setText(
                f"{brand_title}\n₩{item.price_krw:,} · {activity} · "
                f"경과 {item.age_days}일"
            )
            set_list_action(button)
            button.setMinimumHeight(44)
            button.setToolTip(f"{brand_title} · PID {item.pid or '—'}")
            button.setProperty("sku_id", item.sku_id)
            button.setEnabled(True)

    def show_command_progress(self, completed: int, total: int, label: str) -> None:
        """Render worker progress without moving work onto the GUI thread."""
        self.command_progress.setVisible(True)
        apply_progress_state(self.command_progress, completed, total, label)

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
        apply_progress_state(self.market_harvest_progress, completed, total, label)

    def clear_market_harvest_progress(self) -> None:
        """Hide target-harvest progress after completion."""
        self.market_harvest_progress.setVisible(False)
        self.market_harvest_progress.setRange(0, 100)
        self.market_harvest_progress.setValue(0)


__all__ = ["DashboardView"]

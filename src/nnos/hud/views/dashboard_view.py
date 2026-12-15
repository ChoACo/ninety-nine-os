"""PR-75: High-Density Bento Autonomous Command Center (Dashboard v3)."""

from __future__ import annotations

from datetime import datetime

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QColor, QMouseEvent, QPainter
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import BLUE, GOLD, MUTED, StatusBadge
from nnos.hud.viewmodels.dashboard_telemetry import DailyPlatformSalesRow
from nnos.hud.viewmodels.mission_control_vm import (
    CHECKPOINT_KEYS,
    ActionSkuSnapshot,
    MissionControlSnapshot,
)
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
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
        self.setFixedHeight(10)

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
    """Dashboard v3 Bento Grid: compact, zero-waste autonomous command center."""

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
        self._manual_progress_active = False
        self._running_pulse_step = 0
        self._clockwork_recent_activity: list[dict[str, object]] = []

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        container = QWidget()
        root = QVBoxLayout(container)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(10)
        scroll.setWidget(container)
        outer.addWidget(scroll)

        root.addWidget(make_page_header("관제 대시보드 v3 · 자율 운영 커맨드 센터"))

        # ── ROW 1: Compact Autonomous Clockwork Telemetry & Live Progress Gauge ──
        self.autonomous_engine_card = QFrame()
        self.autonomous_engine_card.setObjectName("card")
        style_surface_card(self.autonomous_engine_card, "toolbarCard")
        engine_layout = QVBoxLayout(self.autonomous_engine_card)
        engine_layout.setContentsMargins(12, 8, 12, 8)
        engine_layout.setSpacing(5)

        engine_header = QHBoxLayout()
        self.autonomous_engine_title = style_section_title(
            QLabel("⚙ 자율 시계태엽 엔진 · 실시간 양방향 운영 현황")
        )
        engine_header.addWidget(self.autonomous_engine_title)
        engine_header.addStretch(1)
        self.command_status_label = style_caption(QLabel("⚙ 자율 동기화 가동 중"))
        engine_header.addWidget(self.command_status_label)
        self.clockwork_log_button = QPushButton("📋 자율 로그")
        self.clockwork_log_button.setMinimumHeight(30)
        self.clockwork_log_button.setStyleSheet("padding: 2px 10px;")
        self.clockwork_log_button.clicked.connect(self._open_clockwork_activity_dialog)
        engine_header.addWidget(self.clockwork_log_button)
        self.clockwork_state_badge = StatusBadge("IDLE")
        engine_header.addWidget(self.clockwork_state_badge)
        engine_layout.addLayout(engine_header)

        self.autonomous_progress_bar = style_progress_bar(QProgressBar())
        self.autonomous_progress_bar.setFixedHeight(16)
        self.autonomous_progress_bar.setTextVisible(True)
        self.autonomous_progress_bar.setRange(0, 100)
        self.autonomous_progress_bar.setValue(10)
        self.autonomous_progress_bar.setFormat("자율 엔진 대기 중 · 다음 동기화 대기")
        engine_layout.addWidget(self.autonomous_progress_bar)
        self.command_progress = self.autonomous_progress_bar
        root.addWidget(self.autonomous_engine_card)

        # ── ROW 2: 3-Column Bento Top Grid (번장 | 밴드 | 통합 핵심 KPI·시세DB) ──
        top_bento = QHBoxLayout()
        top_bento.setSpacing(10)

        # Col 1: Bunjang Status Card
        self.bunjang_status_card = QFrame()
        self.bunjang_status_card.setObjectName("card")
        style_surface_card(self.bunjang_status_card, "kpiCard")
        bj_layout = QVBoxLayout(self.bunjang_status_card)
        bj_layout.setContentsMargins(12, 10, 12, 10)
        bj_layout.setSpacing(6)
        bj_header = QHBoxLayout()
        bj_header.addWidget(style_section_title(QLabel("⚡ 번개장터 현황판")))
        bj_header.addStretch(1)
        self.bunjang_auto_badge = style_caption(QLabel("⚙ 자율 15분"))
        bj_header.addWidget(self.bunjang_auto_badge)
        bj_layout.addLayout(bj_header)
        self.bunjang_inventory_summary = QLabel("판매중 0벌 · 숨김 0벌 · 미반영 0건")
        self.bunjang_inventory_summary.setWordWrap(True)
        bj_layout.addWidget(self.bunjang_inventory_summary)
        self.bunjang_sold_summary = style_caption(QLabel("이번 달 판매: 0건 · ₩0"))
        self.bunjang_sold_summary.setWordWrap(True)
        bj_layout.addWidget(self.bunjang_sold_summary)
        bj_layout.addStretch(1)
        self.bunjang_sync_sold_button = QPushButton("🧾 번장 판매완료 즉시 갱신")
        self.bunjang_sync_sold_button.setProperty("variant", "primary")
        self.bunjang_sync_sold_button.setFixedHeight(32)
        self.bunjang_sync_sold_button.clicked.connect(self.bunjang_sync_sold_requested.emit)
        bj_layout.addWidget(self.bunjang_sync_sold_button)
        top_bento.addWidget(self.bunjang_status_card, 1)

        # Col 2: Band Status Card
        self.band_status_card = QFrame()
        self.band_status_card.setObjectName("card")
        style_surface_card(self.band_status_card, "kpiCard")
        bd_layout = QVBoxLayout(self.band_status_card)
        bd_layout.setContentsMargins(12, 10, 12, 10)
        bd_layout.setSpacing(6)
        bd_header = QHBoxLayout()
        bd_header.addWidget(style_section_title(QLabel("🟢 네이버밴드 현황판")))
        bd_header.addStretch(1)
        self.band_auto_badge = style_caption(QLabel("⚙ 자율 10분"))
        bd_header.addWidget(self.band_auto_badge)
        bd_layout.addLayout(bd_header)
        self.band_inventory_summary = QLabel("게시중(30일) 0건 · 예약대기 0건 · OS연결 0건")
        self.band_inventory_summary.setWordWrap(True)
        bd_layout.addWidget(self.band_inventory_summary)
        self.band_sold_summary = style_caption(QLabel("이번 달 판매: 0건 · ₩0"))
        self.band_sold_summary.setWordWrap(True)
        bd_layout.addWidget(self.band_sold_summary)
        bd_layout.addStretch(1)
        self.band_sync_ledger_button = QPushButton("🟢 밴드 판매완료 즉시 갱신")
        self.band_sync_ledger_button.setToolTip("🟢 밴드 최신화 (최근 3일) 및 판매완료 즉시 갱신")
        self.band_sync_ledger_button.setProperty("variant", "primary")
        self.band_sync_ledger_button.setFixedHeight(32)
        self.band_sync_ledger_button.clicked.connect(self.band_sync_ledger_requested.emit)
        bd_layout.addWidget(self.band_sync_ledger_button)
        top_bento.addWidget(self.band_status_card, 1)

        # Col 3: Unified KPI & Market DB Summary Card
        self.summary_bento_card = QFrame()
        self.summary_bento_card.setObjectName("card")
        style_surface_card(self.summary_bento_card, "kpiCard")
        sum_layout = QVBoxLayout(self.summary_bento_card)
        sum_layout.setContentsMargins(12, 10, 12, 10)
        sum_layout.setSpacing(5)

        self.kpi_values: dict[str, QLabel] = {}
        self.kpi_supporting_values: dict[str, QLabel] = {}

        sales_header = QHBoxLayout()
        self.monthly_sales_title_label = style_section_title(QLabel("💰 이번 달 통합 실매출"))
        sales_header.addWidget(self.monthly_sales_title_label)
        sales_header.addStretch(1)
        self.kpi_values["sales"] = QLabel("—")
        style_metric_value(self.kpi_values["sales"])
        sales_header.addWidget(self.kpi_values["sales"])
        sum_layout.addLayout(sales_header)

        self.kpi_supporting_values["sales"] = style_caption(QLabel("—"))
        self.kpi_supporting_values["sales"].setWordWrap(True)
        sum_layout.addWidget(self.kpi_supporting_values["sales"])

        mini_kpi_row = QHBoxLayout()
        mini_kpi_row.setSpacing(10)
        self.kpi_values["workshop"] = _ClickableLabel("작업실 대기 0벌")
        self.kpi_values["workshop"].setCursor(Qt.CursorShape.PointingHandCursor)
        self.kpi_values["workshop"].setStyleSheet("color: #e2e8f0; font-weight: 600;")
        self.kpi_values["workshop"].clicked.connect(self.studio_requested.emit)
        self.kpi_supporting_values["workshop"] = QLabel("")
        self.kpi_supporting_values["workshop"].setVisible(False)

        self.kpi_values["optimization"] = _ClickableLabel("가격·노출 대기 0건")
        self.kpi_values["optimization"].setCursor(Qt.CursorShape.PointingHandCursor)
        self.kpi_values["optimization"].setStyleSheet("color: #38bdf8; font-weight: 600;")
        self.kpi_values["optimization"].setToolTip("클릭하면 가격·노출 관리 화면으로 이동")
        self.kpi_values["optimization"].clicked.connect(self.optimization_requested.emit)
        self.kpi_supporting_values["optimization"] = QLabel("")
        self.kpi_supporting_values["optimization"].setVisible(False)

        mini_kpi_row.addWidget(self.kpi_values["workshop"])
        mini_kpi_row.addWidget(QLabel("·"))
        mini_kpi_row.addWidget(self.kpi_values["optimization"])
        mini_kpi_row.addStretch(1)
        sum_layout.addLayout(mini_kpi_row)

        wh_row = QHBoxLayout()
        self.market_warehouse_summary = style_caption(QLabel("🌐 시세 DB: 누적 0건 (판매 0건)"))
        wh_row.addWidget(self.market_warehouse_summary, 1)
        self.market_harvest_button = QPushButton("📥 시세 보강")
        self.market_harvest_button.setFixedHeight(28)
        self.market_harvest_button.clicked.connect(self.market_harvest_requested.emit)
        wh_row.addWidget(self.market_harvest_button)
        sum_layout.addLayout(wh_row)

        self.market_harvest_progress = style_progress_bar(QProgressBar())
        self.market_harvest_progress.setVisible(False)
        sum_layout.addWidget(self.market_harvest_progress)

        # Compatibility-only hidden labels for retired secondary KPI keys.
        for key in ("inventory", "learning", "sync", "season"):
            hidden_val = QLabel("—")
            hidden_val.setVisible(False)
            hidden_sup = QLabel("—")
            hidden_sup.setVisible(False)
            self.kpi_values[key] = hidden_val
            self.kpi_supporting_values[key] = hidden_sup

        top_bento.addWidget(self.summary_bento_card, 1)
        root.addLayout(top_bento)

        # ── ROW 3: 2-Column Main Bento (Left: Daily Sales 54% | Right: Portfolio + TOP 5 46%) ──
        main_bento = QHBoxLayout()
        main_bento.setSpacing(10)

        # Left Column: Daily Per-Platform Sales & Actual Revenue Board
        self.daily_sales_card = QFrame()
        self.daily_sales_card.setObjectName("card")
        style_surface_card(self.daily_sales_card)
        daily_layout = QVBoxLayout(self.daily_sales_card)
        daily_layout.setContentsMargins(12, 10, 12, 10)
        daily_layout.setSpacing(6)
        daily_header = QHBoxLayout()
        daily_header.addWidget(
            style_section_title(QLabel("📅 날짜별 플랫폼별 판매 · 실매출 (이번 달)"))
        )
        daily_header.addStretch(1)
        self.daily_sales_summary = style_caption(QLabel("합계 0건 · ₩0"))
        daily_header.addWidget(self.daily_sales_summary)
        daily_layout.addLayout(daily_header)

        self.daily_sales_table = QTableWidget(0, 5)
        self.daily_sales_table.setHorizontalHeaderLabels(
            ["날짜", "번개장터", "네이버밴드", "당근·기타", "일일 합계"]
        )
        self.daily_sales_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.daily_sales_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.daily_sales_table.setAlternatingRowColors(True)
        vheader = self.daily_sales_table.verticalHeader()
        if vheader is not None:
            vheader.setVisible(False)
            vheader.setDefaultSectionSize(28)
        self.daily_sales_table.setMinimumHeight(230)
        self.daily_sales_table.setMaximumHeight(285)
        header = self.daily_sales_table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
            header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            header.setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
            self.daily_sales_table.setColumnWidth(0, 96)
            self.daily_sales_table.setColumnWidth(4, 118)
        daily_layout.addWidget(self.daily_sales_table)

        left_col = QVBoxLayout()
        left_col.setSpacing(8)
        left_col.addWidget(self.daily_sales_card)

        self.clockwork_feed_card = QFrame()
        self.clockwork_feed_card.setObjectName("card")
        style_surface_card(self.clockwork_feed_card)
        feed_layout = QVBoxLayout(self.clockwork_feed_card)
        feed_layout.setContentsMargins(12, 8, 12, 8)
        feed_layout.setSpacing(4)
        feed_head = QHBoxLayout()
        feed_head.addWidget(
            style_section_title(QLabel("⚡ 최근 자율 엔진 처리 타임라인"))
        )
        feed_head.addStretch(1)
        self.clockwork_feed_caption = style_caption(QLabel("실시간 양방향 동기화 이력"))
        feed_head.addWidget(self.clockwork_feed_caption)
        feed_layout.addLayout(feed_head)
        self.clockwork_feed_label = QLabel(
            "자율 엔진 초기 안정화 대기 중 · 첫 사이클 완료 시 실시간 처리 내역이 표시됩니다."
        )
        self.clockwork_feed_label.setWordWrap(True)
        self.clockwork_feed_label.setStyleSheet(
            "color: #CBD5E1; font-size: 12px; line-height: 1.45;"
        )
        feed_layout.addWidget(self.clockwork_feed_label, 1)
        left_col.addWidget(self.clockwork_feed_card, 1)
        main_bento.addLayout(left_col, 54)

        # Right Column: Portfolio Bar + Compact Tabbed TOP 5 Action Center
        right_col = QVBoxLayout()
        right_col.setSpacing(8)

        self.portfolio_frame = QFrame()
        self.portfolio_frame.setObjectName("card")
        style_surface_card(self.portfolio_frame)
        portfolio_layout = QVBoxLayout(self.portfolio_frame)
        portfolio_layout.setContentsMargins(12, 8, 12, 8)
        portfolio_layout.setSpacing(4)
        portfolio_layout.addWidget(
            style_section_title(QLabel("📊 3-Tier 재고 포트폴리오 · 건수 / 평가액"))
        )
        self.portfolio_bar = _PortfolioStackBar()
        portfolio_layout.addWidget(self.portfolio_bar)
        self.portfolio_label = style_caption(QLabel("비주류 0건 · 주류 0건 · 고가 0건"))
        portfolio_layout.addWidget(self.portfolio_label)
        right_col.addWidget(self.portfolio_frame)

        self.action_tabs_card = QFrame()
        self.action_tabs_card.setObjectName("card")
        style_surface_card(self.action_tabs_card)
        tabs_layout = QVBoxLayout(self.action_tabs_card)
        tabs_layout.setContentsMargins(10, 8, 10, 8)
        tabs_layout.setSpacing(4)
        self.action_tabs = QTabWidget()
        self.stale_frame, self.stale_layout, self.stale_buttons = self._action_list(
            "장기 정체 재고 TOP 5"
        )
        self.views_frame, self.views_layout, self.views_buttons = self._action_list(
            "고조회수 미판매 TOP 5"
        )
        self.dirty_frame, self.dirty_layout, self.dirty_buttons = self._action_list(
            "수정 미반영 TOP 5"
        )
        self.action_tabs.addTab(self.stale_frame, "⏳ 장기 정체 TOP 5")
        self.action_tabs.addTab(self.views_frame, "👀 고조회수 미판매")
        self.action_tabs.addTab(self.dirty_frame, "📝 수정 미반영")
        self.action_tabs.setMaximumHeight(295)
        tabs_layout.addWidget(self.action_tabs)
        right_col.addWidget(self.action_tabs_card)

        self.ops_health_card = QFrame()
        self.ops_health_card.setObjectName("card")
        style_surface_card(self.ops_health_card)
        ops_layout = QVBoxLayout(self.ops_health_card)
        ops_layout.setContentsMargins(12, 8, 12, 8)
        ops_layout.setSpacing(6)
        ops_head = QHBoxLayout()
        ops_head.addWidget(style_section_title(QLabel("🛡 실시간 양방향 운영 점검")))
        ops_head.addStretch(1)
        self.ops_health_badge = StatusBadge("SUCCEEDED")
        ops_head.addWidget(self.ops_health_badge)
        ops_layout.addLayout(ops_head)
        self.ops_health_summary = QLabel(
            "번장 숨김 필요 0건 · 7일 삭제 대기 0건 · 이중판매 경고 0건"
        )
        self.ops_health_summary.setWordWrap(True)
        ops_layout.addWidget(self.ops_health_summary)
        self.ops_health_detail = style_caption(
            QLabel("모든 채널 정합성이 정상입니다. 자율 엔진이 5~15분 주기로 양방향 보호합니다.")
        )
        self.ops_health_detail.setWordWrap(True)
        ops_layout.addWidget(self.ops_health_detail)
        right_col.addWidget(self.ops_health_card, 1)

        main_bento.addLayout(right_col, 46)
        root.addLayout(main_bento, 1)

        # ── Hidden Compatibility Containers (Checkpoints & Retired Manual Buttons) ──
        self.checkpoint_frame = QFrame()
        self.checkpoint_frame.setObjectName("card")
        style_surface_card(self.checkpoint_frame)
        runbook_layout = QVBoxLayout(self.checkpoint_frame)
        runbook_header = QHBoxLayout()
        runbook_header.addWidget(style_section_title(QLabel("일일 자동 운영 체크포인트")))
        runbook_header.addStretch(1)
        self.catchup_button = QPushButton("지금 캐치업 실행")
        self.catchup_button.setProperty("variant", "primary")
        self.catchup_button.clicked.connect(self.catchup_requested.emit)
        self.catchup_button.setVisible(False)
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
        self.checkpoint_frame.setVisible(False)
        root.addWidget(self.checkpoint_frame)

        operations = QFrame()
        self.bunjang_operations_panel = operations
        operations.setVisible(False)
        operations_layout = QVBoxLayout(operations)
        self.bunjang_sync_list_button = QPushButton("🔄 번장 재고 동기화")
        self.bunjang_apply_dirty_button = QPushButton("🚀 번장 미반영 전체 반영")
        self.bunjang_diagnose_button = QPushButton("🔍 번장 가격·노출 진단")
        self.band_cleanup_3d_button = QPushButton("🧹 밴드 판매 7일 경과 번장 정리")
        self.band_cleanup_3d_button.setVisible(False)
        self.bunjang_queue_sync_button = QPushButton("⏳ 번장 등록 대기열 대조")
        self.dashboard_refresh_button = QPushButton("🔄 전체 새로고침")
        self.dashboard_refresh_button.setVisible(False)
        self.bunjang_sync_list_button.clicked.connect(self.bunjang_sync_list_requested.emit)
        self.bunjang_apply_dirty_button.clicked.connect(self.bunjang_apply_dirty_requested.emit)
        self.bunjang_diagnose_button.clicked.connect(self.bunjang_diagnose_requested.emit)
        self.bunjang_queue_sync_button.clicked.connect(self.bunjang_queue_sync_requested.emit)
        for retired_btn in (
            self.bunjang_sync_list_button,
            self.bunjang_apply_dirty_button,
            self.bunjang_diagnose_button,
            self.band_cleanup_3d_button,
            self.bunjang_queue_sync_button,
            self.dashboard_refresh_button,
        ):
            retired_btn.setVisible(False)
            operations_layout.addWidget(retired_btn)

        self.operation_buttons = (
            self.bunjang_sync_sold_button,
            self.band_sync_ledger_button,
            self.bunjang_sync_list_button,
            self.bunjang_apply_dirty_button,
            self.bunjang_diagnose_button,
            self.band_cleanup_3d_button,
            self.bunjang_queue_sync_button,
        )
        self.auto_sync_toggle = QCheckBox("⏱ 자동 동기화")
        self.auto_sync_toggle.setChecked(False)
        self.auto_sync_toggle.setVisible(False)
        self.auto_sync_interval = QComboBox()
        self.auto_sync_interval.setVisible(False)
        self.auto_sync_status = style_caption(QLabel("자율 시계태엽 엔진 가동 중"))
        self.auto_sync_status.setVisible(False)
        operations_layout.addWidget(self.auto_sync_toggle)
        operations_layout.addWidget(self.auto_sync_interval)
        operations_layout.addWidget(self.auto_sync_status)
        root.addWidget(operations)

    def take_bunjang_operations_panel(self) -> QWidget:
        """Retained for legacy compatibility with older integration tests."""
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

    def update_clockwork_telemetry(self, telemetry: dict[str, object]) -> None:
        """Update the always-visible autonomous clockwork progress gauge bar."""
        if self._manual_progress_active:
            return
        state = str(telemetry.get("state") or "IDLE").upper()
        active_label = str(telemetry.get("active_label") or "자율 대기 중")
        next_label = str(telemetry.get("next_gear_label") or "")
        seconds_until = int(telemetry.get("seconds_until_next") or 0)
        progress_pct = int(telemetry.get("progress_pct") or 0)
        last_summary = str(telemetry.get("last_summary") or "").strip()
        raw_activity = telemetry.get("recent_activity")
        if isinstance(raw_activity, list):
            self._clockwork_recent_activity = [
                item for item in raw_activity if isinstance(item, dict)
            ]
            cnt = len(self._clockwork_recent_activity)
            self.clockwork_log_button.setText(
                f"📋 자율 로그 ({cnt})" if cnt > 0 else "📋 자율 로그"
            )
            if self._clockwork_recent_activity:
                feed_lines = []
                for entry in self._clockwork_recent_activity[:5]:
                    ts = str(entry.get("finished_at") or "")[11:19] or "--:--"
                    st = str(entry.get("status") or "OK")
                    icon = "✅" if st == "OK" else ("⚠" if st == "ERROR" else "⏭")
                    lbl = str(entry.get("label") or "")
                    sm = str(entry.get("summary") or "")
                    feed_lines.append(f"{icon} [{ts}] {lbl} · {sm}")
                self.clockwork_feed_label.setText("\n".join(feed_lines))

        if state == "RUNNING":
            self.clockwork_state_badge.set_status("RUNNING")
            self.command_status_label.setText(f"⚡ 자율 실행 중: {active_label}")
            pulse_values = (35, 55, 75, 90)
            val = pulse_values[self._running_pulse_step % len(pulse_values)]
            self._running_pulse_step += 1
            self.autonomous_progress_bar.setRange(0, 100)
            self.autonomous_progress_bar.setValue(val)
            self.autonomous_progress_bar.setFormat(f"⚡ 실행 중 · {active_label} (%p%)")
            return

        if state == "LOCKOUT":
            self.clockwork_state_badge.set_status("WARNING")
            self.command_status_label.setText("🔒 다미네 21:00 마감 락아웃 보호 중")
            self.autonomous_progress_bar.setRange(0, 100)
            self.autonomous_progress_bar.setValue(100)
            self.autonomous_progress_bar.setFormat("🔒 마감 락아웃 보호 · 밴드 자동 작업 일시 대기")
            return

        if state == "WARMUP":
            self.clockwork_state_badge.set_status("IDLE")
            self.command_status_label.setText(f"⚙ {active_label}")
            self.autonomous_progress_bar.setRange(0, 100)
            self.autonomous_progress_bar.setValue(max(0, min(100, progress_pct)))
            self.autonomous_progress_bar.setFormat(f"엔진 안정화 · {seconds_until}초 후 자율 시작")
            return

        self.clockwork_state_badge.set_status("SUCCEEDED")
        if last_summary:
            self.command_status_label.setText(f"⚙ 최근 완료: {last_summary}")
        else:
            self.command_status_label.setText("⚙ 자율 시계태엽 엔진 정상 가동 중")

        mins, secs = divmod(max(0, seconds_until), 60)
        eta = f"{mins}분 {secs:02d}초" if mins > 0 else f"{secs}초"
        self.autonomous_progress_bar.setRange(0, 100)
        self.autonomous_progress_bar.setValue(max(0, min(100, progress_pct)))
        if next_label:
            self.autonomous_progress_bar.setFormat(
                f"자율 가동 중 · 다음 [{next_label}] {eta} 후 (%p%)"
            )
        else:
            self.autonomous_progress_bar.setFormat("자율 가동 중 · 대기 (%p%)")

    def _open_clockwork_activity_dialog(self) -> None:
        """Show the recent autonomous clockwork engine activity timeline."""
        dialog = QDialog(self)
        dialog.setWindowTitle("자율 시계태엽 엔진 · 최근 실행 이력")
        dialog.resize(640, 380)
        layout = QVBoxLayout(dialog)
        layout.setContentsMargins(14, 14, 14, 14)
        layout.setSpacing(8)
        layout.addWidget(
            style_caption(
                QLabel("최근 자율 동기화 · 번장 자동 숨김 · 7일 삭제 · 이중판매 경고 이력 (최신순)")
            )
        )
        viewer = QPlainTextEdit(dialog)
        viewer.setReadOnly(True)
        lines: list[str] = []
        for entry in self._clockwork_recent_activity:
            ts = str(entry.get("finished_at") or "")[11:19] or "--:--:--"
            status = str(entry.get("status") or "OK")
            label = str(entry.get("label") or entry.get("gear_id") or "")
            summary = str(entry.get("summary") or "")
            lines.append(f"[{ts}] [{status}] {label} — {summary}")
        viewer.setPlainText(
            "\n".join(lines) if lines else "아직 기록된 자율 엔진 실행 이력이 없습니다."
        )
        layout.addWidget(viewer, 1)
        close_btn = QPushButton("닫기", dialog)
        close_btn.clicked.connect(dialog.accept)
        layout.addWidget(close_btn, 0, Qt.AlignmentFlag.AlignRight)
        dialog.exec()

    def _action_list(self, _title: str) -> tuple[QFrame, QVBoxLayout, list[QPushButton]]:
        frame = QFrame()
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(4, 6, 4, 4)
        layout.setSpacing(4)
        buttons: list[QPushButton] = []
        for _ in range(5):
            button = QPushButton("데이터 없음")
            button.setEnabled(False)
            button.clicked.connect(
                lambda _checked=False, target=button: self.sku_open_requested.emit(
                    str(target.property("sku_id") or "")
                )
            )
            button.setMinimumHeight(42)
            set_list_action(button)
            layout.addWidget(button)
            buttons.append(button)
        layout.addStretch(1)
        return frame, layout, buttons

    def _bind_daily_sales_table(self, rows: tuple[DailyPlatformSalesRow, ...]) -> None:
        self.daily_sales_table.setRowCount(len(rows))
        total_cnt = 0
        total_rev = 0
        total_bj_rev = 0
        total_bd_rev = 0
        total_ot_rev = 0
        for row_idx, item in enumerate(rows):
            total_cnt += item.total_count
            total_rev += item.total_revenue_krw
            total_bj_rev += item.bunjang_revenue_krw
            total_bd_rev += item.band_revenue_krw
            total_ot_rev += item.other_revenue_krw

            bj_text = (
                f"{item.bunjang_count:,}건 · ₩{item.bunjang_revenue_krw:,}"
                if item.bunjang_count > 0
                else "—"
            )
            bd_text = (
                f"{item.band_count:,}건 · ₩{item.band_revenue_krw:,}"
                if item.band_count > 0
                else "—"
            )
            ot_text = (
                f"{item.other_count:,}건 · ₩{item.other_revenue_krw:,}"
                if item.other_count > 0
                else "—"
            )
            cells = (
                (item.sale_date, Qt.AlignmentFlag.AlignCenter),
                (bj_text, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                (bd_text, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                (ot_text, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                (
                    f"{item.total_count:,}건 · ₩{item.total_revenue_krw:,}",
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                ),
            )
            for col_idx, (text, align) in enumerate(cells):
                cell = QTableWidgetItem(text)
                cell.setTextAlignment(align)
                self.daily_sales_table.setItem(row_idx, col_idx, cell)
        other_suffix = f" · 당근/기타 ₩{total_ot_rev:,}" if total_ot_rev > 0 else ""
        self.daily_sales_summary.setText(
            f"이번 달 {total_cnt:,}건 · ₩{total_rev:,} "
            f"(번장 ₩{total_bj_rev:,} · 밴드 ₩{total_bd_rev:,}{other_suffix})"
        )

    def bind(self, snapshot: MissionControlSnapshot) -> None:
        """Render Bento platform cards, daily sales, portfolio, and tabbed TOP 5."""
        business = snapshot.business
        bj = snapshot.bunjang_status
        bd = snapshot.band_status

        self.bunjang_inventory_summary.setText(
            f"판매중 {bj.active_count:,}벌 · 숨김 {bj.hidden_or_reserved_count:,}벌 · "
            f"미반영 {bj.dirty_or_linked_count:,}건 · ₩{bj.inventory_value_krw:,}"
        )
        month_num = snapshot.captured_at.month
        self.monthly_sales_title_label.setText(f"💰 {month_num}월 통합 실매출")
        self.bunjang_sold_summary.setText(
            f"{month_num}월 판매: {bj.sold_30d_count:,}건 · 실매출 ₩{bj.sold_30d_revenue_krw:,}"
        )

        self.band_inventory_summary.setText(
            f"게시중(30일) {bd.active_count:,}건 · "
            f"예약대기 {bd.hidden_or_reserved_count:,}건 · "
            f"OS 1:1 연결 {bd.dirty_or_linked_count:,}건"
        )
        self.band_sold_summary.setText(
            f"{month_num}월 판매: {bd.sold_30d_count:,}건 · 실매출 ₩{bd.sold_30d_revenue_krw:,}"
        )

        self._bind_daily_sales_table(snapshot.daily_platform_sales)

        self.kpi_values["inventory"].setText(f"₩{business.inventory_value_krw:,}")
        self.kpi_supporting_values["inventory"].setText(
            f"운영 {business.platform_count:,}벌 · 판매중 {business.platform_selling_count:,} · "
            f"숨김 {business.platform_hidden_count:,} · 미반영 {business.platform_dirty_count:,}"
        )
        self.kpi_values["workshop"].setText(f"작업실 대기 {business.unlisted_count:,}벌")
        self.kpi_supporting_values["workshop"].setText("상품화 대기 · 클릭하여 작업실 열기")

        other_cnt = int(getattr(snapshot, "other_month_sold_count", 0) or 0)
        other_rev = int(getattr(snapshot, "other_month_revenue_krw", 0) or 0)
        combined_month_rev = bj.sold_30d_revenue_krw + bd.sold_30d_revenue_krw + other_rev
        combined_month_cnt = bj.sold_30d_count + bd.sold_30d_count + other_cnt
        other_part = f" · 당근/기타 {other_cnt:,}건(₩{other_rev:,})" if other_cnt > 0 else ""
        self.kpi_values["sales"].setText(f"₩{combined_month_rev:,}")
        self.kpi_supporting_values["sales"].setText(
            f"{month_num}월 총 {combined_month_cnt:,}건 · "
            f"번장 {bj.sold_30d_count:,}건(₩{bj.sold_30d_revenue_krw:,}) · "
            f"밴드 {bd.sold_30d_count:,}건(₩{bd.sold_30d_revenue_krw:,}){other_part}"
        )
        need_hide = int(getattr(snapshot, "ops_need_hide_count", 0) or 0)
        grace_7d = int(getattr(snapshot, "ops_grace_7d_ready_count", 0) or 0)
        double_warn = int(getattr(snapshot, "ops_double_sale_warning_count", 0) or 0)
        self.ops_health_summary.setText(
            f"번장 숨김 필요 {need_hide:,}건 · 7일 삭제 대기 {grace_7d:,}건 · "
            f"이중판매 경고 {double_warn:,}건"
        )
        if double_warn > 0:
            self.ops_health_badge.set_status("FAILED")
            self.ops_health_detail.setText(
                f"⚠ 이중판매 경고 {double_warn}건 감지 · "
                "예외 승인함 또는 대조 탭을 확인하세요."
            )
        elif need_hide > 0 or grace_7d > 0:
            self.ops_health_badge.set_status("WARNING")
            self.ops_health_detail.setText(
                "자율 시계태엽 엔진이 다음 사이클에서 번장 숨김·7일 정리를 자동 처리합니다."
            )
        else:
            self.ops_health_badge.set_status("SUCCEEDED")
            self.ops_health_detail.setText(
                "전 채널 정합성 정상 · 자율 엔진이 5~15분 주기로 양방향 보호 중입니다."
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
        self.kpi_values["optimization"].setText(
            f"가격·노출 대기 {business.optimization_pending_count:,}건"
        )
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
                    f"{_TIER_LABELS[tier]} {item.inventory_count:,}건 "
                    f"({item.value_share_percent:.1f}%)"
                )
        self.portfolio_label.setText("  |  ".join(portfolio_text))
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
            button.setMinimumHeight(42)
            button.setToolTip(f"{brand_title} · PID {item.pid or '—'}")
            button.setProperty("sku_id", item.sku_id)
            button.setEnabled(True)

    def show_command_progress(self, completed: int, total: int, label: str) -> None:
        """Render manual or background command progress on the always-visible gauge."""
        self._manual_progress_active = True
        self.clockwork_state_badge.set_status("RUNNING")
        self.autonomous_progress_bar.setVisible(True)
        apply_progress_state(self.autonomous_progress_bar, completed, total, label)

    def clear_command_progress(self) -> None:
        """Return the always-visible gauge to idle autonomous standby (never hides it)."""
        self._manual_progress_active = False
        self.clockwork_state_badge.set_status("SUCCEEDED")
        self.autonomous_progress_bar.setVisible(True)
        self.autonomous_progress_bar.setRange(0, 100)
        self.autonomous_progress_bar.setValue(100)
        self.autonomous_progress_bar.setFormat("자율 시계태엽 엔진 대기 중 · 완료")

    def set_market_warehouse_summary(self, total: int, sold: int) -> None:
        """Render accumulated market listing and sold-observation totals."""
        self.market_warehouse_summary.setText(
            f"🌐 시세 DB: {max(0, total):,}건 (판매 {max(0, sold):,}건)"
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

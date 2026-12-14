"""Operator-approved pricing and search-exposure optimization workspace."""

from __future__ import annotations

import html
from collections.abc import Callable, Mapping
from datetime import datetime
from inspect import Parameter, signature
from typing import cast

from PyQt6.QtCore import Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.channels.band.planner import next_band_reservation_datetime
from nnos.domain.entities import kst_now
from nnos.domain.enums import GenderTarget
from nnos.hud.theme import status_color, status_label
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    apply_unified_table_style,
    make_page_header,
    set_button_variant,
    style_metric_value,
    style_progress_bar,
    style_section_title,
    style_surface_card,
)
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.intelligence.band_disposal_selector import (
    BandDisposalCandidate,
    BandDisposalSelector,
)
from nnos.intelligence.optimization_impact import OptimizationImpactTracker
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository
from nnos.ledger.optimization_repo import (
    OptimizationProposal,
    OptimizationProposalRepository,
)
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)

ResultHandler = Callable[[object], None]
ProgressReporter = Callable[[int, int, str], None]
ProgressOperation = Callable[[ProgressReporter], object]

_STATUS_FILTERS: tuple[tuple[str, str | None], ...] = (
    ("대기중", "PENDING"),
    ("승인됨", "APPROVED"),
    ("반영완료", "APPLIED"),
    ("반려됨", "REJECTED"),
    ("전체", None),
)
_DIAGNOSIS_FILTERS: tuple[tuple[str, str | None], ...] = (
    ("전체 유형", None),
    ("가격 저항선", "PRICE_RESISTANCE"),
    ("노출 부족", "LOW_EXPOSURE"),
    ("매력도 보강", "LOW_CONVERSION"),
    ("제철 가격 관리", "SEASON_READY"),
)
_SORT_OPTIONS: tuple[tuple[str, str], ...] = (
    ("경과일 오래된 순", "AGE_DESC"),
    ("인하폭 큰 순", "DISCOUNT_DESC"),
    ("조회수 높은 순", "VIEWS_DESC"),
    ("최신 진단 순", "CREATED_DESC"),
)
_DIAGNOSIS_LABELS = {
    "PRICE_RESISTANCE": "가격 저항선",
    "LOW_EXPOSURE": "노출 부족",
    "LOW_CONVERSION": "매력도 보강",
    "SEASON_READY": "제철 가격 관리",
}
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}
_SEASON_LABELS = {
    "PEAK": "제철",
    "SHOULDER": "환절기",
    "OFF_SEASON": "역시즌",
}
_STATUS_LABELS = {
    "PENDING": "대기중",
    "APPROVED": "승인됨",
    "APPLIED": "반영완료",
    "REJECTED": "반려됨",
}


class _OptimizationTask(QThread):
    progress_updated = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(
        self,
        operation: ProgressOperation,
        parent: QWidget,
        label: str,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = "bunjang",
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._label = label
        self._session_coordinator = session_coordinator
        self._channel_scope = channel_scope

    def run(self) -> None:
        try:
            self.progress_updated.emit(0, 0, self._label)
            result = run_with_user_session(
                self._session_coordinator,
                self._channel_scope,
                lambda: self._operation(self.progress_updated.emit),
            )
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class OptimizationCenter(QWidget):
    """Review, edit, approve, reject, and verify optimized Bunjang proposals."""

    status_message = pyqtSignal(str, arguments=())
    pending_count_changed = pyqtSignal(int, arguments=())
    proposals_changed = pyqtSignal(object, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        parent: QWidget | None = None,
        *,
        diagnose_command: Callable[[], object] | None = None,
        forced_diagnose_command: Callable[[], object] | None = None,
        approve_command: Callable[..., object] | None = None,
        approve_all_command: Callable[[], object] | None = None,
        reject_command: Callable[..., object] | None = None,
        apply_approved_command: Callable[..., object] | None = None,
        approve_band_disposal_command: Callable[..., object] | None = None,
        ai_rewrite_command: Callable[[str], object] | None = None,
        session_coordinator: ChannelSessionCoordinator | None = None,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self.setMinimumHeight(620)
        self._proposals = OptimizationProposalRepository(db)
        self._sale_outcomes = SaleOutcomeRepository(db)
        self._historical_sales = HistoricalSaleRepository(db)
        self._skus = SkuRepository(db)
        self._diagnose_command = diagnose_command
        self._forced_diagnose_command = forced_diagnose_command
        self._approve_command = approve_command
        self._approve_all_command = approve_all_command
        self._reject_command = reject_command
        self._apply_approved_command = apply_approved_command
        self._approve_band_disposal_command = approve_band_disposal_command
        self._ai_rewrite_command = ai_rewrite_command
        self._session_coordinator = session_coordinator
        self._syncing_checks = False
        self._entries: dict[str, OptimizationProposal] = {}
        self._band_candidates: dict[str, BandDisposalCandidate] = {}
        self._active_task: _OptimizationTask | None = None
        self._task_handler: ResultHandler | None = None
        self._task_label = ""
        self._task_has_popup = True
        self._price_evidence_dialog: PriceEvidenceDialog | None = None
        self._band_result_dialog: QMessageBox | None = None
        self._result_dialog: QMessageBox | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("가격 · 노출 최적화"))
        self.subtabs = QTabWidget()
        self.bunjang_tab = QWidget()
        self.bunjang_layout = QVBoxLayout(self.bunjang_tab)
        self.bunjang_layout.setContentsMargins(0, 0, 0, 0)
        self.bunjang_layout.setSpacing(10)
        self.subtabs.addTab(self.bunjang_tab, "📊 번개 가격 · 노출 제안")
        self.subtabs.tabBar().setVisible(False)
        self.band_tab = QWidget()
        band_layout = QVBoxLayout(self.band_tab)
        band_layout.setContentsMargins(8, 8, 8, 8)
        band_layout.setSpacing(10)
        self.band_tab.setVisible(False)
        root.addWidget(self.subtabs)
        # Compact KPI + Sales Learning Summary strip
        kpi_strip = QHBoxLayout()
        kpi_strip.setSpacing(12)
        self.status_kpi_label = QLabel("대기 0건 · 승인 0건 · 반영완료 0건 · 반려 0건")
        self.status_kpi_label.setStyleSheet("font-weight: 600; color: #E2E8F0;")
        kpi_strip.addWidget(self.status_kpi_label)
        kpi_strip.addStretch(1)
        self.learning_summary_label = QLabel()
        self.learning_summary_label.setObjectName("salesLearningSummary")
        self.learning_summary_label.setWordWrap(True)
        self.learning_summary_label.setProperty("role", "caption")
        kpi_strip.addWidget(self.learning_summary_label)
        self.bunjang_layout.addLayout(kpi_strip)

        # Row 1: Primary diagnosis & bulk apply actions
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.diagnose_button = QPushButton("🔍 상품 진단")
        self.diagnose_button.setToolTip("번개장터 활성 상품의 조회·찜·경과일 기준 최적화 제안 생성")
        self.diagnose_button.clicked.connect(self.run_diagnosis)
        toolbar.addWidget(self.diagnose_button)
        self.force_diagnose_button = QPushButton("⚡ 강제 진단")
        self.force_diagnose_button.setToolTip("최근 3일 수정일 쿨다운을 무시하고 전체 상품 재진단")
        self.force_diagnose_button.clicked.connect(self.run_forced_diagnosis)
        toolbar.addWidget(self.force_diagnose_button)
        self.approve_all_button = QPushButton("✅ 대기 전체 승인")
        self.approve_all_button.clicked.connect(self.approve_all_pending)
        toolbar.addWidget(self.approve_all_button)
        self.apply_approved_button = QPushButton("🚀 승인 건 번개 반영 (0)")
        self.apply_approved_button.setProperty("variant", "primary")
        self.apply_approved_button.clicked.connect(self.apply_approved)
        toolbar.addWidget(self.apply_approved_button)
        toolbar.addStretch(1)
        self.clear_status_button = QPushButton("🧹 현재 목록 비우기")
        self.clear_status_button.setProperty("variant", "subtle")
        self.clear_status_button.setToolTip("현재 선택한 상태 필터의 제안 기록을 일괄 삭제합니다.")
        self.clear_status_button.clicked.connect(self.clear_current_status_proposals)
        toolbar.addWidget(self.clear_status_button)
        self.bunjang_layout.addLayout(toolbar)

        # Row 2: Filter, Diagnosis Type, Sort, Search
        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(8)
        filter_bar.addWidget(QLabel("상태"))
        self.status_filter = QComboBox()
        for label, status in _STATUS_FILTERS:
            self.status_filter.addItem(label, status)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        filter_bar.addWidget(self.status_filter)

        filter_bar.addWidget(QLabel("유형"))
        self.diagnosis_filter = QComboBox()
        for label, code in _DIAGNOSIS_FILTERS:
            self.diagnosis_filter.addItem(label, code)
        self.diagnosis_filter.currentIndexChanged.connect(self.refresh)
        filter_bar.addWidget(self.diagnosis_filter)

        filter_bar.addWidget(QLabel("정렬"))
        self.sort_combo = QComboBox()
        for label, key in _SORT_OPTIONS:
            self.sort_combo.addItem(label, key)
        self.sort_combo.currentIndexChanged.connect(self.refresh)
        filter_bar.addWidget(self.sort_combo)

        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("상품명 · 브랜드 검색...")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self.refresh)
        filter_bar.addWidget(self.search_input, 1)
        self.bunjang_layout.addLayout(filter_bar)

        self.progress_label, self.progress_bar = self._add_progress_row(
            self.bunjang_layout, "optimizationProgressLabel", "optimizationProgressBar"
        )

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)

        # Left column: multi-select header + checkable proposal list + batch action bar
        left_panel = QFrame()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.setSpacing(6)

        sel_bar = QHBoxLayout()
        self.select_all_checkbox = QCheckBox("전체 선택")
        self.select_all_checkbox.stateChanged.connect(self._toggle_select_all)
        sel_bar.addWidget(self.select_all_checkbox)
        sel_bar.addStretch(1)
        self.selection_count_label = QLabel("선택 0건 / 표시 0건")
        self.selection_count_label.setProperty("role", "caption")
        sel_bar.addWidget(self.selection_count_label)
        left_layout.addLayout(sel_bar)

        self.proposal_list = QListWidget()
        self.proposal_list.setMinimumWidth(380)
        self.proposal_list.currentItemChanged.connect(self._select_proposal)
        self.proposal_list.itemChanged.connect(self._on_proposal_item_changed)
        left_layout.addWidget(self.proposal_list, 1)

        batch_bar = QHBoxLayout()
        batch_bar.setSpacing(6)
        self.approve_checked_button = QPushButton("✅ 선택 승인")
        self.approve_checked_button.clicked.connect(self.approve_checked_proposals)
        batch_bar.addWidget(self.approve_checked_button)
        self.apply_checked_now_button = QPushButton("🚀 선택 즉시 반영")
        self.apply_checked_now_button.setProperty("variant", "primary")
        self.apply_checked_now_button.clicked.connect(self.apply_checked_proposals_now)
        batch_bar.addWidget(self.apply_checked_now_button)
        self.reject_checked_button = QPushButton("❌ 선택 반려")
        self.reject_checked_button.clicked.connect(self.reject_checked_proposals)
        batch_bar.addWidget(self.reject_checked_button)
        self.delete_checked_button = QPushButton("🗑 선택 삭제")
        set_button_variant(self.delete_checked_button, "danger")
        self.delete_checked_button.clicked.connect(self.delete_checked_proposals)
        batch_bar.addWidget(self.delete_checked_button)
        left_layout.addLayout(batch_bar)
        splitter.addWidget(left_panel)

        # Right column: structured diff + quick price nudges + single-item actions
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        detail = QVBoxLayout(panel)
        detail.setContentsMargins(14, 12, 14, 12)
        self.detail_title = style_metric_value(QLabel("제안을 선택하세요"))
        detail.addWidget(self.detail_title)
        self.reason_label = QLabel("진단 사유가 여기에 표시됩니다.")
        self.reason_label.setWordWrap(True)
        self.reason_label.setProperty("role", "caption")
        detail.addWidget(self.reason_label)
        self.metrics_label = QLabel("")
        self.metrics_label.setWordWrap(True)
        detail.addWidget(self.metrics_label)
        self.comparison_label = QLabel("")
        self.comparison_label.setWordWrap(True)
        self.comparison_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.comparison_label.setProperty("role", "statusPill")
        detail.addWidget(self.comparison_label)
        self.impact_banner_label = QLabel("")
        self.impact_banner_label.setObjectName("optimizationImpactBanner")
        self.impact_banner_label.setWordWrap(True)
        self.impact_banner_label.setTextFormat(Qt.TextFormat.RichText)
        self.impact_banner_label.setProperty("role", "statusPill")
        self.impact_banner_label.setVisible(False)
        detail.addWidget(self.impact_banner_label)

        detail_tools_row = QHBoxLayout()
        detail_tools_row.setSpacing(6)
        self.price_evidence_button = QPushButton("📊 가격 산정 근거")
        self.price_evidence_button.setObjectName("priceEvidenceButton")
        self.price_evidence_button.clicked.connect(self.show_price_evidence)
        self.price_evidence_button.setEnabled(False)
        detail_tools_row.addWidget(self.price_evidence_button, 1)
        self.ai_rewrite_button = QPushButton("✨ AI 문구·제목 리라이팅")
        self.ai_rewrite_button.setObjectName("aiRewriteButton")
        self.ai_rewrite_button.setToolTip(
            "선택한 대기 제안을 진단 유형에 맞춰 AI(또는 로컬 MD 규칙)로 제목·태그·본문 리라이팅"
        )
        self.ai_rewrite_button.clicked.connect(self.rewrite_selected_with_ai)
        self.ai_rewrite_button.setEnabled(False)
        detail_tools_row.addWidget(self.ai_rewrite_button, 1)
        detail.addLayout(detail_tools_row)

        form = QFormLayout()
        price_row = QHBoxLayout()
        price_row.setSpacing(6)
        self.price_input = QSpinBox()
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        price_row.addWidget(self.price_input, 1)
        self._price_nudge_buttons: list[QPushButton] = []
        for delta, lbl in (
            (-5000, "-5천"),
            (-2000, "-2천"),
            (-1000, "-1천"),
            (1000, "+1천"),
            (2000, "+2천"),
        ):
            btn = QPushButton(lbl)
            btn.setFixedWidth(48)
            btn.clicked.connect(lambda _checked=False, d=delta: self._nudge_price(d))
            self._price_nudge_buttons.append(btn)
            price_row.addWidget(btn)
        form.addRow("제안 가격", price_row)
        self.title_input = QLineEdit()
        form.addRow("제목", self.title_input)
        self.tags_input = QLineEdit()
        self.tags_input.setPlaceholderText("검색 태그를 쉼표로 구분")
        form.addRow("태그", self.tags_input)
        self.description_input = QTextEdit()
        self.description_input.setMaximumHeight(150)
        form.addRow("본문", self.description_input)
        detail.addLayout(form, 1)

        actions = QHBoxLayout()
        self.approve_button = QPushButton("✅ 원클릭 승인")
        self.approve_button.setProperty("variant", "primary")
        self.approve_button.clicked.connect(self.approve_selected)
        actions.addWidget(self.approve_button)
        self.apply_now_button = QPushButton("🚀 승인 후 즉시 번개 반영")
        self.apply_now_button.setProperty("variant", "primary")
        self.apply_now_button.clicked.connect(self.apply_selected_now)
        actions.addWidget(self.apply_now_button)
        self.reject_button = QPushButton("❌ 반려")
        self.reject_button.clicked.connect(self.reject_selected)
        actions.addWidget(self.reject_button)
        self.delete_button = QPushButton("🗑 삭제")
        set_button_variant(self.delete_button, "danger")
        self.delete_button.setToolTip("선택한 제안 기록을 DB에서 즉시 삭제합니다.")
        self.delete_button.clicked.connect(self.delete_selected_proposal)
        actions.addWidget(self.delete_button)
        detail.addLayout(actions)
        splitter.addWidget(panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        self.bunjang_layout.addWidget(splitter, 1)

        band_header = QHBoxLayout()
        self.band_schedule_label = style_section_title(QLabel())
        band_header.addWidget(self.band_schedule_label)
        band_header.addStretch(1)
        self.generate_band_recommendations_button = QPushButton("🔍 밴드 처분 추천 생성")
        self.generate_band_recommendations_button.clicked.connect(
            self.generate_band_recommendations
        )
        band_header.addWidget(self.generate_band_recommendations_button)
        band_layout.addLayout(band_header)
        self.band_progress_label, self.band_progress_bar = self._add_progress_row(
            band_layout, "bandOptimizationProgressLabel", "bandOptimizationProgressBar"
        )
        self._progress_widgets = [
            (self.progress_label, self.progress_bar),
            (self.band_progress_label, self.band_progress_bar),
        ]
        self.band_recommendation_summary = QLabel("추천을 생성해 주세요.")
        band_layout.addWidget(self.band_recommendation_summary)
        self.band_recommendation_table = QTableWidget(0, 9)
        self.band_recommendation_table.setHorizontalHeaderLabels(
            [
                "선택",
                "상품명",
                "성별",
                "등급",
                "번개 현재가",
                "경과일",
                "예정 예약 시각",
                "경매 시작가",
                "선정 사유",
            ]
        )
        self.band_recommendation_table.setAlternatingRowColors(True)
        self.band_recommendation_table.setSelectionBehavior(
            QTableWidget.SelectionBehavior.SelectRows
        )
        header = self.band_recommendation_table.horizontalHeader()
        assert header is not None
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        self.band_recommendation_table.setColumnWidth(0, 52)
        self.band_recommendation_table.setColumnWidth(2, 72)
        self.band_recommendation_table.setColumnWidth(3, 72)
        self.band_recommendation_table.setColumnWidth(4, 100)
        self.band_recommendation_table.setColumnWidth(5, 72)
        self.band_recommendation_table.setColumnWidth(6, 115)
        self.band_recommendation_table.setColumnWidth(7, 115)
        apply_unified_table_style(self.band_recommendation_table)
        band_layout.addWidget(self.band_recommendation_table, 1)
        self.approve_band_reservations_button = QPushButton(
            "🚀 선택 상품 밴드 예약 승인"
        )
        self.approve_band_reservations_button.setProperty("variant", "primary")
        self.approve_band_reservations_button.clicked.connect(
            self.approve_selected_band_reservations
        )
        self.approve_band_reservations_button.setEnabled(
            self._approve_band_disposal_command is not None
        )
        band_layout.addWidget(self.approve_band_reservations_button)
        self._update_band_schedule_label()
        self._initial_load_done = not defer_initial_load
        if not defer_initial_load:
            self.refresh()

    def set_session_coordinator(
        self, coordinator: ChannelSessionCoordinator | None
    ) -> None:
        """Bind the per-store ChannelSessionCoordinator after window setup."""
        self._session_coordinator = coordinator

    def take_band_disposal_tab(self) -> QWidget:
        """Detach Band disposal recommendations for the Band workspace."""
        index = self.subtabs.indexOf(self.band_tab)
        if index < 0:
            raise RuntimeError("밴드 저가 처분 추천 탭이 이미 분리되었습니다.")
        self.subtabs.removeTab(index)
        self.band_tab.setParent(None)
        self.band_tab.setVisible(True)
        self.subtabs.tabBar().setVisible(self.subtabs.count() > 1)
        return self.band_tab

    @staticmethod
    def _add_progress_row(
        layout: QVBoxLayout, label_name: str, bar_name: str
    ) -> tuple[QLabel, QProgressBar]:
        row = QHBoxLayout()
        label = QLabel("대기 중")
        label.setObjectName(label_name)
        label.setMinimumWidth(240)
        row.addWidget(label, 1)
        bar = style_progress_bar(QProgressBar(), min_width=240)
        bar.setObjectName(bar_name)
        bar.setRange(0, 100)
        bar.setValue(0)
        bar.setVisible(False)
        row.addWidget(bar)
        layout.addLayout(row)
        return label, bar

    def _update_band_schedule_label(self) -> None:
        now = kst_now()
        target = next_band_reservation_datetime(now)
        day_label = "오늘" if target.date() == now.date() else "익일"
        self.band_schedule_label.setText(
            f"예약 예정: {day_label} 10:00 · {target.date().isoformat()}"
        )

    def generate_band_recommendations(self) -> None:
        """Refresh the low-price disposal shortlist from the ledger snapshot."""
        self._update_band_schedule_label()
        self._start_task(
            "밴드 처분 추천 생성 중...",
            self._load_band_recommendations,
            self._finish_band_recommendations,
            progress_label="밴드 처분 추천 생성 중...",
        )

    def _load_band_recommendations(self, report: ProgressReporter) -> object:
        return BandDisposalSelector(self._skus.db).recommend(
            progress_callback=lambda current, total, _label: report(
                current, total, "밴드 처분 추천 생성 중..."
            )
        )

    def _finish_band_recommendations(self, payload: object) -> None:
        if not hasattr(payload, "candidates"):
            return
        self._render_band_recommendations(payload)

    def _render_band_recommendations(self, recommendation: object) -> None:
        try:
            candidates = recommendation.candidates  # type: ignore[attr-defined]
            eligible_pool_count = recommendation.eligible_pool_count  # type: ignore[attr-defined]
        except Exception as exc:
            self.status_message.emit(f"밴드 처분 추천 생성 실패: {type(exc).__name__}: {exc}")
            return
        self._band_candidates = {
            item.sku_id: item for item in candidates
        }
        table = self.band_recommendation_table
        table.setRowCount(len(candidates))
        for row, candidate in enumerate(candidates):
            sku = candidate.sku
            selection = QTableWidgetItem()
            selection.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            selection.setCheckState(Qt.CheckState.Checked)
            selection.setData(Qt.ItemDataRole.UserRole, candidate.sku_id)
            table.setItem(row, 0, selection)
            table.setItem(row, 1, QTableWidgetItem(sku.title or sku.sku_code))
            gender_item = QTableWidgetItem(_gender_label(sku.gender_target))
            gender_item.setForeground(QColor(status_color(sku.gender_target)))
            table.setItem(row, 2, gender_item)
            tier_item = QTableWidgetItem(status_label(candidate.market_tier))
            tier_item.setForeground(QColor(status_color(candidate.market_tier)))
            table.setItem(row, 3, tier_item)
            table.setItem(
                row,
                4,
                QTableWidgetItem(f"₩{sku.base_list_price_krw:,}"),
            )
            table.setItem(row, 5, QTableWidgetItem(f"{candidate.age_days}일"))
            scheduled_text = ""
            if candidate.scheduled_for_kst:
                scheduled_text = datetime.fromisoformat(
                    candidate.scheduled_for_kst
                ).strftime("%m-%d %H:%M")
            table.setItem(row, 6, QTableWidgetItem(scheduled_text))
            price_input = QSpinBox()
            minimum, maximum = _band_disposal_price_range(sku.gender_target)
            price_input.setRange(minimum, maximum)
            price_input.setSingleStep(1_000)
            price_input.setSuffix("원")
            price_input.setValue(candidate.starting_price_krw)
            table.setCellWidget(row, 7, price_input)
            table.setItem(row, 8, QTableWidgetItem(candidate.reason))
        self.band_recommendation_summary.setText(
            f"처분 풀 {eligible_pool_count}벌 중 {len(candidates)}벌 추천"
        )
        self.approve_band_reservations_button.setEnabled(
            bool(candidates)
            and self._approve_band_disposal_command is not None
            and self._active_task is None
        )

    def approve_selected_band_reservations(self) -> None:
        command = self._approve_band_disposal_command
        if command is None:
            self.status_message.emit("밴드 예약 승인 서비스가 연결되지 않았습니다.")
            return
        selected_prices: dict[str, int] = {}
        for row in range(self.band_recommendation_table.rowCount()):
            selection = self.band_recommendation_table.item(row, 0)
            if selection is None or selection.checkState() != Qt.CheckState.Checked:
                continue
            sku_id = str(selection.data(Qt.ItemDataRole.UserRole) or "")
            price_input = self.band_recommendation_table.cellWidget(row, 7)
            if sku_id and isinstance(price_input, QSpinBox):
                selected_prices[sku_id] = price_input.value()
        if not selected_prices:
            self.status_message.emit("예약 승인할 상품을 하나 이상 선택해 주세요.")
            return
        self._start_task(
            f"선택 상품 {len(selected_prices)}벌 밴드 예약 큐 등록 중...",
            lambda report: _invoke_with_progress(
                command,
                report,
                selected_prices,
                progress_label="밴드 예약 중...",
            ),
            self._finish_band_approval,
            popup=False,
            progress_label="밴드 예약 중...",
        )

    def _finish_band_approval(self, result: object) -> None:
        if not isinstance(result, Mapping):
            self.status_message.emit(f"밴드 예약 큐 결과를 확인할 수 없습니다: {result}")
            return
        queued = result.get("queued_count", 0)
        skipped = result.get("skipped_count", 0)
        failed = result.get("failed_count", 0)
        failure_rows = result.get("failed", [])
        scheduled = str(result.get("scheduled_for_kst") or "예약 일시 미제공")
        self._update_band_schedule_label()
        try:
            self._render_band_recommendations(BandDisposalSelector(self._skus.db).recommend())
        except Exception as exc:
            self.status_message.emit(
                f"밴드 처분 추천 갱신 실패: {type(exc).__name__}: {exc}"
            )
        self.status_message.emit(
            f"밴드 처분 예약 승인 완료 · 예약 {queued}건 · 실패 {failed}건 · 건너뜀 {skipped}건"
        )
        failure_detail = ""
        if isinstance(failure_rows, list) and failure_rows:
            first = failure_rows[0]
            if isinstance(first, Mapping):
                failure_detail = (
                    f"\n\n첫 실패: {first.get('sku_id', '')} · {first.get('error', '')}"
                )
        dialog = QMessageBox(self)
        dialog.setWindowTitle("밴드 처분 예약 승인 결과")
        dialog.setText(
            f"예약 기준: {scheduled}\n예약 완료: {queued}건\n실패: {failed}건\n"
            f"건너뜀: {skipped}건{failure_detail}"
        )
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
        dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._band_result_dialog = dialog
        dialog.open()

    def refresh_pending_count(self) -> None:
        self._update_toolbar_counts()
        self.pending_count_changed.emit(self._proposals.pending_count())

    def _update_toolbar_counts(self, enabled: bool | None = None) -> None:
        idle = self._active_task is None if enabled is None else enabled
        counts = self._proposals.status_counts()
        pending = counts["PENDING"]
        approved = counts["APPROVED"]
        applied = counts["APPLIED"]
        rejected = counts["REJECTED"]
        impact_suffix = ""
        if applied > 0:
            try:
                impact = OptimizationImpactTracker(self._skus.db).summarize()
                impact_suffix = (
                    f"  |  📊 7일 성과: 판매 {impact.sold_count:,}건"
                    f"({impact.conversion_rate_pct:.0f}%) · "
                    f"반응상승 {impact.improved_count:,}건"
                )
            except Exception:
                impact_suffix = ""
        self.status_kpi_label.setText(
            f"대기 {pending:,}건 · 승인 {approved:,}건 · "
            f"반영완료 {applied:,}건 · 반려 {rejected:,}건{impact_suffix}"
        )
        self.approve_all_button.setToolTip(f"대기중 {pending:,}건을 한 번에 승인합니다.")
        self.approve_all_button.setEnabled(
            idle and pending > 0 and self._approve_all_command is not None
        )
        self.apply_approved_button.setText(
            f"🚀 승인 건 번개 반영 ({approved:,})"
        )
        self.apply_approved_button.setEnabled(
            idle and approved > 0 and self._apply_approved_command is not None
        )
        self.clear_status_button.setEnabled(idle and self.proposal_list.count() > 0)
        self._update_batch_selection_controls(idle)

    @property
    def optimization_approved_count(self) -> int:
        return self._proposals.approved_count()

    def _proposal_item(self, entry: OptimizationProposal) -> QListWidgetItem:
        current = entry.current_payload
        proposed = entry.proposed_payload
        metrics = current.get("metrics", {})
        metrics = metrics if isinstance(metrics, Mapping) else {}
        title = str(current.get("title") or entry.sku_id)
        days = metrics.get("age_days", "?")
        views = metrics.get("views", "?")
        likes = metrics.get("likes")
        likes_text = str(likes) if isinstance(likes, int) else "미제공"
        old_price = _non_negative_int(current.get("base_list_price_krw"))
        new_price = _non_negative_int(proposed.get("base_list_price_krw"))
        price_text = (
            f" · {old_price:,}원 → {new_price:,}원"
            if old_price is not None
            and new_price is not None
            and old_price != new_price
            else ""
        )
        label = _DIAGNOSIS_LABELS.get(entry.diagnosis_code, entry.diagnosis_code)
        pct_text = ""
        if old_price and new_price is not None and old_price != new_price:
            pct_text = f" ({(new_price - old_price) / old_price * 100:+.0f}%)"
        item = QListWidgetItem(
            f"{title}\n{label} · {_STATUS_LABELS[entry.status]}\n"
            f"등록 {days}일 · 조회 {views} · 찜 {likes_text}{price_text}{pct_text}"
        )
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
        item.setData(Qt.ItemDataRole.UserRole, entry.proposal_id)
        return item

    def _filtered_sorted_entries(
        self, entries: list[OptimizationProposal]
    ) -> list[OptimizationProposal]:
        diag_code = self.diagnosis_filter.currentData()
        query = self.search_input.text().strip().lower()
        filtered: list[OptimizationProposal] = []
        for entry in entries:
            if diag_code and entry.diagnosis_code != diag_code:
                continue
            if query:
                cur = entry.current_payload
                haystack = " ".join(
                    str(v or "")
                    for v in (cur.get("title"), cur.get("brand"), entry.sku_id, entry.reason_text)
                ).lower()
                if query not in haystack:
                    continue
            filtered.append(entry)

        sort_key = str(self.sort_combo.currentData() or "AGE_DESC")

        def _age(e: OptimizationProposal) -> int:
            m = e.current_payload.get("metrics")
            return int(m.get("age_days") or 0) if isinstance(m, Mapping) else 0

        def _views(e: OptimizationProposal) -> int:
            m = e.current_payload.get("metrics")
            return int(m.get("views") or 0) if isinstance(m, Mapping) else 0

        def _discount_pct(e: OptimizationProposal) -> float:
            old_p = _non_negative_int(e.current_payload.get("base_list_price_krw")) or 0
            new_p = _non_negative_int(e.proposed_payload.get("base_list_price_krw"))
            if old_p <= 0 or new_p is None:
                return 0.0
            return (old_p - new_p) / old_p

        if sort_key == "AGE_DESC":
            filtered.sort(key=lambda e: (_age(e), _views(e)), reverse=True)
        elif sort_key == "DISCOUNT_DESC":
            filtered.sort(key=lambda e: (_discount_pct(e), _age(e)), reverse=True)
        elif sort_key == "VIEWS_DESC":
            filtered.sort(key=lambda e: (_views(e), _age(e)), reverse=True)
        return filtered

    def refresh(self, *_args: object) -> None:
        self._initial_load_done = True
        self._refresh_learning_summary()
        status = self.status_filter.currentData()
        entries = self._filtered_sorted_entries(
            self._proposals.list_proposals(cast(str | None, status))
        )
        self._entries = {entry.proposal_id: entry for entry in entries}
        self._syncing_checks = True
        try:
            self.select_all_checkbox.setChecked(False)
            self.proposal_list.clear()
            for entry in entries:
                self.proposal_list.addItem(self._proposal_item(entry))
        finally:
            self._syncing_checks = False
        if not entries:
            self._clear_detail()
        elif self.proposal_list.currentRow() < 0:
            self.proposal_list.setCurrentRow(0)
        self.refresh_pending_count()
        self._set_task_buttons(self._active_task is None)

    def refresh_for_skus(self, sku_ids: object) -> None:
        """Incrementally refresh proposals for only the SKUs an event touched."""
        requested: tuple[str, ...]
        if isinstance(sku_ids, str):
            requested = (sku_ids,)
        elif isinstance(sku_ids, (list, tuple, set, frozenset)):
            requested = tuple(str(sku_id) for sku_id in sku_ids if str(sku_id))
        else:
            return
        if not requested:
            return
        selected_id = self._selected_proposal_id()
        status = cast(str | None, self.status_filter.currentData())
        entries = self._proposals.list_proposals_for_skus(requested, status)
        stale_ids = {
            entry.proposal_id
            for entry in self._entries.values()
            if entry.sku_id in requested
        }
        for proposal_id in stale_ids:
            self._entries.pop(proposal_id, None)
        for row in range(self.proposal_list.count() - 1, -1, -1):
            item = self.proposal_list.item(row)
            if item is not None and str(
                item.data(Qt.ItemDataRole.UserRole)
            ) in stale_ids:
                self.proposal_list.takeItem(row)
        for entry in entries:
            self._entries[entry.proposal_id] = entry
            self.proposal_list.addItem(self._proposal_item(entry))
        if selected_id:
            for row in range(self.proposal_list.count()):
                item = self.proposal_list.item(row)
                if item is not None and str(
                    item.data(Qt.ItemDataRole.UserRole)
                ) == selected_id:
                    self.proposal_list.setCurrentRow(row)
                    break
        if not entries and self.proposal_list.count() == 0:
            self._clear_detail()
        self.refresh_pending_count()
        self._set_task_buttons(self._active_task is None)

    def _refresh_learning_summary(self) -> None:
        metrics = self._sale_outcomes.summary_metrics()
        historical_metrics = self._historical_sales.summary_metrics()
        os_count = int(metrics["total_count"])
        historical_count = int(historical_metrics["total_count"])
        total_count = os_count + historical_count
        if total_count <= 0:
            self.learning_summary_label.setText(
                "📊 판매 학습 누적 0건 (OS 0건 · 과거 이력 0건) · "
                "실거래가를 기록하면 자체학습이 시작됩니다."
            )
            return
        average_days = float(metrics["average_days_to_sell"])
        realization = float(metrics["average_realization_ratio"])
        details = f"OS {os_count}건 · 과거 이력 {historical_count}건"
        historical_average = float(historical_metrics["average_sold_price_krw"])
        historical_price = (
            f" · 과거 평균 실거래가 {historical_average:,.0f}원"
            if historical_count
            else ""
        )
        os_details = (
            f" · OS 평균 판매소요일 {average_days:.1f}일 · "
            f"OS 평균 실현율 {realization * 100:.0f}%"
            if os_count
            else ""
        )
        self.learning_summary_label.setText(
            f"📊 판매 학습 누적 {total_count}건 ({details})"
            f"{historical_price}{os_details}"
        )

    @property
    def optimization_pending_count(self) -> int:
        return self._proposals.pending_count()

    def has_running_task(self) -> bool:
        """Return whether a pricing diagnosis or apply operation is active."""
        return self._active_task is not None

    @pyqtSlot()
    def run_diagnosis(self) -> None:
        command = self._diagnose_command
        if command is None:
            self.status_message.emit("가격·노출 진단 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "전체 번개 상품 진단 중...",
            lambda report: _invoke_with_progress(
                command, report, progress_label="진단 중..."
            ),
            self._finish_diagnosis,
            progress_label="진단 중...",
            channel_scope=None,
        )

    @pyqtSlot()
    def run_forced_diagnosis(self) -> None:
        command = self._forced_diagnose_command
        if command is None:
            self.status_message.emit("강제 가격·노출 진단 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "수정일 쿨다운을 무시하고 전체 번개 상품 강제 진단 중...",
            lambda report: _invoke_with_progress(
                command, report, progress_label="강제 진단 중..."
            ),
            self._finish_forced_diagnosis,
            progress_label="강제 진단 중...",
            channel_scope=None,
        )

    def _finish_forced_diagnosis(self, result: object) -> None:
        count = len(result) if isinstance(result, (list, tuple)) else 0
        self.refresh()
        self.status_message.emit(f"강제 상품 진단 완료 · 신규/갱신 제안 {count}건")

    def _finish_diagnosis(self, result: object) -> None:
        count = len(result) if isinstance(result, (list, tuple)) else 0
        self.refresh()
        self.status_message.emit(f"상품 진단 완료 · 신규/갱신 제안 {count}건")

    def _select_proposal(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None:
            self._clear_detail()
            return
        proposal_id = str(current.data(Qt.ItemDataRole.UserRole))
        proposal = self._entries.get(proposal_id)
        if proposal is None:
            self._clear_detail()
            return
        sku = self._skus.get_sku(proposal.sku_id)
        sku_evidence = sku.attributes.get("bunjang_price_evidence") if sku else None
        self.price_evidence_button.setEnabled(isinstance(sku_evidence, Mapping))
        current_payload = proposal.current_payload
        proposed = proposal.proposed_payload
        metrics = current_payload.get("metrics", {})
        metrics = metrics if isinstance(metrics, Mapping) else {}
        title = str(current_payload.get("title") or proposal.sku_id)
        tier = _TIER_LABELS.get(
            str(metrics.get("market_tier") or ""), str(metrics.get("market_tier") or "미분류")
        )
        season = _SEASON_LABELS.get(
            str(metrics.get("season_status") or ""), str(metrics.get("season_status") or "미확인")
        )
        self.detail_title.setText(
            f"{title} · {_DIAGNOSIS_LABELS.get(proposal.diagnosis_code, proposal.diagnosis_code)}"
        )
        self.reason_label.setText(proposal.reason_text)
        likes = metrics.get("likes")
        likes_text = f"{likes}회" if isinstance(likes, int) else "미제공"
        ctr_val = metrics.get("like_rate_pct")
        ctr_str = f" · 찜전환 {ctr_val:.1f}%" if isinstance(ctr_val, (int, float)) else ""
        wh_sig = metrics.get("warehouse_signal")
        wh_str = ""
        if isinstance(wh_sig, Mapping) and wh_sig.get("market_median_krw"):
            wh_med = int(wh_sig["market_median_krw"])
            wh_cnt = int(wh_sig.get("sample_count") or 0)
            wh_sold = int(wh_sig.get("sold_count") or 0)
            wh_str = f" · 시세DB {wh_cnt}건(판매 {wh_sold}건) 중앙값 ₩{wh_med:,}"
        self.metrics_label.setText(
            f"{tier} · {season} · 등록 {metrics.get('age_days', '?')}일 · "
            f"조회 {metrics.get('views', '?')}회 · 찜 {likes_text}{ctr_str}{wh_str}"
        )
        if proposal.status == "APPLIED":
            impact = OptimizationImpactTracker(self._skus.db).evaluate_proposal(proposal, sku)
            v_sign = "+" if impact.delta_views >= 0 else ""
            l_sign = "+" if impact.delta_likes >= 0 else ""
            self.impact_banner_label.setText(
                f"<b>📊 적용 전후 성과 추적 (Before → After)</b> · "
                f"<span style='color:#38BDF8;font-weight:700;'>{impact.verdict_label()}</span><br>"
                f"적용 {impact.days_since_applied}일 경과 · "
                f"조회 {impact.views_before} → <b>{impact.views_after}</b> "
                f"({v_sign}{impact.delta_views}회, 일평균 {impact.daily_views_before:.1f} → "
                f"{impact.daily_views_after:.1f}) · "
                f"찜 {impact.likes_before} → <b>{impact.likes_after}</b> "
                f"({l_sign}{impact.delta_likes}회)"
            )
            self.impact_banner_label.setVisible(True)
        else:
            self.impact_banner_label.setVisible(False)
        current_price = current_payload.get("base_list_price_krw")
        proposed_price = proposed.get("base_list_price_krw", current_price)
        current_title = current_payload.get("title", "")
        proposed_title = proposed.get("title", current_title)
        current_description = current_payload.get("description", "")
        proposed_description = proposed.get("description", current_description)
        self.comparison_label.setTextFormat(Qt.TextFormat.RichText)
        self.comparison_label.setText(
            self._format_structured_diff(
                current_price=current_price,
                proposed_price=proposed_price,
                current_title=str(current_title or ""),
                proposed_title=str(proposed_title or ""),
                current_tags=_format_tags(current_payload.get("hashtags")),
                proposed_tags=_format_tags(
                    proposed.get("hashtags", current_payload.get("hashtags"))
                ),
                current_desc=str(current_description or ""),
                proposed_desc=str(proposed_description or ""),
            )
        )
        self.price_input.setValue(
            _non_negative_int(
                proposed.get(
                    "base_list_price_krw", current_payload.get("base_list_price_krw")
                )
            )
            or 0
        )
        self.title_input.setText(
            str(proposed.get("title", current_payload.get("title", "")) or "")
        )
        self.tags_input.setText(
            _format_tags(proposed.get("hashtags", current_payload.get("hashtags")))
        )
        self.description_input.setPlainText(
            str(proposed.get("description", current_payload.get("description", "")) or "")
        )
        idle = self._active_task is None
        pending = proposal.status == "PENDING" and idle
        self.approve_button.setEnabled(pending and self._approve_command is not None)
        self.ai_rewrite_button.setEnabled(pending and self._ai_rewrite_command is not None)
        self.apply_now_button.setEnabled(pending and self._approve_command is not None)
        self.reject_button.setEnabled(pending and self._reject_command is not None)
        self.delete_button.setEnabled(idle)
        for widget in (
            self.price_input,
            self.title_input,
            self.tags_input,
            self.description_input,
            *self._price_nudge_buttons,
        ):
            widget.setEnabled(pending)

    @staticmethod
    def _format_structured_diff(
        *,
        current_price: object,
        proposed_price: object,
        current_title: str,
        proposed_title: str,
        current_tags: str,
        proposed_tags: str,
        current_desc: str,
        proposed_desc: str,
    ) -> str:
        """Render a clear side-by-side/stacked diff highlighting only changed fields."""
        blocks: list[str] = []
        if current_price != proposed_price:
            cur_i = _non_negative_int(current_price) or 0
            new_i = _non_negative_int(proposed_price) or 0
            delta = new_i - cur_i
            pct = f" ({delta / cur_i * 100:+.1f}%)" if cur_i > 0 else ""
            blocks.append(
                f"<div><b style='color:#34D399'>💰 가격 변경</b><br>"
                f"<span style='color:#94A3B8'>[기존] {_money(current_price)}</span> &nbsp;→&nbsp; "
                f"<b style='color:#F8FAFC'>[제안] {_money(proposed_price)}</b>"
                f"<span style='color:#FBBF24'>{pct}</span></div>"
            )
        if current_title.strip() != proposed_title.strip():
            blocks.append(
                f"<div style='margin-top:6px'><b style='color:#60A5FA'>🏷 제목 변경</b><br>"
                f"<span style='color:#94A3B8'>[기존] {html.escape(current_title)}</span><br>"
                f"<b style='color:#F8FAFC'>[제안] {html.escape(proposed_title)}</b></div>"
            )
        if current_tags.strip() != proposed_tags.strip():
            blocks.append(
                f"<div style='margin-top:6px'><b style='color:#A78BFA'># 태그 변경</b><br>"
                f"<span style='color:#94A3B8'>[기존] {html.escape(current_tags)}</span><br>"
                f"<b style='color:#F8FAFC'>[제안] {html.escape(proposed_tags)}</b></div>"
            )
        if current_desc.strip() != proposed_desc.strip():
            added_preview = proposed_desc.splitlines()[0].strip() if proposed_desc.strip() else ""
            if current_desc.strip() and proposed_desc.strip().endswith(current_desc.strip()):
                prefix = proposed_desc.strip()[: -len(current_desc.strip())].strip()
                added_preview = prefix.splitlines()[0] if prefix else added_preview
            blocks.append(
                f"<div style='margin-top:6px'><b style='color:#FBBF24'>📝 본문 보강</b><br>"
                f"<span style='color:#94A3B8'>[기존] 본문 {len(current_desc):,}자 유지</span><br>"
                f"<b style='color:#F8FAFC'>[추가] {html.escape(added_preview[:140])}</b></div>"
            )
        if not blocks:
            return "<span style='color:#94A3B8'>기존 상품 정보와 제안 값이 동일합니다.</span>"
        return "".join(blocks)

    def _clear_detail(self) -> None:
        self.detail_title.setText("제안을 선택하세요")
        self.reason_label.setText("진단 사유가 여기에 표시됩니다.")
        self.metrics_label.clear()
        self.comparison_label.clear()
        self.price_input.setValue(0)
        self.title_input.clear()
        self.tags_input.clear()
        self.description_input.clear()
        self.price_evidence_button.setEnabled(False)
        self.ai_rewrite_button.setEnabled(False)
        self.impact_banner_label.setVisible(False)
        for button in (
            self.approve_button,
            self.apply_now_button,
            self.reject_button,
            self.delete_button,
            *self._price_nudge_buttons,
        ):
            button.setEnabled(False)

    def show_price_evidence(self) -> None:
        proposal_id = self._selected_proposal_id()
        proposal = self._entries.get(proposal_id)
        if proposal is None:
            return
        sku = self._skus.get_sku(proposal.sku_id)
        evidence = sku.attributes.get("bunjang_price_evidence") if sku else None
        if not isinstance(evidence, Mapping):
            return
        dialog = PriceEvidenceDialog(evidence, self)
        self._price_evidence_dialog = dialog
        dialog.exec()

    def _edited_payload(self) -> dict[str, object]:
        return {
            "base_list_price_krw": self.price_input.value(),
            "title": self.title_input.text().strip(),
            "hashtags": [
                tag.strip().removeprefix("#")
                for tag in self.tags_input.text().split(",")
                if tag.strip()
            ],
            "description": self.description_input.toPlainText(),
        }

    def _selected_proposal_id(self) -> str:
        item = self.proposal_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else ""

    def rewrite_selected_with_ai(self) -> None:
        proposal_id = self._selected_proposal_id()
        proposal = self._entries.get(proposal_id) if proposal_id else None
        command = self._ai_rewrite_command
        if proposal is None or proposal.status != "PENDING" or command is None:
            return
        self._start_task(
            "AI 문구·제목·태그 리라이팅 중...",
            lambda _report: command(proposal.proposal_id),
            self._finish_ai_rewrite,
            popup=False,
            progress_label="AI 리라이팅 중...",
            channel_scope=None,
        )

    def _finish_ai_rewrite(self, result: object) -> None:
        if not isinstance(result, Mapping):
            self.status_message.emit(f"AI 리라이팅 결과를 확인할 수 없습니다: {result}")
            return
        updated = result.get("proposal")
        summary = str(result.get("summary") or "AI 리라이팅 완료")
        target_id = updated.proposal_id if isinstance(updated, OptimizationProposal) else None
        self.refresh()
        if target_id:
            for row in range(self.proposal_list.count()):
                item = self.proposal_list.item(row)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == target_id:
                    self.proposal_list.setCurrentRow(row)
                    break
        self.status_message.emit(f"✨ {summary}")

    def approve_selected(self) -> None:
        self._approve_selected(apply_immediately=False)

    def apply_selected_now(self) -> None:
        self._approve_selected(apply_immediately=True)

    def _approve_selected(self, *, apply_immediately: bool) -> None:
        command = self._approve_command
        proposal_id = self._selected_proposal_id()
        if command is None or not proposal_id:
            return
        payload = self._edited_payload()
        self._start_task(
            "제안 원장 저장 및 번개 반영 중..." if apply_immediately else "제안 승인 저장 중...",
            lambda report: _invoke_with_progress(
                command,
                report,
                proposal_id,
                payload,
                apply_immediately=apply_immediately,
                progress_label=("번개 반영 중..." if apply_immediately else "승인 중..."),
            ),
            lambda result: self._finish_approval(result, apply_immediately),
            progress_label=("번개 반영 중..." if apply_immediately else "승인 중..."),
        )

    def _finish_approval(self, result: object, apply_immediately: bool) -> None:
        self.refresh()
        sku_ids: object = ()
        if isinstance(result, Mapping):
            sku_ids = result.get("changed_sku_ids") or result.get("sku_id") or ()
        self.proposals_changed.emit(sku_ids)
        if apply_immediately and isinstance(result, Mapping) and result.get("applied") is True:
            self.status_message.emit("제안 승인 및 번개 반영을 완료했습니다.")
        elif apply_immediately:
            detail = result.get("apply_result") if isinstance(result, Mapping) else None
            self.status_message.emit(f"제안은 승인됐지만 번개 반영이 완료되지 않았습니다: {detail}")
        else:
            self.status_message.emit("제안을 승인하고 원장에 저장했습니다.")

    def reject_selected(self) -> None:
        command = self._reject_command
        proposal_id = self._selected_proposal_id()
        if command is None or not proposal_id:
            return
        entry = self._entries.get(proposal_id)
        sku_ids = (entry.sku_id,) if entry is not None else ()
        try:
            command(proposal_id, "작업실에서 운영자 반려")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        self.refresh()
        self.proposals_changed.emit(sku_ids)
        self.status_message.emit(
            "제안을 반려했습니다 · 동일 진단은 14일간 재제안하지 않습니다."
        )

    def approve_all_pending(self) -> None:
        """Approve every PENDING proposal after one confirmation click."""
        command = self._approve_all_command
        if command is None:
            self.status_message.emit("전체 승인 서비스가 연결되지 않았습니다.")
            return
        pending = self._proposals.pending_count()
        if pending <= 0:
            self.status_message.emit("승인할 대기 건이 없습니다.")
            return
        answer = QMessageBox.question(
            self,
            "대기 건 전체 승인",
            f"{pending:,}건을 모두 원장에 승인 반영할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_task(
            f"대기 {pending:,}건 일괄 승인 중...",
            lambda report: _invoke_with_progress(
                command, report, progress_label="승인 중..."
            ),
            self._finish_bulk_approval,
            progress_label="승인 중...",
        )

    def _finish_bulk_approval(self, result: object) -> None:
        self.refresh()
        if isinstance(result, Mapping):
            approved = int(result.get("approved_count", 0) or 0)
            failed = int(result.get("failed_count", 0) or 0)
            self.status_message.emit(
                "대기 건 일괄 승인 완료 · "
                f"승인 {approved:,}건 · 실패 {failed:,}건 · "
                "이제 '승인 건 번개 일괄 반영'을 눌러 주세요."
            )
            self.proposals_changed.emit(result.get("approved_sku_ids", ()))
        else:
            self.status_message.emit("대기 건 일괄 승인을 완료했습니다.")

    def apply_approved(self) -> None:
        command = self._apply_approved_command
        if command is None:
            self.status_message.emit("번개 수정 반영 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "승인한 번개 수정 반영 중...",
            lambda report: _invoke_with_progress(
                command, report, progress_label="번개 반영 중..."
            ),
            self._finish_batch_apply,
            progress_label="번개 반영 중...",
        )

    def _finish_batch_apply(self, result: object) -> None:
        self.refresh()
        if isinstance(result, Mapping):
            self.proposals_changed.emit(result.get("applied_sku_ids", ()))
            self.status_message.emit(
                "승인 제안 반영 완료 · "
                f"적용 {result.get('applied_count', 0)}건 · "
                f"확인 필요 {result.get('failed_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건"
            )

    def _nudge_price(self, delta: int) -> None:
        current = self.price_input.value()
        self.price_input.setValue(max(5_000, current + delta))

    def _checked_proposal_ids(self) -> list[str]:
        checked: list[str] = []
        for row in range(self.proposal_list.count()):
            item = self.proposal_list.item(row)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                pid = str(item.data(Qt.ItemDataRole.UserRole) or "")
                if pid:
                    checked.append(pid)
        return checked

    def _toggle_select_all(self, state: int) -> None:
        if self._syncing_checks:
            return
        target = (
            Qt.CheckState.Checked
            if state == Qt.CheckState.Checked.value
            else Qt.CheckState.Unchecked
        )
        self._syncing_checks = True
        try:
            for row in range(self.proposal_list.count()):
                item = self.proposal_list.item(row)
                if item is not None:
                    item.setCheckState(target)
        finally:
            self._syncing_checks = False
        self._update_batch_selection_controls(self._active_task is None)

    def _on_proposal_item_changed(self, _item: QListWidgetItem) -> None:
        if self._syncing_checks:
            return
        self._update_batch_selection_controls(self._active_task is None)

    def _update_batch_selection_controls(self, idle: bool) -> None:
        total = self.proposal_list.count()
        checked_ids = self._checked_proposal_ids()
        checked_count = len(checked_ids)
        pending_checked = sum(
            1
            for pid in checked_ids
            if (entry := self._entries.get(pid)) is not None and entry.status == "PENDING"
        )
        self.selection_count_label.setText(f"선택 {checked_count:,}건 / 표시 {total:,}건")
        self.approve_checked_button.setText(f"✅ 선택 승인 ({pending_checked:,})")
        self.approve_checked_button.setEnabled(
            idle and pending_checked > 0 and self._approve_command is not None
        )
        self.apply_checked_now_button.setText(f"🚀 선택 즉시 반영 ({pending_checked:,})")
        self.apply_checked_now_button.setEnabled(
            idle and pending_checked > 0 and self._approve_command is not None
        )
        self.reject_checked_button.setText(f"❌ 선택 반려 ({pending_checked:,})")
        self.reject_checked_button.setEnabled(
            idle and pending_checked > 0 and self._reject_command is not None
        )
        self.delete_checked_button.setText(f"🗑 선택 삭제 ({checked_count:,})")
        self.delete_checked_button.setEnabled(idle and checked_count > 0)

    def approve_checked_proposals(self) -> None:
        self._run_checked_approval(apply_immediately=False)

    def apply_checked_proposals_now(self) -> None:
        self._run_checked_approval(apply_immediately=True)

    def _run_checked_approval(self, *, apply_immediately: bool) -> None:
        command = self._approve_command
        if command is None:
            return
        targets = [
            pid
            for pid in self._checked_proposal_ids()
            if (entry := self._entries.get(pid)) is not None and entry.status == "PENDING"
        ]
        if not targets:
            self.status_message.emit("승인할 대기 상태 제안을 먼저 체크해 주세요.")
            return
        entries_snapshot = {pid: self._entries[pid] for pid in targets if pid in self._entries}

        def _op(report: ProgressReporter) -> dict[str, object]:
            approved = 0
            failed = 0
            sku_ids: list[str] = []
            for idx, pid in enumerate(targets, start=1):
                entry = entries_snapshot[pid]
                title = str(entry.current_payload.get("title") or "상품")[:20]
                report(idx, len(targets), title)
                try:
                    command(
                        pid,
                        dict(entry.proposed_payload),
                        apply_immediately=apply_immediately,
                    )
                    approved += 1
                    sku_ids.append(entry.sku_id)
                except Exception:
                    failed += 1
            return {
                "approved_count": approved,
                "failed_count": failed,
                "approved_sku_ids": sku_ids,
                "applied": apply_immediately,
            }

        label = (
            f"선택 {len(targets):,}건 승인 및 번개 즉시 반영 중..."
            if apply_immediately
            else f"선택 {len(targets):,}건 원장 승인 중..."
        )
        self._start_task(
            label,
            _op,
            self._finish_bulk_approval,
            progress_label="번개 반영 중..." if apply_immediately else "선택 승인 중...",
            channel_scope="bunjang" if apply_immediately else None,
        )

    def reject_checked_proposals(self) -> None:
        command = self._reject_command
        if command is None:
            return
        targets = [
            pid
            for pid in self._checked_proposal_ids()
            if (entry := self._entries.get(pid)) is not None and entry.status == "PENDING"
        ]
        if not targets:
            return
        sku_ids: list[str] = []
        rejected = 0
        for pid in targets:
            entry = self._entries.get(pid)
            try:
                command(pid, "선택 일괄 반려")
                rejected += 1
                if entry is not None:
                    sku_ids.append(entry.sku_id)
            except Exception:
                pass
        self.refresh()
        self.proposals_changed.emit(tuple(sku_ids))
        self.status_message.emit(
            f"선택 {rejected:,}건을 반려했습니다 · 동일 진단은 14일간 재제안하지 않습니다."
        )

    def delete_selected_proposal(self) -> None:
        proposal_id = self._selected_proposal_id()
        if not proposal_id:
            return
        entry = self._entries.get(proposal_id)
        deleted = self._proposals.delete_proposals((proposal_id,))
        self.refresh()
        if entry is not None:
            self.proposals_changed.emit((entry.sku_id,))
        self.status_message.emit(f"선택한 제안 {deleted:,}건을 삭제했습니다.")

    def delete_checked_proposals(self) -> None:
        targets = self._checked_proposal_ids()
        if not targets:
            return
        answer = QMessageBox.question(
            self,
            "선택 제안 삭제",
            f"체크한 제안 {len(targets):,}건을 목록에서 영구 삭제할까요?\n"
            "(상품 원장이나 번개장터 리스팅에는 영향을 주지 않습니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        sku_ids = tuple(
            self._entries[pid].sku_id for pid in targets if pid in self._entries
        )
        deleted = self._proposals.delete_proposals(targets)
        self.refresh()
        self.proposals_changed.emit(sku_ids)
        self.status_message.emit(f"체크한 제안 {deleted:,}건을 삭제했습니다.")

    def clear_current_status_proposals(self) -> None:
        status = cast(str | None, self.status_filter.currentData())
        status_text = self.status_filter.currentText()
        count = self.proposal_list.count()
        if count <= 0:
            return
        answer = QMessageBox.question(
            self,
            "현재 상태 제안 비우기",
            f"'{status_text}' 상태의 제안 {count:,}건을 모두 삭제할까요?\n"
            "(상품 원장이나 번개장터 리스팅에는 영향을 주지 않습니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        deleted = self._proposals.clear_proposals(status)
        self.refresh()
        self.proposals_changed.emit(())
        self.status_message.emit(f"'{status_text}' 제안 {deleted:,}건을 비웠습니다.")

    def _start_task(
        self,
        label: str,
        operation: ProgressOperation,
        handler: ResultHandler,
        *,
        popup: bool = True,
        progress_label: str | None = None,
        channel_scope: str | None = "bunjang",
    ) -> None:
        if self._active_task is not None:
            return
        self.status_message.emit(label)
        self._set_task_buttons(False)
        self._task_label = label
        self._task_has_popup = popup
        for label_widget, progress_bar in self._progress_widgets:
            progress_bar.setVisible(True)
            apply_progress_state(
                progress_bar,
                0,
                0,
                progress_label or label,
                status_label=label_widget,
                indeterminate=True,
            )
        task = _OptimizationTask(
            operation,
            self,
            progress_label or label,
            session_coordinator=self._session_coordinator,
            channel_scope=channel_scope,
        )
        self._active_task = task
        self._task_handler = handler
        task.progress_updated.connect(self._update_progress)
        task.completed.connect(self._finish_task)
        task.finished.connect(task.deleteLater)
        task.start()

    @pyqtSlot(bool, object)
    def _finish_task(self, succeeded: bool, result: object) -> None:
        self.task_finished.emit()
        task = self._active_task
        self._active_task = None
        self._set_task_buttons(True)
        if task is not None:
            task.deleteLater()
        handler = self._task_handler
        self._task_handler = None
        if not succeeded:
            message = str(result)
            for progress_label, progress_bar in self._progress_widgets:
                progress_label.setText(f"작업 실패: {message}")
                progress_bar.setRange(0, 100)
                progress_bar.setValue(0)
            self.status_message.emit(message)
            return
        if handler is not None:
            try:
                handler(result)
            except Exception as exc:
                self.status_message.emit(f"{type(exc).__name__}: {exc}")
        summary = _completion_summary(self._task_label, result)
        for progress_label, progress_bar in self._progress_widgets:
            progress_label.setText(summary)
            progress_bar.setRange(0, 100)
            progress_bar.setValue(100)
        if self._task_has_popup:
            dialog = QMessageBox(
                QMessageBox.Icon.Information,
                self._task_label,
                summary,
                parent=self,
            )
            dialog.setStandardButtons(QMessageBox.StandardButton.Ok)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            self._result_dialog = dialog
            dialog.open()

    @pyqtSlot(int, int, str)
    def _update_progress(self, current: int, total: int, label: str) -> None:
        self.task_progress.emit(current, total, label)
        for progress_label, progress_bar in self._progress_widgets:
            apply_progress_state(
                progress_bar,
                current,
                total,
                label,
                status_label=progress_label,
            )

    def _set_task_buttons(self, enabled: bool) -> None:
        self.diagnose_button.setEnabled(enabled and self._diagnose_command is not None)
        self.force_diagnose_button.setEnabled(
            enabled and self._forced_diagnose_command is not None
        )
        self._update_toolbar_counts(enabled)
        self.generate_band_recommendations_button.setEnabled(enabled)
        self.approve_band_reservations_button.setEnabled(
            enabled
            and self._approve_band_disposal_command is not None
            and self.band_recommendation_table.rowCount() > 0
        )
        if not enabled:
            self.approve_button.setEnabled(False)
            self.apply_now_button.setEnabled(False)
            self.reject_button.setEnabled(False)
            self.delete_button.setEnabled(False)


def _invoke_with_progress(
    command: Callable[..., object],
    report: ProgressReporter,
    *args: object,
    progress_label: str,
    **kwargs: object,
) -> object:
    """Pass a progress callback when supported, retaining simple injected test commands."""
    try:
        parameters = signature(command).parameters.values()
        supports_progress = any(
            parameter.name == "progress_callback"
            or parameter.kind is Parameter.VAR_KEYWORD
            for parameter in parameters
        )
    except (TypeError, ValueError):
        supports_progress = False
    if supports_progress:
        def _forward_progress(current: int, total: int, detail: str = "") -> None:
            clean_detail = str(detail or "").strip()
            if clean_detail and clean_detail != progress_label:
                combined = f"{progress_label} · {clean_detail}"
            else:
                combined = progress_label
            report(current, total, combined)

        kwargs["progress_callback"] = _forward_progress
        return command(*args, **kwargs)
    report(0, 0, progress_label)
    result = command(*args, **kwargs)
    report(1, 1, progress_label)
    return result


def _completion_summary(label: str, result: object) -> str:
    if isinstance(result, (list, tuple)):
        operation = "강제 진단" if "강제" in label else "상품 진단"
        return f"{operation} 완료 · 신규/갱신 제안 {len(result)}건"
    if isinstance(result, Mapping):
        if "queued_count" in result:
            return (
                f"밴드 예약 완료 · 큐 등록 {result.get('queued_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건"
            )
        if "approved_count" in result:
            return (
                f"대기 건 승인 완료 · 승인 {result.get('approved_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건"
            )
        if "applied_count" in result:
            return (
                f"번개 반영 완료 · 적용 {result.get('applied_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건"
            )
        if result.get("applied") is True:
            return "제안 승인 및 번개 반영 완료"
        if "proposal" in result:
            return "제안 승인 완료"
    return f"{label.rstrip('. ')} 완료"


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _money(value: object) -> str:
    amount = _non_negative_int(value)
    return f"{amount:,}원" if amount is not None else "-"


def _format_tags(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return ""


def _band_disposal_price_range(gender_target: GenderTarget) -> tuple[int, int]:
    if gender_target in {GenderTarget.WOMEN, GenderTarget.KIDS}:
        return 3_000, 7_000
    return 7_000, 10_000


def _gender_label(gender_target: GenderTarget) -> str:
    return {
        GenderTarget.MEN: "남성",
        GenderTarget.WOMEN: "여성",
        GenderTarget.KIDS: "아동",
        GenderTarget.UNISEX: "공용",
    }[gender_target]


__all__ = ["OptimizationCenter"]

"""Virtualized, searchable Bunjang inventory management matrix."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from PyQt6.QtCore import QModelIndex, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QStackedWidget,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku
from nnos.domain.enums import SkuState
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.hud.theme import DARK_MONOCHROME_QSS
from nnos.hud.views.band_native_inventory_panel import BandNativeInventoryPanel
from nnos.hud.views.inventory_matrix_band_tab import BandSessionTabMixin
from nnos.hud.views.inventory_matrix_models import (
    _SORT_BY_COLUMN,
    InventoryMatrixRow,
    InventorySortProxyModel,
    InventoryTableModel,
    _MatrixTask,
)
from nnos.hud.views.inventory_matrix_reconcile_tab import SoldReconcileTabMixin
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    apply_unified_table_style,
    make_page_header,
    style_progress_bar,
)
from nnos.intelligence.band_channel_recommender import BandChannelRecommender
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    PAGE_SIZE,
    InventoryMatrixFilters,
    InventoryMatrixRepository,
    SortDirection,
)

logger = logging.getLogger(__name__)


class InventoryMatrixView(BandSessionTabMixin, SoldReconcileTabMixin, QWidget):
    """Inventory matrix screen with debounced filters and worker-backed actions."""

    open_integrated_requested = pyqtSignal(str, arguments=())
    open_unified_channel_requested = pyqtSignal(str, arguments=())
    optimization_requested = pyqtSignal(arguments=())
    skus_changed = pyqtSignal(object, arguments=())
    status_message = pyqtSignal(str, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: object | None = None,
        parent: QWidget | None = None,
        *,
        store_profile_id: str = "ninety_nine",
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._db = db
        self._repo = InventoryMatrixRepository(db)
        self._channel_recommender = BandChannelRecommender()
        self._runtime = runtime
        self.store_profile_id = store_profile_id
        self._task: _MatrixTask | None = None
        self._task_action = ""
        self._task_session_context: tuple[str, str] | None = None
        self._reload_pending = False
        self._page = 1
        self._total_rows = 0
        self._bunjang_page = 1
        self._bunjang_total_rows = 0
        self._bunjang_sort_by = "created_at"
        self._bunjang_sort_dir = "DESC"
        self._sort_by = "listed_at"
        self._sort_dir: SortDirection = "DESC"
        self._filter_widgets: dict[str, QComboBox] = {}
        self._filter_labels: dict[str, QLabel] = {}
        self._channel_filter = "ALL"
        self._channel_chip_buttons: dict[str, QPushButton] = {}
        self._damine_only_buttons: list[QPushButton] = []
        self._band_scan_rows: list[dict[str, Any]] = []
        self._band_all_rows: list[dict[str, Any]] = []
        self._band_date_filter = ""
        self._band_status_filter = "POSTED"
        self._band_match_scope = "ALL"
        self._sold_reconcile_all_rows: list[dict[str, Any]] = []
        self._sold_reconcile_status_filter = "SOLD"
        self.bunjang_session_tab: QWidget | None = None
        self.band_session_tab: QWidget | None = None
        self._initial_load_done = not defer_initial_load
        self.setStyleSheet(DARK_MONOCHROME_QSS)
        self._build_ui()
        if not defer_initial_load:
            self.reload()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("상품 통합 관리"))

        self.session_tabs = QTabWidget()
        self.session_tabs.addTab(self._build_all_session_tab(), "📦 전체 통합 관리")
        self.bunjang_session_tab = self._build_bunjang_session_tab()
        self.session_tabs.addTab(self.bunjang_session_tab, "⚡ 번개장터 전용 관리")
        self.band_session_tab = self._build_band_session_tab()
        self.session_tabs.addTab(self.band_session_tab, "🟢 네이버밴드 전용 관리")
        self.sold_reconcile_tab = self._build_sold_reconcile_tab()
        self.session_tabs.addTab(self.sold_reconcile_tab, "💰 판매완료 · 숨김 대조")
        self.session_tabs.currentChanged.connect(self._on_session_tab_changed)
        self.task_finished.connect(self._refresh_band_session_after_task)
        root.addWidget(self.session_tabs, 1)
        self.progress_container = QWidget()
        prog_layout = QVBoxLayout(self.progress_container)
        prog_layout.setContentsMargins(0, 2, 0, 0)
        prog_layout.setSpacing(4)
        self.progress_label = QLabel("")
        self.progress_label.setObjectName("matrixProgressLabel")
        self.progress_label.setStyleSheet("font-weight: 600; font-size: 12px;")
        prog_layout.addWidget(self.progress_label)
        self.progress = style_progress_bar(QProgressBar())
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        prog_layout.addWidget(self.progress)
        self._progress_started_at: float = 0.0
        self._progress_heartbeat_tick: int = 0
        self._progress_base_text: str = ""
        self._progress_heartbeat_timer = QTimer(self)
        self._progress_heartbeat_timer.setInterval(500)
        self._progress_heartbeat_timer.timeout.connect(self._on_progress_heartbeat)
        self._set_progress_active(False)
        root.addWidget(self.progress_container)

    def _take_session_tab(self, widget: QWidget | None) -> QWidget:
        if widget is None:
            raise RuntimeError("분리할 채널 관리 탭이 없습니다.")
        index = self.session_tabs.indexOf(widget)
        if index < 0:
            raise RuntimeError("채널 관리 탭이 이미 분리되었습니다.")
        self.session_tabs.removeTab(index)
        widget.setParent(None)
        return widget

    def take_bunjang_session_tab(self) -> QWidget:
        """Transfer the existing Bunjang listing panel without flashing a top-level window."""
        return self._take_session_tab(self.bunjang_session_tab)

    def take_band_session_tab(self) -> QWidget:
        """Transfer the existing Band sales scanner to its channel hub."""
        return self._take_session_tab(self.band_session_tab)

    def _build_all_session_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(8)

        channel_bar = QHBoxLayout()
        channel_bar.setSpacing(6)
        for code, label in (
            ("ALL", "전체 채널"),
            ("BUNJANG", "⚡ 번개장터"),
            ("BAND", "🟢 네이버밴드"),
            ("UNLINKED", "미등록"),
        ):
            chip = QPushButton(label)
            chip.setCheckable(True)
            chip.setChecked(code == "ALL")
            chip.setProperty("variant", "primary" if code == "ALL" else "subtle")
            chip.clicked.connect(
                lambda _checked=False, target=code: self.set_channel_filter(target)
            )
            self._channel_chip_buttons[code] = chip
            channel_bar.addWidget(chip)
        channel_bar.addStretch(1)
        root.addLayout(channel_bar)

        first_bar = QHBoxLayout()
        self.search = QComboBox()
        self.search.setEditable(True)
        self.search.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.search.setPlaceholderText("상품명 · 브랜드 · PID · 태그 검색")
        search_line = self.search.lineEdit()
        if search_line is None:
            raise RuntimeError("검색창 입력 위젯을 만들지 못했습니다.")
        search_line.setPlaceholderText("상품명 · 브랜드 · PID · 태그 검색")
        self._debounce = QTimer(self)
        self._debounce.setSingleShot(True)
        self._debounce.setInterval(200)
        search_line.textChanged.connect(self._debounce.start)
        self._debounce.timeout.connect(self._filters_changed)
        first_bar.addWidget(self.search, 3)
        self._add_filter(
            first_bar,
            "operating_status",
            "재고 상태",
            ("ACTIVE_ONLY", "VISIBLE", "HIDDEN", "DIRTY", "SOLD", "ALL"),
        )
        root.addLayout(first_bar)

        self._inventory_stack = QStackedWidget()
        self._unified_inventory_page = QWidget()
        unified_layout = QVBoxLayout(self._unified_inventory_page)
        unified_layout.setContentsMargins(0, 0, 0, 0)
        unified_layout.setSpacing(8)

        second_bar = QHBoxLayout()
        clear_button = QPushButton("필터 초기화")
        clear_button.clicked.connect(self.reset_filters)
        second_bar.addWidget(clear_button)
        self.select_all_checkbox = QCheckBox("☑ 전체 선택 / 해제")
        self.select_all_checkbox.setTristate(True)
        self.select_all_checkbox.setToolTip(
            "현재 필터에 보이는 모든 상품을 선택하거나 해제합니다 (Ctrl+A)."
        )
        self.select_all_checkbox.clicked.connect(self._toggle_select_all_visible)
        second_bar.addWidget(self.select_all_checkbox)
        self.clear_selection_button = QPushButton("✖ 선택 해제")
        self.clear_selection_button.setToolTip(
            "모든 페이지에 걸쳐 선택된 상품을 한 번에 해제합니다."
        )
        self.clear_selection_button.setEnabled(False)
        self.clear_selection_button.clicked.connect(self._clear_all_selections)
        second_bar.addWidget(self.clear_selection_button)
        second_bar.addStretch(1)
        self.count_label = QLabel("총 0건 / 선택 0건")
        second_bar.addWidget(self.count_label)
        unified_layout.addLayout(second_bar)

        self.model = InventoryTableModel(self)
        self.proxy = InventorySortProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        apply_unified_table_style(self.table, with_thumbnails=True)
        self.table.setSortingEnabled(False)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableView.SelectionMode.ExtendedSelection)
        vertical_header = self.table.verticalHeader()
        horizontal_header = self.table.horizontalHeader()
        if vertical_header is None or horizontal_header is None:
            raise RuntimeError("재고 테이블 헤더를 만들지 못했습니다.")
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(44)
        horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        horizontal_header.setStretchLastSection(False)
        horizontal_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        horizontal_header.setSectionsClickable(True)
        horizontal_header.setSortIndicatorShown(True)
        horizontal_header.setSortIndicator(14, Qt.SortOrder.DescendingOrder)
        for column, width in {
            0: 36,
            1: 54,
            2: 80,
            4: 82,
            5: 88,
            6: 74,
            7: 82,
            8: 60,
            9: 54,
            10: 74,
            11: 92,
            12: 54,
            13: 70,
            14: 88,
            15: 132,
            16: 62,
        }.items():
            self.table.setColumnWidth(column, width)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.doubleClicked.connect(self._open_integrated_dialog)
        horizontal_header.sectionClicked.connect(self._header_section_clicked)
        self._select_all_shortcut = QShortcut(
            QKeySequence(QKeySequence.StandardKey.SelectAll), self
        )
        self._select_all_shortcut.setContext(
            Qt.ShortcutContext.WidgetWithChildrenShortcut
        )
        self._select_all_shortcut.activated.connect(self._toggle_select_all_visible)
        self.model.dataChanged.connect(self._update_count)
        self.proxy.rowsInserted.connect(self._update_count)
        self.proxy.rowsRemoved.connect(self._update_count)
        unified_layout.addWidget(self.table, 1)

        pagination = QHBoxLayout()
        self.first_page_button = QPushButton("⏮ 처음")
        self.first_page_button.clicked.connect(lambda: self._go_to_page(1))
        self.previous_page_button = QPushButton("◀ 이전")
        self.previous_page_button.clicked.connect(lambda: self._go_to_page(self._page - 1))
        self.page_label = QLabel("0 / 0 페이지 (총 0벌 중 0~0)")
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.next_page_button = QPushButton("다음 ▶")
        self.next_page_button.clicked.connect(lambda: self._go_to_page(self._page + 1))
        self.last_page_button = QPushButton("끝 ⏭")
        self.last_page_button.clicked.connect(lambda: self._go_to_page(self._page_count()))
        for button in (
            self.first_page_button,
            self.previous_page_button,
            self.page_label,
            self.next_page_button,
            self.last_page_button,
        ):
            pagination.addWidget(button, 1 if button is self.page_label else 0)
        unified_layout.addLayout(pagination)

        actions = QHBoxLayout()
        self._action_buttons: list[QPushButton] = []
        self._add_action(actions, "💰 판매 확정", self._run_sale)
        # PR-69: Retired legacy manual maintenance buttons (hidden & excluded from layout).
        self.audit_inventory_button = QPushButton("🩺 전체 가격·메타 검증")
        self.audit_inventory_button.setVisible(False)
        self.three_core_sync_button = QPushButton("🔗 3코어 통합 동기화")
        self.three_core_sync_button.setVisible(False)
        self.repair_metadata_button = QPushButton("🧹 메타 일괄 보정")
        self.repair_metadata_button.setVisible(False)
        self.strip_phrases_button = QPushButton("✂️ 문구 일괄 정리")
        self.strip_phrases_button.setVisible(False)
        self.ai_reanalyze_button = QPushButton("✨ 선택 AI 재분석")
        self.ai_reanalyze_button.setToolTip(
            "선택한 상품의 사진과 정보를 AI로 다시 분석해 메타데이터와 시세를 보강합니다."
        )
        self.ai_reanalyze_button.clicked.connect(
            lambda: self._run_ai_reanalyze(self.model.checked_sku_ids)
        )
        self._action_buttons.append(self.ai_reanalyze_button)
        actions.addWidget(self.ai_reanalyze_button)
        self._add_action(actions, "📤 선택 번개 수정 반영", self._run_push)
        self._add_action(actions, "👁 선택 숨김", lambda ids: self._run_hidden(ids, True))
        self._add_action(actions, "👁‍🗨 선택 숨김 해제", lambda ids: self._run_hidden(ids, False))
        optimization_button = QPushButton("📊 가격·노출 관리")
        optimization_button.clicked.connect(self.optimization_requested.emit)
        actions.addWidget(optimization_button)
        actions.addStretch(1)
        unified_layout.addLayout(actions)
        self._inventory_stack.addWidget(self._unified_inventory_page)

        self.band_native_panel = BandNativeInventoryPanel(self._db, self)
        self.band_native_panel.open_sku_requested.connect(
            self.open_integrated_requested.emit
        )
        self.band_native_panel.three_core_sync_requested.connect(
            self._run_three_core_reconcile
        )
        self.band_native_panel.cleanup_3d_requested.connect(
            self._run_cleanup_band_sold_bunjang_3d
        )
        self._inventory_stack.addWidget(self.band_native_panel)
        root.addWidget(self._inventory_stack, 1)
        return tab

    def _build_bunjang_session_tab(self) -> QWidget:
        """Lightweight Bunjang operations summary hub pointing to the single unified inventory."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(10)

        card = QWidget(tab)
        card.setObjectName("bunjangHubCard")
        card.setStyleSheet(
            "#bunjangHubCard { background: #1d1e24; "
            "border: 1px solid #2f313b; border-radius: 10px; }"
        )
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(18, 16, 18, 16)
        card_layout.setSpacing(10)

        title = QLabel("⚡ 번개장터 채널 연동 현황")
        title.setStyleSheet("font-size: 15px; font-weight: 700; color: #f3f4f6;")
        card_layout.addWidget(title)

        self.bunjang_hub_summary_label = QLabel(
            "번개장터 운영 요약 불러오는 중…"
        )
        self.bunjang_hub_summary_label.setWordWrap(True)
        self.bunjang_hub_summary_label.setStyleSheet("color: #cbd5e1; font-size: 13px;")
        card_layout.addWidget(self.bunjang_hub_summary_label)

        guide = QLabel(
            "모든 채널(번개장터 · 네이버밴드 · 향후 신규 채널)의 재고 목록은 "
            "'📦 통합 관리 > 전체 재고' 한 곳에서 채널 필터로 통합 관리합니다."
        )
        guide.setWordWrap(True)
        guide.setStyleSheet("color: #94a3b8; font-size: 12px;")
        card_layout.addWidget(guide)

        self.bunjang_hub_detail_label = QLabel("")
        self.bunjang_hub_detail_label.setWordWrap(True)
        self.bunjang_hub_detail_label.setStyleSheet("color: #94a3b8; font-size: 12px;")
        card_layout.addWidget(self.bunjang_hub_detail_label)

        btn_row = QHBoxLayout()
        self.open_bunjang_unified_button = QPushButton("📦 통합 재고에서 번장 상품 보기")
        self.open_bunjang_unified_button.setProperty("variant", "primary")
        self.open_bunjang_unified_button.clicked.connect(
            lambda: self.open_unified_channel_requested.emit("BUNJANG")
        )
        btn_row.addWidget(self.open_bunjang_unified_button)

        self.bunjang_hub_sync_button = QPushButton("🔄 번장 실시간 동기화")
        self.bunjang_hub_sync_button.setToolTip(
            "번개장터 프로샵의 현재 판매중·숨김 상품 목록과 조회수·찜을 최신화합니다."
        )
        self.bunjang_hub_sync_button.clicked.connect(self._run_bunjang_live_sync)
        self.bunjang_hub_sync_button.setVisible(False)

        self.bunjang_hub_import_sold_button = QPushButton(
            "🧾 번장 판매완료 불러오기 (90일)"
        )
        self.bunjang_hub_import_sold_button.setToolTip(
            "번개장터 주문 API에서 최근 90일 판매완료 주문을 원장에 반영합니다."
        )
        self.bunjang_hub_import_sold_button.clicked.connect(
            self._run_bunjang_import_sold
        )
        self.bunjang_hub_import_sold_button.setVisible(False)

        self.bunjang_hub_push_dirty_button = QPushButton("📤 수정 미반영 일괄 반영 (0건)")
        self.bunjang_hub_push_dirty_button.setToolTip(
            "수정 미반영 상태인 번개장터 상품을 사전 규격 검증 후 일괄 반영합니다."
        )
        self.bunjang_hub_push_dirty_button.clicked.connect(
            self._run_bunjang_push_all_dirty
        )
        self.bunjang_hub_push_dirty_button.setVisible(False)

        auto_note = QLabel(
            "⚙ 번개장터 재고·판매완료·수정 미반영은 자율 시계태엽 엔진이 자동 관리합니다."
        )
        auto_note.setStyleSheet("color: #34d399; font-size: 12px;")
        btn_row.addWidget(auto_note)

        # PR-69: Retired manual Bunjang status refresh button (auto-refreshed via events).
        btn_row.addStretch(1)
        card_layout.addLayout(btn_row)

        layout.addWidget(card)
        layout.addStretch(1)
        self._reload_bunjang_session()
        return tab

    def _on_session_tab_changed(self, index: int) -> None:
        current = self.session_tabs.widget(index)
        if current is self.bunjang_session_tab:
            self._reload_bunjang_session()
        elif current is self.band_session_tab:
            self._refresh_band_sold_table()
        elif current is self.sold_reconcile_tab:
            self._reload_sold_reconcile_tab()

    def _on_bunjang_hub_refresh_clicked(self, *_args: object) -> None:
        self._reload_bunjang_session()
        if not self.has_running_task():
            self.reload()
        ts = datetime.now().strftime("%H:%M:%S")
        self.status_message.emit(f"번개장터 현황 새로고침 완료 ({ts})")

    def _reload_bunjang_session(self, *_args: object) -> None:
        try:
            summary = self._repo.summarize_bunjang_hub()
        except Exception as exc:
            self.bunjang_hub_summary_label.setText(f"번개장터 현황 조회 실패: {exc}")
            return
        dirty = int(summary.get("dirty", 0))
        warn = int(summary.get("validation_warnings", 0))
        sold_30d = int(summary.get("sold_30d", 0))
        sold_rev = int(summary.get("sold_30d_revenue_krw", 0))
        band_1to1 = int(summary.get("band_linked_1to1", 0))
        self.bunjang_hub_summary_label.setText(
            f"운영 연동 {summary['total']:,}벌 · "
            f"판매중 {summary['visible']:,}벌 · "
            f"숨김 {summary['hidden']:,}벌 · "
            f"수정 미반영 {dirty:,}벌"
        )
        if hasattr(self, "bunjang_hub_detail_label"):
            self.bunjang_hub_detail_label.setText(
                f"최근 30일 번장 판매완료 {sold_30d:,}건 (₩{sold_rev:,}) · "
                f"번장↔밴드 1:1 연결 {band_1to1:,}건 · "
                f"규격 경고(40자 초과/가격 오류) {warn:,}건"
            )
        if hasattr(self, "bunjang_hub_push_dirty_button"):
            self.bunjang_hub_push_dirty_button.setText(
                f"📤 수정 미반영 일괄 반영 ({dirty:,}건)"
            )
            self.bunjang_hub_push_dirty_button.setEnabled(dirty > 0)

    def _run_bunjang_live_sync(self) -> None:
        command = self._command("sync_bunjang_live_listings")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 실시간 동기화 서비스가 연결되지 않았습니다."
            )
            return
        self._launch(
            "번개장터 실시간 목록 동기화 중…",
            lambda report: command(progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _run_bunjang_import_sold(self) -> None:
        command = self._command("import_bunjang_sold_orders")
        if command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개장터 판매완료 주문 불러오기 서비스가 연결되지 않았습니다.",
            )
            return
        self._launch(
            "번개장터 최근 90일 판매완료 주문 불러오는 중…",
            lambda report: command(days=90, progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _run_bunjang_push_all_dirty(self) -> None:
        command = self._command("push_all_dirty_bunjang_updates")
        if command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개장터 수정 일괄 반영 서비스가 연결되지 않았습니다.",
            )
            return
        self._launch(
            "번개장터 수정 미반영 상품 일괄 반영 중…",
            lambda report: command(progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _refresh_band_session_after_task(self) -> None:
        if (
            self.session_tabs.currentWidget() is self.band_session_tab
            and not self._band_scan_rows
        ):
            self._refresh_band_sold_table()
        elif self.session_tabs.currentWidget() is self.sold_reconcile_tab:
            self._reload_sold_reconcile_tab()

    def _add_filter(
        self,
        layout: QHBoxLayout,
        key: str,
        label: str,
        options: tuple[str, ...],
    ) -> None:
        combo = QComboBox()
        combo.setMinimumWidth(112)
        if key == "category":
            combo.addItem("ALL", "ALL")
        else:
            labels = {
                "ACTIVE_ONLY": "운영 중 (판매완료 제외)",
                "ALL": "전체 (판매완료 포함)" if key == "operating_status" else "전체",
                "VISIBLE": "판매중",
                "HIDDEN": "숨김",
                "DIRTY": "수정 미반영",
                "SOLD": "판매완료",
                "SYNCED": "동기화됨",
                "ERROR": "오류",
                "NON_MAINSTREAM": "비주류",
                "MAINSTREAM": "주류",
                "HIGH_END": "고가",
                "PEAK": "제철",
                "SHOULDER": "환절기",
                "OFF_SEASON": "역시즌",
                "7+": "7일+",
                "14+": "14일+",
                "30+": "30일+",
            }
            for item in options:
                combo.addItem(labels.get(item, item), item)
        combo.currentIndexChanged.connect(self._filters_changed)
        self._filter_widgets[key] = combo
        filter_label = QLabel(label)
        self._filter_labels[key] = filter_label
        layout.addWidget(filter_label)
        layout.addWidget(combo)

    def _add_action(
        self, layout: QHBoxLayout, text: str, callback: Callable[[tuple[str, ...]], None]
    ) -> None:
        button = QPushButton(text)
        button.setProperty(
            "variant",
            "danger" if "삭제" in text else "primary" if "반영" in text else "subtle",
        )
        button.clicked.connect(
            lambda _checked=False, action=callback: action(self.model.checked_sku_ids)
        )
        self._action_buttons.append(button)
        layout.addWidget(button)

    def _filters(self) -> InventoryMatrixFilters:
        values = {
            key: str(widget.currentData() or "ALL") for key, widget in self._filter_widgets.items()
        }
        values["search"] = self.search.currentText().strip()
        values["channel"] = self._channel_filter
        return InventoryMatrixFilters(**values)

    def set_channel_filter(self, channel: str) -> None:
        normalized = str(channel or "ALL").upper()
        if normalized not in self._channel_chip_buttons:
            normalized = "ALL"
        self._channel_filter = normalized
        for code, chip in self._channel_chip_buttons.items():
            active = code == normalized
            chip.setChecked(active)
            chip.setProperty("variant", "primary" if active else "subtle")
            style = chip.style()
            if style is not None:
                style.unpolish(chip)
                style.polish(chip)
        is_band = normalized == "BAND"
        op_combo = self._filter_widgets.get("operating_status")
        op_label = self._filter_labels.get("operating_status")
        if op_combo is not None:
            op_combo.setVisible(not is_band)
        if op_label is not None:
            op_label.setVisible(not is_band)
        if hasattr(self, "_inventory_stack"):
            self._inventory_stack.setCurrentIndex(1 if is_band else 0)
        self._page = 1
        self.reload()

    def reload(self, *_args: object) -> None:
        self._initial_load_done = True
        if self._task is not None:
            self._reload_pending = True
            return
        if self.session_tabs.currentWidget() is self.sold_reconcile_tab:
            self._reload_sold_reconcile_tab()
        self._reload_bunjang_session()
        if self._channel_filter == "BAND" and hasattr(self, "band_native_panel"):
            self.band_native_panel.set_search_text(self.search.currentText())
            self.band_native_panel.reload()
            return
        filters = self._filters()

        def load_rows(
            _report: Callable[[int, int, str], None]
        ) -> tuple[list[InventoryMatrixRow], int]:
            rows, total = self._repo.list_page(
                filters,
                page=self._page,
                page_size=PAGE_SIZE,
                sort_by=self._sort_by,
                sort_dir=self._sort_dir,
            )
            brand_stats = self._repo.load_band_sold_brand_counts()
            recommended: list[InventoryMatrixRow] = []
            for row in rows:
                sku = Sku(
                    sku_id=row.sku_id,
                    sku_code="",
                    content_uid="",
                    state=SkuState.LISTED,
                    title=row.title,
                    brand=row.brand,
                    base_list_price_krw=row.price_krw,
                    attributes={"band_only": row.band_only},
                )
                recommendation = self._channel_recommender.recommend(
                    sku,
                    bunjang_listed_days=row.age_days,
                    bunjang_views=row.views,
                    band_sold_brand_stats=brand_stats,
                )
                recommended.append(
                    replace(
                        row,
                        channel_recommendation=recommendation.badge_text,
                        channel_recommendation_reason=recommendation.reason,
                    )
                )
            return recommended, total

        task = _MatrixTask(load_rows, self)
        self._start_task(task, "load")

    def _start_task(
        self,
        task: _MatrixTask,
        action: str,
        *,
        session_context: tuple[str, str] | None = None,
    ) -> None:
        coordinator = getattr(self._runtime, "session_coordinator", None)
        if (
            coordinator is not None
            and session_context is not None
            and task._session_coordinator is None
        ):
            task._session_coordinator = coordinator
            task._channel_scope = str(session_context[0] or "").strip().lower() or None
        self._task = task
        self._task_action = action
        self._task_session_context = session_context
        if action != "load":
            self._set_progress_active(True, self.progress.format() or "작업 진행 중…")
            task.progress.connect(self._show_progress)
        self._update_action_buttons()
        task.completed.connect(self._finish_task)
        task.finished.connect(task.deleteLater)
        task.start()

    def _finish_task(self, succeeded: bool, result: object) -> None:
        action = self._task_action
        session_context = self._task_session_context
        self._task = None
        self._task_action = ""
        self._task_session_context = None
        if action == "band_scan":
            self._update_action_buttons()
            self._set_progress_active(False)
            if not succeeded:
                error_text = str(result)
                account = (
                    "slot2"
                    if "slot2" in error_text.casefold() or "계정 2" in error_text
                    else "default"
                )
                self._prompt_session_error(
                    "밴드 판매완료 스캔 실패",
                    error_text,
                    ("band", account),
                )
                self.task_finished.emit()
                return
            self._apply_band_scan_result(result)
            if isinstance(result, dict):
                unlogged = {
                    str(account) for account in result.get("unlogged_accounts", ())
                }
                if unlogged:
                    account = "slot2" if "slot2" in unlogged else "default"
                    self._prompt_session_error(
                        "밴드 판매완료 스캔 실패",
                        f"로그인 확인이 필요한 계정: {', '.join(sorted(unlogged))}",
                        ("band", account),
                    )
            self.task_finished.emit()
            return
        if action == "band_permission":
            self._update_action_buttons()
            self._set_progress_active(False)
            self.task_finished.emit()
            if not succeeded:
                message = f"밴드 댓글 권한 변경 실패: {result}"
                self.band_permission_status_label.setText(message)
                self.status_message.emit(message)
                self._prompt_session_error(
                    "밴드 댓글 권한 변경 실패", str(result), ("band", "default")
                )
                return
            self._mark_session_verified("band", "default")
            payload = result if isinstance(result, dict) else {}
            permission = str(payload.get("permission") or "")
            if payload.get("already_set"):
                message = f"이미 {permission} 상태입니다 · 변경 없음"
            else:
                message = f"댓글 권한 변경 완료 · {permission}"
            self.band_permission_status_label.setText(message)
            self.status_message.emit(message)
            return
        if action != "load":
            self.task_finished.emit()
        if action == "load":
            if (
                succeeded
                and isinstance(result, tuple)
                and len(result) == 2
                and isinstance(result[0], list)
                and isinstance(result[1], int)
            ):
                rows, self._total_rows = result
                available_pages = max(
                    1, (self._total_rows + PAGE_SIZE - 1) // PAGE_SIZE
                )
                if self._page > available_pages:
                    self._page = available_pages
                    self._reload_pending = True
                self.model.set_rows(rows)
                self._update_count()
                self._update_pagination()
            elif not succeeded:
                QMessageBox.warning(self, "재고 목록 조회 실패", str(result))
            self._update_action_buttons()
            if self.session_tabs.currentWidget() is self.sold_reconcile_tab:
                self._reload_sold_reconcile_tab()
            if self._reload_pending:
                self._reload_pending = False
                self.reload()
            return
        self._update_action_buttons()
        self._set_progress_active(False)
        if not succeeded:
            if session_context is not None:
                self._prompt_session_error("일괄 작업 실패", str(result), session_context)
            else:
                QMessageBox.warning(self, "일괄 작업 실패", str(result))
            self.reload()
            return
        if isinstance(result, dict) and int(result.get("failed_count", 0) or 0) > 0:
            if session_context is not None:
                self._prompt_session_error(
                    "번개장터 작업 일부 실패",
                    self._result_summary(result),
                    session_context,
                )
        elif session_context == ("bunjang", "default"):
            self._mark_session_verified(*session_context)
        summary = self._result_summary(result)
        QMessageBox.information(self, "일괄 작업 결과", summary)
        changed_sku_ids = _changed_sku_ids(result)
        failed_count = (
            int(result.get("failed_count", 0) or 0)
            if isinstance(result, dict)
            else 0
        )
        if failed_count == 0:
            self._clear_all_selections()
        elif changed_sku_ids:
            self.model.set_checked_sku_ids(changed_sku_ids, checked=False)
            self._update_count()
        if changed_sku_ids:
            self.refresh_sku_ids(changed_sku_ids)
            self.skus_changed.emit(changed_sku_ids)
        else:
            self.reload()

    def _prompt_session_error(
        self,
        title: str,
        error_text: str,
        context: tuple[str, str],
    ) -> None:
        if self._runtime is None:
            QMessageBox.warning(self, title, error_text)
            return
        prompt_open_failed_session(
            self,
            self._runtime,
            channel=context[0],
            account=context[1],
            title=title,
            error_text=error_text,
        )

    def _mark_session_verified(self, channel: str, account: str) -> None:
        marker = getattr(self._runtime, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker(channel, account)
            except Exception as exc:
                self.status_message.emit(f"로그인 확인 시각 저장 실패: {exc}")

    @staticmethod
    def _format_elapsed_korean(elapsed_seconds: float) -> str:
        secs = max(0, int(elapsed_seconds))
        if secs < 60:
            return f"{secs}초"
        mins, rem = divmod(secs, 60)
        return f"{mins}분 {rem:02d}초"

    def _on_progress_heartbeat(self) -> None:
        if not self.progress_container.isVisible() or not self._progress_base_text:
            return
        frames = ("⠋", "⠙", "⠹", "⠸", "⠼", "⠴", "⠦", "⠧", "⠇", "⠏")
        frame = frames[self._progress_heartbeat_tick % len(frames)]
        self._progress_heartbeat_tick += 1
        elapsed = self._format_elapsed_korean(time.monotonic() - self._progress_started_at)
        live_text = f"{self._progress_base_text} · {frame} {elapsed}"
        self.progress.setFormat(live_text)
        self.progress_label.setText(live_text)
        band_bar = getattr(self, "band_progress", None)
        band_label = getattr(self, "band_progress_label", None)
        if band_bar is not None:
            band_bar.setFormat(live_text)
        if band_label is not None:
            band_label.setText(live_text)

    def _set_progress_active(self, active: bool, title: str = "") -> None:
        self.progress_container.setVisible(active)
        self.progress.setVisible(active)
        band_container = getattr(self, "band_progress_container", None)
        band_bar = getattr(self, "band_progress", None)
        band_label = getattr(self, "band_progress_label", None)
        if active:
            status_title = title or "작업 준비 중"
            self._progress_started_at = time.monotonic()
            self._progress_heartbeat_tick = 0
            self._progress_base_text = apply_progress_state(
                self.progress,
                0,
                0,
                status_title,
                status_label=self.progress_label,
                indeterminate=True,
            )
            if band_container is not None:
                band_container.setVisible(True)
            if band_bar is not None:
                apply_progress_state(
                    band_bar,
                    0,
                    0,
                    status_title,
                    status_label=band_label,
                    indeterminate=True,
                )
            if not self._progress_heartbeat_timer.isActive():
                self._progress_heartbeat_timer.start()
        else:
            if self._progress_heartbeat_timer.isActive():
                self._progress_heartbeat_timer.stop()
            self._progress_base_text = ""
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
            self.progress.setFormat("")
            self.progress_label.setText("")
            if band_container is not None:
                band_container.setVisible(False)
            if band_bar is not None:
                band_bar.setRange(0, 100)
                band_bar.setValue(0)
                band_bar.setFormat("")
            if band_label is not None:
                band_label.setText("")

    def _show_progress(self, completed: int, total: int, label: str) -> None:
        self.task_progress.emit(completed, total, label)
        indeterminate = total <= 0 or "건 수집" in str(label)
        self._progress_base_text = apply_progress_state(
            self.progress,
            completed,
            total,
            label,
            status_label=self.progress_label,
            indeterminate=indeterminate,
        )
        band_bar = getattr(self, "band_progress", None)
        band_label = getattr(self, "band_progress_label", None)
        if band_bar is not None:
            apply_progress_state(
                band_bar,
                completed,
                total,
                label,
                status_label=band_label,
                indeterminate=indeterminate,
            )

    def reset_filters(self) -> None:
        self.search.setCurrentText("")
        for combo in self._filter_widgets.values():
            combo.setCurrentIndex(0)
        self.set_channel_filter("ALL")

    def _filters_changed(self, *_args: object) -> None:
        if self._channel_filter == "BAND" and hasattr(self, "band_native_panel"):
            self.band_native_panel.set_search_text(self.search.currentText())
            return
        self._page = 1
        self.reload()

    def _page_count(self) -> int:
        return max(1, (self._total_rows + PAGE_SIZE - 1) // PAGE_SIZE)

    def _go_to_page(self, page: int) -> None:
        target = min(max(1, page), self._page_count())
        if target == self._page:
            return
        self._page = target
        self.reload()

    def _update_pagination(self) -> None:
        pages = self._page_count()
        start = (self._page - 1) * PAGE_SIZE + 1 if self._total_rows else 0
        end = min(self._page * PAGE_SIZE, self._total_rows)
        self.page_label.setText(
            f"{self._page if self._total_rows else 0} / "
            f"{pages if self._total_rows else 0} 페이지 "
            f"(총 {self._total_rows:,}벌 중 {start:,}~{end:,})"
        )
        self.first_page_button.setEnabled(self._page > 1 and self._total_rows > 0)
        self.previous_page_button.setEnabled(self._page > 1 and self._total_rows > 0)
        self.next_page_button.setEnabled(self._page < pages and self._total_rows > 0)
        self.last_page_button.setEnabled(self._page < pages and self._total_rows > 0)

    def _update_count(self, *_args: object) -> None:
        all_checked = self.model.checked_sku_ids
        visible_ids = set(self._visible_sku_ids())
        visible_checked = sum(1 for sku_id in all_checked if sku_id in visible_ids)
        if len(all_checked) > visible_checked:
            self.count_label.setText(
                f"총 {self._total_rows:,}벌 / 선택 {len(all_checked):,}벌 "
                f"(현재 페이지 {visible_checked:,}벌)"
            )
        else:
            self.count_label.setText(
                f"총 {self._total_rows:,}벌 / 선택 {len(all_checked):,}벌"
            )
        clear_btn = getattr(self, "clear_selection_button", None)
        if clear_btn is not None:
            clear_btn.setEnabled(bool(all_checked))
        self._sync_select_all_checkbox()
        self._update_action_buttons()

    def _clear_all_selections(self) -> None:
        self.model.clear_checked_sku_ids()
        self._update_count()

    def _visible_sku_ids(self) -> tuple[str, ...]:
        sku_ids: list[str] = []
        for row in range(self.proxy.rowCount()):
            source_index = self.proxy.mapToSource(self.proxy.index(row, 0))
            if source_index.isValid():
                sku_ids.append(self.model.rows[source_index.row()].sku_id)
        return tuple(sku_ids)

    def _header_section_clicked(self, section: int) -> None:
        if section == 0:
            self._toggle_select_all_visible()
            return
        sort_by = _SORT_BY_COLUMN.get(section)
        if sort_by is None:
            return
        if sort_by == self._sort_by:
            self._sort_dir = "ASC" if self._sort_dir == "DESC" else "DESC"
        else:
            self._sort_by = sort_by
            self._sort_dir = "ASC"
        self._page = 1
        header = self.table.horizontalHeader()
        if header is not None:
            header.setSortIndicator(
                section,
                Qt.SortOrder.AscendingOrder
                if self._sort_dir == "ASC"
                else Qt.SortOrder.DescendingOrder,
            )
        self.reload()

    def _toggle_select_all_visible(self, *_args: object) -> None:
        sku_ids = self._visible_sku_ids()
        if not sku_ids:
            return
        checked = set(self.model.checked_sku_ids)
        all_checked = all(sku_id in checked for sku_id in sku_ids)
        self.model.set_checked_sku_ids(sku_ids, checked=not all_checked)
        self._update_count()

    def _sync_select_all_checkbox(self) -> None:
        sku_ids = self._visible_sku_ids()
        checked = set(self.model.checked_sku_ids)
        checked_count = sum(1 for sku_id in sku_ids if sku_id in checked)
        if sku_ids and checked_count == len(sku_ids):
            state = Qt.CheckState.Checked
        elif checked_count:
            state = Qt.CheckState.PartiallyChecked
        else:
            state = Qt.CheckState.Unchecked
        self.select_all_checkbox.blockSignals(True)
        self.select_all_checkbox.setCheckState(state)
        self.select_all_checkbox.blockSignals(False)

    def _update_action_buttons(self) -> None:
        enabled = self._task is None and bool(self.model.checked_sku_ids)
        for button in self._action_buttons:
            button.setEnabled(enabled)
        idle = self._task is None
        for name in (
            "band_scan_button",
            "band_confirm_sold_button",
            "band_refresh_button",
            "sold_reconcile_cross_channel_button",
            "sold_reconcile_recover_button",
            "sold_reconcile_safe_unhide_all_button",
            "sold_reconcile_import_bj_sold_button",
            "three_core_sync_button",
            "band_cleanup_3d_button",
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(idle)
        if hasattr(self, "band_native_panel"):
            self.band_native_panel.set_actions_enabled(idle)
        for button in self._damine_only_buttons:
            button.setEnabled(self.store_profile_id == "damine" and idle)

    def refresh_sku_ids(self, sku_ids: Sequence[str]) -> None:
        """Refresh only the rows touched by one local ledger event."""
        requested = tuple(
            dict.fromkeys(str(sku_id) for sku_id in sku_ids if str(sku_id))
        )
        if not requested or self._task is not None:
            return
        self.reload()

    def _open_integrated_dialog(self, proxy_index: QModelIndex) -> None:
        source_index = self.proxy.mapToSource(proxy_index)
        if source_index.isValid():
            self.open_integrated_requested.emit(self.model.rows[source_index.row()].sku_id)

    def _run_three_core_reconcile(self, _checked: bool = False) -> dict[str, object]:
        from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

        button = getattr(self, "three_core_sync_button", None)
        if button is not None:
            button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            orchestrator = CoreSyncOrchestrator(
                self._db, store_profile_id=self.store_profile_id
            )
            result = orchestrator.run_three_core_reconcile(days=30)
            cons = result["consistency"]
            self.reload()
            self._reload_bunjang_session()
            self._refresh_band_sold_table()
            self.skus_changed.emit(())
            err_count = int(result.get("sync_errors", 0))
            err_suffix = f" · 부분 오류 {err_count}건" if err_count else ""
            band_sold_synced = int(result.get("band_sold_synced_to_os", 0))
            if hasattr(self, "band_native_panel"):
                self.band_native_panel.reload()
            summary = (
                f"3코어 통합 동기화 완료 · 1:1 연결 {result['linked_1to1']}건 · "
                f"밴드 판매→OS 반영 {band_sold_synced}건 · "
                f"양방향 전파 OS→밴드 {result['os_to_band_synced']}건 / "
                f"밴드→OS {result['band_to_os_synced']}건 · "
                f"잔여 불일치 {cons['total_drift']}건 · "
                f"가격/메타 치명 경고 {cons['audit_critical_count']}건{err_suffix}"
            )
            self.status_message.emit(summary)
            return result
        except Exception as exc:
            logger.exception("3-core unified reconcile failed")
            err_msg = f"3코어 통합 동기화 중 오류가 발생했습니다: {exc}"
            self.status_message.emit(err_msg)
            if self.isVisible():
                QMessageBox.warning(self, "3코어 통합 동기화 오류", err_msg)
            return {
                "error": str(exc),
                "linked_1to1": 0,
                "os_to_band_synced": 0,
                "band_to_os_synced": 0,
                "sync_errors": 1,
                "consistency": {},
            }
        finally:
            QApplication.restoreOverrideCursor()
            if button is not None:
                button.setEnabled(self._task is None)

    def _run_cleanup_band_sold_bunjang_3d(self, _checked: bool = False) -> None:
        cleanup_cmd = self._command("cleanup_band_sold_bunjang_after_grace")
        list_cmd = self._command("list_band_sold_bunjang_cleanup_targets")
        if cleanup_cmd is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "판매완료 7일 경과 번장 정리 서비스가 연결되지 않았습니다.",
            )
            return
        eligible_count = 0
        waiting_count = 0
        if callable(list_cmd):
            try:
                preview = list_cmd(grace_days=7)
                if isinstance(preview, Mapping):
                    eligible_count = int(preview.get("eligible_count", 0) or 0)
                    waiting_count = int(preview.get("waiting_grace_count", 0) or 0)
                elif isinstance(preview, Sequence):
                    eligible_count = sum(
                        1
                        for item in preview
                        if isinstance(item, Mapping) and bool(item.get("eligible"))
                    )
                    waiting_count = sum(
                        1
                        for item in preview
                        if isinstance(item, Mapping) and not bool(item.get("eligible"))
                    )
            except Exception as exc:
                QMessageBox.warning(
                    self, "7일 경과 정리 대상 조회 실패", str(exc)
                )
                return
        if callable(list_cmd) and eligible_count == 0:
            QMessageBox.information(
                self,
                "판매완료 7일 경과 번장 정리",
                f"현재 7일이 지나 번개장터에서 정리할 상품이 없습니다.\n"
                f"· 7일 숨김 보관 대기 중: {waiting_count:,}건",
            )
            return
        answer = QMessageBox.question(
            self,
            "판매완료 7일 경과 번장 정리",
            f"밴드에서 판매완료(낙찰)된 뒤 7일이 지난 번개장터 상품 "
            f"{eligible_count:,}건을 번개장터에서 정리할까요?\n"
            f"· 7일 미만 숨김 보관 유지: {waiting_count:,}건\n"
            f"· OS 판매완료 원장과 밴드 판매 이력은 그대로 보존됩니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._launch(
            f"판매완료 7일 경과 번장 정리 중 ({eligible_count:,}건)…",
            lambda report: cleanup_cmd(grace_days=7, progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _open_inventory_audit_dialog(self, _checked: bool = False) -> None:
        from nnos.hud.widgets.inventory_audit_dialog import InventoryAuditDialog

        try:
            dialog = InventoryAuditDialog(
                self._db,
                store_profile_id=self.store_profile_id,
                parent=self,
            )
            dialog.exec()
            if dialog.applied_price_count > 0:
                self.reload()
                self.status_message.emit(
                    f"가격 검증 제안가 {dialog.applied_price_count}건을 반영했습니다 "
                    "(번장 수정대기 등록)."
                )
            if dialog.selected_for_reanalysis:
                target_ids = tuple(dict.fromkeys(dialog.selected_for_reanalysis))
                self.model.clear_checked_sku_ids()
                self.model.set_checked_sku_ids(target_ids, checked=True)
                self._update_count()
                self.status_message.emit(
                    f"이상 항목 {len(target_ids):,}건을 전체 페이지 기준으로 선택했습니다. "
                    "'✨ 선택 AI 재분석' 또는 '🧹 메타 일괄 보정'을 실행하세요."
                )
        except Exception as exc:
            logger.exception("Inventory audit dialog failed")
            err_msg = f"전체 가격·메타 검증 실행 중 오류가 발생했습니다: {exc}"
            self.status_message.emit(err_msg)
            if self.isVisible():
                QMessageBox.warning(self, "전체 가격·메타 검증 오류", err_msg)

    def _run_repair_metadata(self, ids: tuple[str, ...]) -> None:
        command = self._command("repair_inventory_metadata")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "메타 일괄 보정 서비스가 연결되지 않았습니다."
            )
            return
        scope_label = f"선택한 {len(ids):,}벌" if ids else "전체 재고"
        answer = QMessageBox.question(
            self,
            "메타 일괄 보정",
            f"{scope_label}의 브랜드·카테고리·성별·사이즈·시즌·3-Tier를\n"
            "상품명과 상세 정보 기준으로 즉시 보정할까요?\n"
            "(수동으로 수정 잠금된 항목은 덮어쓰지 않습니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        target_ids = list(ids) if ids else None
        self._launch(
            f"{scope_label} 메타 보정 중…",
            lambda report: command(target_ids, progress_callback=report),
        )

    def _sku_display_labels(self, ids: Sequence[str]) -> dict[str, str]:
        """Map SKU IDs to short human-readable titles for progress labels."""
        labels: dict[str, str] = {}
        for row in self.model.rows:
            title = str(row.title or "").strip()
            if row.sku_id and title:
                labels[row.sku_id] = title[:28] + ("…" if len(title) > 28 else "")
        missing = [sid for sid in ids if sid not in labels]
        if missing:
            from nnos.ledger.sku_repo import SkuRepository

            repo = SkuRepository(self._db)
            for sid in missing:
                sku = repo.get_sku(sid)
                if sku is not None:
                    title = str(sku.title or sku.sku_code or "").strip()
                    if title:
                        labels[sid] = title[:28] + ("…" if len(title) > 28 else "")
        return labels

    def _run_ai_reanalyze(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("analyze_studio_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "AI 재분석 서비스가 연결되지 않았습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "선택 상품 AI 재분석",
            f"선택한 {len(ids):,}벌의 사진과 정보를 AI로 다시 분석해\n"
            "브랜드·카테고리·성별·설명·시세를 보강할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        display_labels = self._sku_display_labels(ids)

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            import os
            import threading
            from concurrent.futures import ThreadPoolExecutor, as_completed

            applied: list[str] = []
            failed: list[dict[str, str]] = []
            total_items = len(ids)
            total_steps = max(1, total_items * 3)
            progress_lock = threading.Lock()
            started_count = 0
            completed_count = 0
            step_units = 0
            report(
                0,
                total_steps,
                f"선택 {total_items:,}벌 AI 재분석 준비 중 (태그 OCR · AI 요청 전송…)",
            )
            try:
                max_workers = max(
                    1, min(20, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "12")))
                )
            except ValueError:
                max_workers = 12

            def _analyze_one(sku_id: str) -> tuple[str, str | None]:
                nonlocal started_count, step_units
                item_label = display_labels.get(sku_id, sku_id)
                with progress_lock:
                    started_count += 1
                    step_units = min(total_steps, step_units + 1)
                    report(
                        step_units,
                        total_steps,
                        f"AI 분석 중 ({started_count:,}/{total_items:,}벌) · {item_label}",
                    )
                try:
                    command((sku_id,), force_refresh=True)
                    return sku_id, None
                except Exception as exc:
                    return sku_id, str(exc)

            with ThreadPoolExecutor(
                max_workers=min(max_workers, max(1, total_items)),
                thread_name_prefix="nnos-matrix-ai",
            ) as pool:
                futures = [pool.submit(_analyze_one, sid) for sid in ids]
                for future in as_completed(futures):
                    sku_id, err = future.result()
                    if err is None:
                        applied.append(sku_id)
                    else:
                        failed.append({"sku_id": sku_id, "error": err})
                    with progress_lock:
                        completed_count += 1
                        step_units = min(total_steps, step_units + 2)
                        label = display_labels.get(sku_id, f"상품 #{completed_count}")
                        report(
                            step_units,
                            total_steps,
                            f"AI 재분석 완료 ({completed_count:,}/{total_items:,}벌) · {label}",
                        )
            return {
                "applied_count": len(applied),
                "failed_count": len(failed),
                "skipped_count": 0,
                "changed_sku_ids": applied,
                "failed": failed,
            }

        self._launch(f"선택 {len(ids):,}벌 AI 재분석 중…", operation)

    def _run_strip_phrases(self, ids: tuple[str, ...]) -> None:
        command = self._command("strip_phrases_from_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "문구 일괄 정리 서비스가 연결되지 않았습니다."
            )
            return
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QLineEdit, QVBoxLayout

        scope_label = f"선택한 {len(ids):,}벌" if ids else "전체 활성 재고"
        dialog = QDialog(self)
        dialog.setWindowTitle(f"문구 일괄 정리 · {scope_label}")
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                f"{scope_label}에서 삭제할 문구를 쉼표(,)로 구분해 입력하세요.\n"
                "정리된 상품은 번개장터 수정대기(bunjang_dirty_fields)로 자동 마킹됩니다."
            )
        )
        phrases_input = QLineEdit("당일배송, 급매, 당일발송")
        layout.addWidget(phrases_input)
        clean_os_cb = QCheckBox("OS 원장 (제목 · 본문)")
        clean_os_cb.setChecked(True)
        clean_bj_cb = QCheckBox("번개장터 전용 문구")
        clean_bj_cb.setChecked(True)
        clean_band_cb = QCheckBox("네이버밴드 전용 문구")
        clean_band_cb.setChecked(True)
        push_now_cb = QCheckBox("정리 직후 번개장터 수정 즉시 반영")
        push_now_cb.setChecked(False)
        for cb in (clean_os_cb, clean_bj_cb, clean_band_cb, push_now_cb):
            layout.addWidget(cb)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        phrases = [
            part.strip()
            for part in phrases_input.text().replace("\n", ",").split(",")
            if part.strip()
        ]
        if not phrases:
            self.status_message.emit("삭제할 문구를 1개 이상 입력해 주세요.")
            return
        target_ids = list(ids) if ids else None
        clean_os = bool(clean_os_cb.isChecked())
        clean_bunjang = bool(clean_bj_cb.isChecked())
        clean_band = bool(clean_band_cb.isChecked())
        push_now = bool(push_now_cb.isChecked())
        push_command = self._command("push_bunjang_updates") if push_now else None

        def operation(report: Callable[[int, int, str], None]) -> object:
            result = command(
                target_ids,
                phrases,
                clean_os=clean_os,
                clean_bunjang=clean_bunjang,
                clean_band=clean_band,
                mark_bunjang_dirty=True,
                progress_callback=report,
            )
            if (
                push_command is not None
                and isinstance(result, Mapping)
                and result.get("bunjang_ready_sku_ids")
            ):
                ready_ids = list(result["bunjang_ready_sku_ids"])
                push_result = push_command(ready_ids, progress_callback=report)
                return {
                    **dict(result),
                    "bunjang_push": push_result,
                }
            return result

        self._launch(
            f"{scope_label} 문구 일괄 정리 중…",
            operation,
            session_context=("bunjang", "default") if push_command is not None else None,
        )

    def _sync_bunjang_list(self) -> None:
        command = self._command("sync_bunjang_live_listings")
        if command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개 리스트 동기화 서비스가 연결되지 않았습니다.",
            )
            return
        def operation(report: Callable[[int, int, str], None]) -> object:
            try:
                return command(progress_callback=report)
            except TypeError:
                return command()

        self._launch(
            "번개 리스트 동기화 중…",
            operation,
            session_context=("bunjang", "default"),
        )

    def _run_sale(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        from nnos.hud.widgets.sale_confirm_dialog import ManualSaleConfirmDialog

        dialog = ManualSaleConfirmDialog(
            self,
            default_price_krw=10_000,
            subtitle=f"선택한 {len(ids)}벌에 적용할 판매 플랫폼과 최종 실거래가",
            default_channel="KARROT",
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        price = dialog.selected_price_krw
        channel = dialog.selected_channel
        hide_bunjang = dialog.should_hide_bunjang

        command = self._command("record_manual_sale_outcome")
        if command is None:
            QMessageBox.warning(self, "서비스 미연결", "판매 확정 서비스가 연결되지 않았습니다.")
            return
        hide_command = self._command("set_bunjang_hidden_batch")

        display_labels = self._sku_display_labels(ids)

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            applied: list[str] = []
            failed: list[dict[str, str]] = []
            report(0, len(ids), f"선택 {len(ids):,}벌 판매 확정 시작 ({channel})")
            for index, sku_id in enumerate(ids, start=1):
                try:
                    command(sku_id, price, channel, "")
                    applied.append(sku_id)
                except Exception as exc:
                    failed.append({"sku_id": sku_id, "error": str(exc)})
                label = display_labels.get(sku_id, f"상품 #{index}")
                report(index, len(ids), f"판매 확정 · {label}")
            if hide_bunjang and applied and callable(hide_command):
                try:
                    report(
                        len(ids),
                        len(ids),
                        f"번개장터 자동 숨김 처리 중 ({len(applied)}벌)…",
                    )
                    hide_command(applied, hidden=True)
                except Exception as exc:
                    failed.append({"sku_id": "bunjang_hide", "error": str(exc)})
            return {
                "applied_count": len(applied),
                "failed_count": len(failed),
                "skipped_count": 0,
                "changed_sku_ids": applied,
                "failed": failed,
            }

        self._launch("선택 상품 판매 확정 중…", operation)

    def _selected(self, ids: tuple[str, ...]) -> bool:
        if not ids:
            QMessageBox.information(self, "상품 선택", "먼저 체크박스로 상품을 선택해 주세요.")
            return False
        return True

    def _command(self, name: str) -> Callable[..., object] | None:
        candidate = getattr(self._runtime, name, None)
        return candidate if callable(candidate) else None

    def _launch(
        self,
        title: str,
        operation: Callable[[Callable[[int, int, str], None]], object],
        *,
        session_context: tuple[str, str] | None = None,
    ) -> None:
        if self._task is not None:
            QMessageBox.information(self, "작업 진행 중", "현재 작업이 끝난 뒤 다시 시도해 주세요.")
            return
        self._set_progress_active(True, title)
        self.task_progress.emit(0, 0, title)
        self._start_task(
            _MatrixTask(operation, self), "action", session_context=session_context
        )

    def _run_hidden(self, ids: tuple[str, ...], hidden: bool) -> None:
        if not self._selected(ids):
            return
        command = self._command("set_bunjang_hidden_batch")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 숨김 파이프라인이 연결되지 않았습니다."
            )
            return
        self._launch(
            "숨김 상태 처리 중…",
            lambda report: command(list(ids), hidden=hidden, progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _run_push(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("push_bunjang_updates")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 수정 파이프라인이 연결되지 않았습니다."
            )
            return
        self._launch(
            "번개장터 수정 반영 중…",
            lambda report: command(list(ids), progress_callback=report),
            session_context=("bunjang", "default"),
        )

    def _run_analysis(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("analyze_studio_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "상품 AI 재분석 서비스가 연결되지 않았습니다."
            )
            return

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            import os
            from concurrent.futures import ThreadPoolExecutor, as_completed

            analyzed: list[str] = []
            failed: list[dict[str, str]] = []
            report(0, len(ids), f"선택 {len(ids):,}벌 재분석 시작 (병렬)")
            try:
                max_workers = max(
                    1, min(20, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "12")))
                )
            except ValueError:
                max_workers = 12

            def _one(sku_id: str) -> tuple[str, str | None]:
                try:
                    command((sku_id,))
                    return sku_id, None
                except Exception as exc:
                    return sku_id, f"{type(exc).__name__}: {exc}"

            with ThreadPoolExecutor(
                max_workers=min(max_workers, max(1, len(ids))),
                thread_name_prefix="nnos-matrix-reanalyze",
            ) as pool:
                futures = [pool.submit(_one, sid) for sid in ids]
                for index, future in enumerate(as_completed(futures), start=1):
                    sku_id, err = future.result()
                    if err is None:
                        analyzed.append(sku_id)
                    else:
                        failed.append({"sku_id": sku_id, "error": err})
                    report(index, len(ids), f"상품 재분석 · {sku_id}")
            return {
                "applied_count": len(analyzed),
                "failed_count": len(failed),
                "skipped_count": 0,
                "applied_sku_ids": analyzed,
                "failed": failed,
            }

        self._launch("선택 상품 재분석 중…", operation)

    def _run_price_adjustment(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout

        dialog = QDialog(self)
        dialog.setWindowTitle("선택 상품 가격 일괄 조정")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        amount_mode = QRadioButton("금액 조정")
        amount_mode.setChecked(True)
        percent_mode = QRadioButton("비율 조정")
        form.addRow(amount_mode)
        form.addRow(percent_mode)
        amount = QSpinBox()
        amount.setRange(-10_000_000, 10_000_000)
        amount.setSingleStep(1_000)
        amount.setSuffix("원")
        percent = QDoubleSpinBox()
        percent.setRange(-90.0, 500.0)
        percent.setDecimals(1)
        percent.setSuffix("%")
        form.addRow("조정 금액", amount)
        form.addRow("조정 비율", percent)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        command = self._command("adjust_bunjang_prices")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "가격 조정 파이프라인이 연결되지 않았습니다."
            )
            return

        adjustment: dict[str, int | float] = (
            {"amount_krw": int(amount.value())}
            if amount_mode.isChecked()
            else {"percent": float(percent.value())}
        )
        target_ids = list(ids)

        def operation(_report: Callable[[int, int, str], None]) -> object:
            return command(target_ids, progress_callback=_report, **adjustment)

        self._launch("가격 변경 원장 반영 중…", operation)

    def _run_delete(self, ids: tuple[str, ...]) -> None:
        del ids
        self.status_message.emit("번개장터 원격 삭제는 금지되어 있습니다. 선택 숨김을 사용하세요.")

    @staticmethod
    def _result_summary(result: object) -> str:
        if isinstance(result, dict):
            if result.get("cross_channel_reconcile") is True:
                return (
                    "교차 정리 완료 · 예약 취소 "
                    f"{int(result.get('cancelled_queue_count', 0) or 0):,}건 · "
                    "댓글 0개 삭제 "
                    f"{int(result.get('deleted_zero_comment_post_count', 0) or 0):,}건 · "
                    "⚠️ 이중판매 경고 "
                    f"{int(result.get('flagged_double_sale_warning_count', 0) or 0):,}건 · "
                    f"미노출 {int(result.get('no_band_exposure_count', 0) or 0):,}건 · "
                    f"실패 {int(result.get('failed_count', 0) or 0):,}건"
                )
            if result.get("sale_recovery") is True:
                return (
                    "판매 복구 "
                    f"{int(result.get('recovered_count', 0) or 0):,}건 · "
                    "번개장터 재노출 "
                    f"{int(result.get('bunjang_unhidden_count', 0) or 0):,}건 · "
                    "밴드 재등록 가능 "
                    f"{int(result.get('band_relisting_ready_count', 0) or 0):,}건 · "
                    f"실패 {int(result.get('failed_count', 0) or 0):,}건 · "
                    "번장 재노출 실패 "
                    f"{int(result.get('unhide_failed_count', 0) or 0):,}건"
                )
            matched_count = result.get("matched_count")
            scanned_rows = result.get("scanned_rows")
            if isinstance(matched_count, int) and isinstance(scanned_rows, int):
                visible_count = result.get("visible_count")
                hidden_count = result.get("hidden_count")
                summary = (
                    f"스캔 {scanned_rows}건 · 동기화 {matched_count}건 "
                    f"(노출 {visible_count if isinstance(visible_count, int) else 0} · "
                    f"숨김 {hidden_count if isinstance(hidden_count, int) else 0})"
                )
                for key, label in (
                    ("auto_linked_count", "자동연결"),
                    ("unregistered_count", "미등록"),
                    ("unconfirmed_count", "미확인"),
                    ("failed_count", "실패"),
                ):
                    count = result.get(key)
                    if isinstance(count, int) and count > 0:
                        summary += f" · {label} {count}건"
            else:
                changed = next(
                    (
                        result[key]
                        for key in (
                            "applied_count",
                            "changed_count",
                            "hidden_count",
                            "deleted_count",
                        )
                        if isinstance(result.get(key), int)
                    ),
                    0,
                )
                if not changed:
                    for key in ("os_marked_sold", "bunjang_hidden"):
                        value = result.get(key)
                        if isinstance(value, (list, tuple, set, frozenset)):
                            changed = max(changed, len(value))
                failed = result.get("failed_count", 0)
                skipped = result.get("skipped_count", 0)
                protected = int(result.get("sold_protected_count", 0) or 0)
                summary = f"완료 {changed}건 · 실패 {failed}건 · 건너뜀 {skipped}건"
                if protected > 0:
                    summary += f" · 판매완료 보호(숨김 유지) {protected}건"
            details = result.get("skipped_details", ())
            if isinstance(details, (tuple, list)) and details:
                reasons = list(
                    dict.fromkeys(
                        str(item.get("reason"))
                        for item in details
                        if isinstance(item, dict) and item.get("reason")
                    )
                )
                if reasons:
                    summary += "\n" + "\n".join(reasons)
            failures = result.get("failed", ())
            if isinstance(failures, (tuple, list)) and failures:
                errors = list(
                    dict.fromkeys(
                        str(item.get("error")).strip()
                        for item in failures
                        if isinstance(item, dict) and item.get("error")
                    )
                )
                if errors:
                    summary += "\n실패 사유:\n" + "\n".join(f"- {error}" for error in errors[:5])
            return summary
        if isinstance(result, (list, tuple, set)):
            return f"완료 · 결과 {len(result)}건"
        return f"작업 완료 · {result}"

    def prepare_shutdown(self) -> bool:
        """Wait only for local matrix reads; never block close on remote operations."""
        task = self._task
        if task is None:
            self.model.close()
            return True
        if not task.isRunning():
            task.completed.disconnect(self._finish_task)
            self._task = None
            self._task_action = ""
            self.model.close()
            return True
        if self._task_action != "load":
            return False
        task.wait()
        task.completed.disconnect(self._finish_task)
        self._task = None
        self._task_action = ""
        self.model.close()
        return True

    def has_running_task(self) -> bool:
        """Return whether a matrix load or bulk action is still executing."""
        return self._task is not None

    def cancel_running_task(self) -> bool:
        """Force-stop an active inventory matrix background task and restore UI controls."""
        task = self._task
        if task is None:
            return False
        self._task = None
        self._task_action = ""
        self._task_session_context = None
        try:
            task.completed.disconnect(self._finish_task)
        except Exception:
            pass
        try:
            task.progress.disconnect(self._show_progress)
        except Exception:
            pass
        if task.isRunning():
            task.requestInterruption()
            task.terminate()
            task.wait(1_500)
        self._set_progress_active(False)
        self._update_action_buttons()
        self.status_message.emit("진행 중이던 통합/플랫폼 작업을 강제 중지했습니다.")
        self.task_finished.emit()
        return True

    def closeEvent(self, event: QCloseEvent | None) -> None:
        if not self.prepare_shutdown():
            if event is not None:
                event.ignore()
            QMessageBox.information(
                self,
                "일괄 작업 진행 중",
                "번개장터 일괄 작업이 끝난 뒤 창을 닫아 주세요.",
            )
            return
        super().closeEvent(event)

def _changed_sku_ids(result: object) -> tuple[str, ...]:
    if not isinstance(result, Mapping):
        return ()
    for key in (
        "applied_sku_ids",
        "changed_sku_ids",
        "deleted_sku_ids",
        "hidden_sku_ids",
        "analyzed_sku_ids",
        "os_marked_sold",
    ):
        value = result.get(key)
        if isinstance(value, (list, tuple, set, frozenset)):
            return tuple(str(item) for item in value if str(item))
    return ()

__all__ = [
    "InventoryMatrixRow",
    "InventoryMatrixView",
    "InventorySortProxyModel",
    "InventoryTableModel",
]

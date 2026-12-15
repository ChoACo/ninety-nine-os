"""Cashflow liquidation HUD: AI Bunjang pricing and Band reservation channeling.

The screen never blocks the UI thread for remote work: Bunjang pushes and Band
reservation batches run inside :class:`_CashflowTask` workers and report through
``task_progress`` / ``task_finished``, matching the other mission-control views.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime

from PyQt6.QtCore import QDate, QSize, QThread, QTime, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDateEdit,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTabWidget,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.hud.theme import DARK_MONOCHROME_QSS
from nnos.hud.views.cashflow_band_mixin import CashflowBandMixin
from nnos.hud.views.cashflow_table_mixin import CashflowTableMixin
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    apply_unified_table_style,
    make_page_header,
    set_button_variant,
    style_caption,
    style_metric_value,
    style_progress_bar,
    style_surface_card,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)
from nnos.services.cashflow_service import (
    CashflowCandidate,
    CashflowPolicy,
    CashflowService,
)

ProgressReport = Callable[[int, int, str], None]
ProgressOperation = Callable[[ProgressReport], object]
ResultHandler = Callable[[object], None]

_PRESETS: tuple[tuple[str, str], ...] = (
    ("ALL_EXISTING", "전체 기존재고"),
    ("TOP20", "상위 20"),
    ("WINTER", "겨울 · 패딩"),
    ("HIGH_MAIN", "고가 · 주류"),
    ("LOW_BUNDLE", "저가 묶음"),
)
_COL_CHECK = 0
_COL_SKU = 1
_COL_TITLE = 2
_COL_BRAND = 3
_COL_SIZE = 4
_COL_TIER = 5
_COL_COST = 6
_COL_WEIGHT_COST = 7
_COL_CURRENT = 8
_COL_BUNJANG = 9
_COL_FLOOR = 10
_COL_PROFIT = 11
_COL_LIQUIDITY = 12
_COL_RATIONALE = 13
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}


def _parse_krw(text: str) -> int | None:
    cleaned = text.replace(",", "").replace("원", "").replace("₩", "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _fmt_krw(value: int) -> str:
    return f"{int(value):,}"


class _CashflowTask(QThread):
    """Run one remote/ledger batch without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(
        self,
        operation: ProgressOperation,
        parent: QWidget,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = None,
    ) -> None:
        super().__init__(parent)
        self._operation = operation
        self._session_coordinator = session_coordinator
        self._channel_scope = channel_scope

    def run(self) -> None:
        try:
            result = run_with_user_session(
                self._session_coordinator,
                self._channel_scope,
                lambda: self._operation(self.progress.emit),
            )
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class _CashflowLoadWorker(QThread):
    """Load liquidation candidates without blocking the HUD thread."""

    completed = pyqtSignal(int, bool, object, arguments=())

    def __init__(
        self,
        generation: int,
        operation: Callable[[], object],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self._generation = generation
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation()
        except Exception as exc:
            self.completed.emit(
                self._generation, False, f"{type(exc).__name__}: {exc}"
            )
        else:
            self.completed.emit(self._generation, True, result)


class CashflowLiquidationView(CashflowTableMixin, CashflowBandMixin, QWidget):
    """AI urgent-sale pricing plus one-click multi-channel liquidation."""

    skus_changed = pyqtSignal(object, arguments=())
    status_message = pyqtSignal(str, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())
    band_workspace_requested = pyqtSignal(arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._db = db
        self._repo = InventoryMatrixRepository(db)
        self._runtime = runtime
        self._service = CashflowService(db)
        self._candidates: list[CashflowCandidate] = []
        self._band_candidates: list[CashflowCandidate] = []
        self._all_band_candidates: list[CashflowCandidate] = []
        self._candidate_by_id: dict[str, CashflowCandidate] = {}
        self._band_candidate_by_id: dict[str, CashflowCandidate] = {}
        self._price_overrides: dict[str, tuple[int | None, int | None]] = {}
        self._selected_ids: set[str] = set()
        self._band_selected_ids: set[str] = set()
        self._preset = "ALL_EXISTING"
        self._updating_table = False
        self._task: _CashflowTask | None = None
        self._load_worker: _CashflowLoadWorker | None = None
        self._load_generation = 0
        self._pending_load: tuple[str, CashflowPolicy] | None = None
        self._band_load_worker: _CashflowLoadWorker | None = None
        self._band_load_generation = 0
        self._band_pending_refresh = False
        self._band_refresh_after_task = False
        self._band_auto_plan_requested = False
        self._task_handler: ResultHandler | None = None
        self._task_session_context: tuple[str, str] | None = None
        self._pending_band_match_candidates: list[object] | None = None
        self.setStyleSheet(DARK_MONOCHROME_QSS)
        self._build_ui()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)

        header = make_page_header("급매 현금화")
        self.status_label = style_caption(QLabel("대기"))
        header.layout().addWidget(self.status_label)
        root.addWidget(header)

        self.sub_tabs = QTabWidget()
        self.sub_tabs.addTab(self._build_bunjang_tab(), "⚡ 번개장터 급매")
        self.band_reservation_tab = self._build_band_tab()
        self.sub_tabs.addTab(self.band_reservation_tab, "🟢 네이버밴드 급매")
        self.sub_tabs.currentChanged.connect(self._on_subtab_changed)
        root.addWidget(self.sub_tabs, 1)


    def _build_bunjang_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)
        layout.addWidget(self._build_bunjang_policy_bar())
        layout.addLayout(self._build_kpi_row())
        layout.addLayout(self._build_preset_row())
        layout.addLayout(self._build_guard_row())
        layout.addWidget(self._build_table(), 1)
        layout.addWidget(self._build_action_bar("bunjang"))
        return tab

    def _build_band_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)
        layout.addWidget(self._build_band_toolbar())
        self._legacy_band_learning_controls = self._build_band_learning_row()
        layout.addLayout(self._build_band_kpi_row())
        layout.addWidget(self._build_band_table(), 1)
        layout.addWidget(self._build_action_bar("band"))
        return tab

    def _build_bunjang_policy_bar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        style_surface_card(card, "toolbarCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(12, 8, 12, 8)
        row.setSpacing(8)
        row.addWidget(self._field_label("컷오프"))
        self.cutoff_edit = QDateEdit()
        self.cutoff_edit.setCalendarPopup(True)
        self.cutoff_edit.setDisplayFormat("yyyy-MM-dd")
        self.cutoff_edit.setDate(QDate.currentDate())
        row.addWidget(self.cutoff_edit)
        self.cutoff_guard = QCheckBox("신규 사입 제외")
        self.cutoff_guard.setChecked(True)
        row.addWidget(self.cutoff_guard)
        row.addStretch(1)
        self.cutoff_edit.dateChanged.connect(lambda _value: self.reload())
        self.cutoff_guard.toggled.connect(lambda _value: self.reload())
        return card

    def _build_band_toolbar(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        style_surface_card(card, "toolbarCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(8)
        row.addWidget(self._field_label("예약 시각 (10분 단위)"))
        self.band_time_edit = QTimeEdit()
        self.band_time_edit.setMinimumWidth(122)
        self.band_time_edit.setDisplayFormat("HH:mm")
        self.band_time_edit.setTime(QTime(10, 0))
        self.band_time_edit.timeChanged.connect(self._snap_band_time)
        row.addWidget(self.band_time_edit)
        self.band_include_unlisted = QCheckBox("번장 미등록 포함")
        self.band_include_unlisted.setChecked(True)
        self.band_include_unlisted.toggled.connect(self._apply_band_candidate_filter)
        row.addWidget(self.band_include_unlisted)
        self.band_today_only_checkbox = QCheckBox("오늘 작업 60벌만 보기")
        self.band_today_only_checkbox.setChecked(False)
        self.band_today_only_checkbox.setToolTip(
            "오늘 1회차 예약 대상 상위 60벌(계정1 30 + 계정2 30)만 추려서 표시합니다."
        )
        self.band_today_only_checkbox.toggled.connect(
            self._apply_band_candidate_filter
        )
        row.addWidget(self.band_today_only_checkbox)
        round_info = QLabel("1회차 최대 60건 · 계정1 30 + 계정2 30")
        round_info.setProperty("role", "caption")
        row.addWidget(round_info)
        row.addStretch(1)
        self.band_auto_plan_button = QPushButton("🎯 오늘 60벌 자동 편성")
        set_button_variant(self.band_auto_plan_button, "primary")
        self.band_auto_plan_button.setToolTip(
            "판매완료 상품을 제외하고 신규·7일+ 재순환·보충 순으로 "
            "오늘 작업할 최대 60벌(계정1 30 + 계정2 30)을 자동 편성합니다."
        )
        self.band_auto_plan_button.clicked.connect(self._auto_plan_band_batch)
        row.addWidget(self.band_auto_plan_button)
        self.band_select_all_button = QPushButton("전체 선택")
        self.band_select_all_button.clicked.connect(
            lambda: self._set_band_all_checked(True)
        )
        row.addWidget(self.band_select_all_button)
        self.band_select_none_button = QPushButton("전체 해제")
        self.band_select_none_button.clicked.connect(
            lambda: self._set_band_all_checked(False)
        )
        row.addWidget(self.band_select_none_button)
        self.band_refresh_button = QPushButton("🔄 밴드 대상 갱신")
        self.band_refresh_button.clicked.connect(self._refresh_band_candidates)
        self.band_refresh_button.setVisible(False)
        return card

    def _build_kpi_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(9)
        self.kpi_target, self.kpi_target_value = self._kpi_card("번개 급매 대상")
        self.kpi_cash, self.kpi_cash_value = self._kpi_card("번개 예상 합계")
        self.kpi_profit, self.kpi_profit_value = self._kpi_card("예상 순수익")
        self.kpi_liquidity, self.kpi_liquidity_value = self._kpi_card("평균 유동성")
        for card in (self.kpi_target, self.kpi_cash, self.kpi_profit, self.kpi_liquidity):
            row.addWidget(card, 1)
        return row

    def _build_preset_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(self._field_label("프리셋"))
        self._preset_buttons: dict[str, QPushButton] = {}
        for key, label in _PRESETS:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setProperty("variant", "subtle")
            button.setFixedHeight(32)
            button.clicked.connect(
                lambda _checked=False, preset=key: self._set_preset(preset)
            )
            self._preset_buttons[key] = button
            row.addWidget(button)
        self._preset_buttons["ALL_EXISTING"].setChecked(True)
        row.addStretch(1)
        self.refresh_button = QPushButton("🔄 새로고침")
        self.refresh_button.setFixedHeight(32)
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        self.refresh_button.setVisible(False)
        return row

    def _build_guard_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(10)
        self.floor_guard = QCheckBox("최저 방어가 미만 차단")
        self.floor_guard.setChecked(True)
        row.addWidget(self.floor_guard)
        self.same_day_tag = QCheckBox("[당일발송] 태그")
        self.same_day_tag.setChecked(False)
        self.same_day_tag.setVisible(False)
        self.bundle_notice = QCheckBox("합배송 5,000원 문구")
        self.bundle_notice.setChecked(False)
        self.bundle_notice.setVisible(False)
        row.addStretch(1)
        self.select_all_button = QPushButton("전체 선택")
        self.select_all_button.setFixedHeight(30)
        self.select_all_button.clicked.connect(lambda: self._set_all_checked(True))
        row.addWidget(self.select_all_button)
        self.select_none_button = QPushButton("전체 해제")
        self.select_none_button.setFixedHeight(30)
        self.select_none_button.clicked.connect(lambda: self._set_all_checked(False))
        row.addWidget(self.select_none_button)
        return row




    def _build_table(self) -> QTableWidget:
        self.table = QTableWidget(0, 14)
        self.table.setHorizontalHeaderLabels(
            (
                "선택",
                "SKU",
                "상품",
                "브랜드",
                "사이즈",
                "등급",
                "사입가",
                "예상원가",
                "현재가",
                "번개 급매가",
                "최저방어가",
                "예상 수익",
                "유동성",
                "AI 급매 근거",
            )
        )
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.table.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection
        )
        self.table.setEditTriggers(
            QAbstractItemView.EditTrigger.DoubleClicked
            | QAbstractItemView.EditTrigger.SelectedClicked
            | QAbstractItemView.EditTrigger.EditKeyPressed
        )
        self.table.setWordWrap(False)
        self.table.setShowGrid(False)
        self.table.setIconSize(QSize(48, 48))
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(_COL_TITLE, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(_COL_RATIONALE, QHeaderView.ResizeMode.Stretch)
        header.setStretchLastSection(False)
        header.setMinimumSectionSize(56)
        for column, width in {
            _COL_CHECK: 34,
            _COL_SKU: 95,
            _COL_TITLE: 220,
            _COL_BRAND: 95,
            _COL_SIZE: 60,
            _COL_TIER: 68,
            _COL_COST: 76,
            _COL_WEIGHT_COST: 88,
            _COL_CURRENT: 82,
            _COL_BUNJANG: 86,
            _COL_FLOOR: 92,
            _COL_LIQUIDITY: 58,
            _COL_PROFIT: 88,
            _COL_RATIONALE: 210,
        }.items():
            self.table.setColumnWidth(column, width)
        self.table.setColumnHidden(_COL_COST, True)
        self.table.setColumnHidden(_COL_SKU, True)
        self.table.setSortingEnabled(True)
        apply_unified_table_style(self.table, with_thumbnails=True)
        self.table.cellChanged.connect(self._on_cell_changed)
        return self.table

    def _build_band_table(self) -> QTableWidget:
        self.band_table = QTableWidget(0, 11)
        self.band_table.setHorizontalHeaderLabels(
            (
                "선택",
                "SKU",
                "상품",
                "브랜드",
                "사이즈",
                "등급",
                "번개 현재가",
                "밴드 시작가",
                "예정 계정",
                "선정 근거",
                "로테이션 상태",
            )
        )
        self.band_table.verticalHeader().setVisible(False)
        self.band_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.band_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.band_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.band_table.setWordWrap(False)
        self.band_table.setShowGrid(False)
        self.band_table.setIconSize(QSize(48, 48))
        header = self.band_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setStretchLastSection(True)
        self.band_table.setSortingEnabled(True)
        for column, width in {
            0: 42,
            1: 105,
            2: 220,
            3: 110,
            4: 70,
            5: 80,
            6: 98,
            7: 98,
            8: 84,
            9: 230,
            10: 155,
        }.items():
            self.band_table.setColumnWidth(column, width)
        self.band_table.setColumnHidden(1, True)
        apply_unified_table_style(self.band_table, with_thumbnails=True)
        self.band_table.cellChanged.connect(self._on_band_cell_changed)
        return self.band_table

    def _build_action_bar(self, channel: str) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        style_surface_card(card, "toolbarCard")
        bar = QHBoxLayout(card)
        bar.setContentsMargins(10, 8, 10, 8)
        bar.setSpacing(8)

        action_label = style_caption(QLabel("대기"))
        bar.addWidget(action_label)
        progress = style_progress_bar(QProgressBar(), min_width=220)
        progress.setRange(0, 100)
        progress.setValue(0)
        progress.setVisible(False)
        bar.addWidget(progress)
        if channel == "bunjang":
            self.action_label = action_label
            self.progress = progress
        else:
            self.band_action_label = action_label
            self.band_progress = progress
        bar.addStretch(1)

        if channel == "bunjang":
            self.bunjang_button = QPushButton("⚡ 번개 급매 반영")
            self.bunjang_button.setFixedHeight(38)
            self.bunjang_button.clicked.connect(self._run_bunjang_only)
            bar.addWidget(self.bunjang_button)
            self.restore_button = QPushButton("↩ 번개 백업 복원")
            self.restore_button.setFixedHeight(38)
            self.restore_button.setProperty("variant", "subtle")
            self.restore_button.clicked.connect(self._run_restore)
            bar.addWidget(self.restore_button)
        else:
            self.band_button = QPushButton("🟢 이번 회차 밴드 예약 (최대 60건)")
            self.band_button.setFixedHeight(38)
            self.band_button.clicked.connect(self._run_band_only)
            bar.addWidget(self.band_button)
            self.band_solo_button = QPushButton("🟢 선택 상품 밴드 단독 직행")
            self.band_solo_button.setFixedHeight(38)
            self.band_solo_button.clicked.connect(self._run_band_solo)
            bar.addWidget(self.band_solo_button)
            self.copy_button = QPushButton("📋 밴드 문구 복사")
            self.copy_button.setFixedHeight(38)
            self.copy_button.clicked.connect(self._copy_band_copy)
            bar.addWidget(self.copy_button)
        return card

    @staticmethod
    def _field_label(text: str) -> QLabel:
        return style_caption(QLabel(text))

    def _kpi_card(self, title: str) -> tuple[QFrame, QLabel]:
        card = QFrame()
        card.setObjectName("card")
        style_surface_card(card, "kpiCard")
        layout = QVBoxLayout(card)
        layout.setContentsMargins(12, 8, 12, 8)
        layout.setSpacing(2)
        caption = style_caption(QLabel(title))
        value = style_metric_value(QLabel("-"))
        layout.addWidget(caption)
        layout.addWidget(value)
        return card, value

    # --------------------------------------------------------------- policy
    def current_policy(self) -> CashflowPolicy:
        cutoff = self.cutoff_edit.date().toString("yyyy-MM-dd")
        start = self.band_time_edit.time()
        return CashflowPolicy(
            cutoff_date_kst=cutoff,
            exclude_new_sourcing=self.cutoff_guard.isChecked(),
            band_start_hour_kst=int(start.hour()),
            band_start_minute_kst=(int(start.minute()) // 10) * 10,
            allow_below_floor=not self.floor_guard.isChecked(),
        )


    def _set_preset(self, preset: str) -> None:
        self._preset = preset
        for key, button in self._preset_buttons.items():
            button.setChecked(key == preset)
        self.reload()

    # -------------------------------------------------------------- loading
    def _on_refresh_clicked(self, *_args: object) -> None:
        self.reload()
        ts = datetime.now().strftime("%H:%M:%S")
        self.status_message.emit(f"급매 · 복구 후보 새로고침 요청 ({ts})")

    def reload(self, *_args: object, sync: bool = False) -> None:
        if self.has_running_task():
            return
        request = (self._preset, self.current_policy())
        if sync:
            self._load_generation += 1
            self._pending_load = None
            if self._load_worker is not None and self._load_worker.isRunning():
                self._load_worker.wait()
            self._load_worker = None
            self._load_candidates(*request)
            return
        if self._load_worker is not None and self._load_worker.isRunning():
            self._pending_load = request
            return
        self._start_candidate_load(*request)
        if self._all_band_candidates or self.band_reservation_tab.isVisible():
            self._refresh_band_candidates()

    def _reload_after_task(self) -> None:
        self.reload()

    def _fetch_candidates(
        self, preset: str, policy: CashflowPolicy
    ) -> Sequence[CashflowCandidate]:
        lister = getattr(self._runtime, "list_cashflow_candidates", None)
        if callable(lister):
            return lister(preset, policy)
        return self._service.list_candidates(preset, policy)

    def _start_candidate_load(self, preset: str, policy: CashflowPolicy) -> None:
        self._load_generation += 1
        generation = self._load_generation
        worker = _CashflowLoadWorker(
            generation,
            lambda: self._fetch_candidates(preset, policy),
            self,
        )
        worker.completed.connect(self._on_candidates_loaded)
        worker.finished.connect(worker.deleteLater)
        self._load_worker = worker
        worker.start()

    def _on_candidates_loaded(
        self, generation: int, succeeded: bool, result: object
    ) -> None:
        if generation != self._load_generation:
            return
        self._load_worker = None
        pending = self._pending_load
        self._pending_load = None
        if pending is not None:
            self._start_candidate_load(*pending)
            return
        if succeeded:
            candidates = result
        else:
            self.status_message.emit(f"급매 후보 조회 실패: {result}")
            candidates = []
        self._set_candidates(candidates)

    def _load_candidates(
        self,
        preset: str | None = None,
        policy: CashflowPolicy | None = None,
    ) -> None:
        selected_preset = preset or self._preset
        selected_policy = policy or self.current_policy()
        try:
            candidates = self._fetch_candidates(selected_preset, selected_policy)
        except Exception as exc:
            self.status_message.emit(f"급매 후보 조회 실패: {exc}")
            candidates = []
        self._set_candidates(candidates)

    def _set_candidates(self, candidates: object) -> None:
        if not isinstance(candidates, Sequence):
            candidates = []
        self._candidates = candidates
        self._candidate_by_id = {item.sku_id: item for item in candidates}
        self._price_overrides = {
            sku_id: value
            for sku_id, value in self._price_overrides.items()
            if sku_id in self._candidate_by_id
        }
        self._selected_ids = {
            item.sku_id for item in candidates
        }
        self._render_table()
        self._update_kpis()








    # ------------------------------------------------------------- selection

















    # ---------------------------------------------------------------- actions
    def has_running_task(self) -> bool:
        return self._task is not None and self._task.isRunning()

    def cancel_running_task(self) -> bool:
        task = self._task
        if task is None or not task.isRunning():
            return False
        try:
            task.requestInterruption()
            if not task.wait(300):
                task.terminate()
                task.wait(1_000)
        except Exception:
            pass
        self._on_task_closed()
        self.status_label.setText("중지됨")
        self.status_message.emit("⏹ 진행 중인 예약/급매 작업을 강제 중지했습니다.")
        return True


    def _require_runtime(self) -> object | None:
        if self._runtime is None:
            self.status_message.emit("런타임 서비스가 연결되지 않았습니다.")
            return None
        return self._runtime

    def _confirm(self, title: str, summary: str) -> bool:
        answer = QMessageBox.question(
            self,
            title,
            summary,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _bunjang_confirm_summary(
        self, items: Sequence[CashflowCandidate]
    ) -> str:
        policy = self.current_policy()
        bunjang_total = sum(
            int(item.recommended_bunjang_price_krw or 0)
            for item in items
            if item.bunjang_eligible
        )
        return (
            f"선택 {len(items)}건의 번개장터 급매 가격·제목을 반영합니다.\n"
            f"번개 예상 합계: ₩{bunjang_total:,}\n"
            "손실 가드(최저 방어가 미만 차단): "
            f"{'해제' if policy.allow_below_floor else '사용'}\n\n"
            "계속하시겠습니까?"
        )


    def _run_bunjang_only(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = [
            item for item in self.selected_candidates() if item.bunjang_eligible
        ]
        if not items:
            self.status_message.emit("급매 처리할 상품을 선택해 주세요.")
            return
        if not self._confirm("번개 급매 반영", self._bunjang_confirm_summary(items)):
            return
        policy = self.current_policy()
        command = getattr(runtime, "apply_and_push_bunjang_urgent", None)
        if not callable(command):
            self.status_message.emit("번개 급매 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번개 급매 반영 중...",
            lambda report: command(
                items,
                add_same_day_tag=self.same_day_tag.isChecked(),
                add_bundle_notice=self.bundle_notice.isChecked(),
                allow_below_floor=policy.allow_below_floor,
                policy=policy,
                progress_callback=report,
            ),
            self._finish_bunjang,
            progress_label="번개 급매 반영 중...",
            session_context=("bunjang", "default"),
        )



    def _run_restore(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = [
            item for item in self.selected_candidates() if item.bunjang_eligible
        ]
        if not items:
            self.status_message.emit("복원할 상품을 선택해 주세요.")
            return
        summary = (
            f"선택 {len(items):,}건의 번개 가격·제목·설명을 급매 이전 백업으로 "
            "복원합니다.\n[당일발송] 태그와 급매 문구는 제거됩니다.\n\n계속할까요?"
        )
        if not self._confirm("번개 백업 복원", summary):
            return
        command = getattr(runtime, "restore_and_push_bunjang_backup", None)
        if not callable(command):
            self.status_message.emit("백업 복원 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번개 백업 복원 중...",
            lambda report: command(
                [item.sku_id for item in items],
                progress_callback=report,
            ),
            self._finish_restore,
            progress_label="번개 백업 복원 중...",
        )











    # ------------------------------------------------------------- task glue
    def _start_task(
        self,
        label: str,
        operation: ProgressOperation,
        handler: ResultHandler,
        *,
        progress_label: str,
        session_context: tuple[str, str] | None = None,
    ) -> None:
        if self.has_running_task():
            self.status_message.emit("이미 급매 작업이 진행 중입니다.")
            return
        self.status_label.setText(label)
        for action_label, progress in (
            (self.action_label, self.progress),
            (self.band_action_label, self.band_progress),
        ):
            progress.setVisible(True)
            apply_progress_state(
                progress,
                0,
                0,
                progress_label,
                status_label=action_label,
                indeterminate=True,
            )
        self._set_actions_enabled(False)
        scope = str(session_context[0]).strip().lower() if session_context else 'band'
        task = _CashflowTask(
            operation,
            self,
            session_coordinator=getattr(self._runtime, "session_coordinator", None),
            channel_scope=scope,
        )
        task.progress.connect(self._on_task_progress)
        task.completed.connect(self._on_task_completed)
        task.finished.connect(self._on_task_closed)
        self._task = task
        self._task_handler = handler
        self._task_session_context = session_context
        task.start()

    def _set_actions_enabled(self, enabled: bool) -> None:
        for widget in (
            self.band_match_button,
            self.band_learning_button,
            self.band_daily_button,
            self.bunjang_button,
            self.band_button,
            self.band_solo_button,
            self.restore_button,
            self.copy_button,
            self.refresh_button,
            self.band_auto_plan_button,
            self.band_refresh_button,
            self.band_select_all_button,
            self.band_select_none_button,
            self.select_all_button,
            self.select_none_button,
        ):
            widget.setEnabled(enabled)

    def _on_task_progress(self, current: int, total: int, label: str) -> None:
        for action_label, progress in (
            (self.action_label, self.progress),
            (self.band_action_label, self.band_progress),
        ):
            apply_progress_state(
                progress,
                current,
                total,
                label or "진행 중",
                status_label=action_label,
            )
        self.task_progress.emit(current, total, label)

    def _on_task_completed(self, succeeded: bool, result: object) -> None:
        if succeeded:
            handler = self._task_handler
            self._task_handler = None
            if handler is not None:
                handler(result)
        else:
            self.status_label.setText("실패")
            error_text = str(result)
            self.status_message.emit(f"급매 작업 실패: {error_text}")
            context = self._task_session_context
            if context is not None and self._runtime is not None:
                channel, account = context
                if channel == "band" and "slot2" in error_text.casefold():
                    account = "slot2"
                prompt_open_failed_session(
                    self,
                    self._runtime,
                    channel=channel,
                    account=account,
                    title="급매 작업 실패",
                    error_text=error_text,
                )
        self.task_finished.emit()

    def _on_task_closed(self) -> None:
        self._task = None
        self._task_handler = None
        self._task_session_context = None
        for action_label, progress in (
            (self.action_label, self.progress),
            (self.band_action_label, self.band_progress),
        ):
            progress.setVisible(False)
            progress.setRange(0, 100)
            progress.setValue(0)
            action_label.setText("대기")
        self._set_actions_enabled(True)
        if self.status_label.text().startswith("번개") or self.status_label.text().startswith(
            "밴드"
        ):
            self.status_label.setText("완료")
        pending_candidates = self._pending_band_match_candidates
        self._pending_band_match_candidates = None
        if pending_candidates:
            self._show_band_match_dialog(pending_candidates)
        if self._band_refresh_after_task:
            self._band_refresh_after_task = False
            self._refresh_band_candidates()

    @staticmethod
    def _changed_ids(result: object) -> list[str]:
        if not isinstance(result, dict):
            return []
        raw = result.get("skus_changed")
        if raw is None:
            raw = result.get("applied_sku_ids")
        if raw is None:
            raw = result.get("local_applied_sku_ids", ())
        if isinstance(raw, (list, tuple)):
            return [str(item) for item in raw if str(item)]
        return []

    def _finish_bunjang(self, result: object) -> None:
        self._reload_after_task()
        changed = self._changed_ids(result)
        if changed:
            self.skus_changed.emit(changed)
        if isinstance(result, dict):
            if int(result.get("failed_count", 0) or 0) > 0:
                if self._runtime is not None:
                    prompt_open_failed_session(
                        self,
                        self._runtime,
                        channel="bunjang",
                        title="번개 급매 일부 실패",
                        error_text=f"실패 {result.get('failed_count', 0)}건",
                    )
            else:
                self._mark_session_verified("bunjang", "default")
            self.status_label.setText("번개 완료")
            self.status_message.emit(
                "번개 급매 반영 완료 · "
                f"적용 {result.get('applied_count', 0)}건 · "
                f"차단 {result.get('blocked_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건"
            )

    def _finish_band(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            failed_count = int(result.get("failed_count", 0) or 0)
            if failed_count > 0:
                raw_failed = result.get("failed", ())
                unique_reasons: list[str] = []
                if isinstance(raw_failed, (list, tuple)):
                    for entry in raw_failed:
                        reason = (
                            str(entry.get("error") or entry.get("reason") or "").strip()
                            if isinstance(entry, dict)
                            else str(entry).strip()
                        )
                        if reason and reason not in unique_reasons:
                            unique_reasons.append(reason)
                        if len(unique_reasons) >= 3:
                            break
                for msg in result.get("messages", ()) or ():
                    text = str(msg or "").strip()
                    if text and text not in unique_reasons and len(unique_reasons) < 4:
                        unique_reasons.append(text)
                error_text = (
                    " / ".join(unique_reasons)
                    if unique_reasons
                    else f"실패 {failed_count}건"
                )
                if result.get("delegated"):
                    dialog_title = (
                        "원격 허브 밴드 예약 실패"
                        if int(result.get("queued_count", 0) or 0) == 0
                        else "원격 허브 밴드 예약 일부 실패"
                    )
                    QMessageBox.warning(
                        self,
                        dialog_title,
                        f"24시간 노트북 허브 실행 결과: 실패 {failed_count}건\n\n"
                        f"원인:\n{error_text}\n\n"
                        "상세 로그는 모바일 PWA → 관제 → [허브 로그]에서 확인할 수 있습니다.",
                    )
                elif self._runtime is not None:
                    prompt_open_failed_session(
                        self,
                        self._runtime,
                        channel="band",
                        account=(
                            "slot2" if "slot2" in error_text.casefold() else "default"
                        ),
                        title="밴드 예약 실패"
                        if int(result.get("queued_count", 0) or 0) == 0
                        else "밴드 예약 일부 실패",
                        error_text=error_text,
                    )
            else:
                queued = result.get("queued", ())
                accounts = {
                    str(item.get("account_id") or "default")
                    for item in queued
                    if isinstance(item, dict)
                }
                for account in accounts or {"default"}:
                    self._mark_session_verified("band", account)
            self._band_refresh_after_task = True
            queued = result.get("queued", ())
            changed = [
                str(item.get("sku_id", ""))
                for item in queued
                if isinstance(item, dict) and item.get("sku_id")
            ]
            if changed:
                self.skus_changed.emit(changed)
            accounts: dict[str, int] = {}
            for item in queued:
                if isinstance(item, dict):
                    account = str(item.get("account_id") or "default")
                    accounts[account] = accounts.get(account, 0) + 1
            account_text = " · ".join(
                f"{account} {count}건" for account, count in accounts.items()
            )
            self.status_label.setText("밴드 완료")
            self.status_message.emit(
                "밴드 예약 완료 · "
                f"등록 {result.get('queued_count', 0)}건 · "
                f"{account_text or '계정 미배정'} · "
                f"이미 채널링 {len(result.get('already_channeled', ()))}건 · "
                f"차단 {result.get('blocked_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건 · "
                f"{result.get('days_span', 0)}일 배분"
            )


    def _finish_restore(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            changed = [str(item) for item in result.get("restored_sku_ids", ())]
            if changed:
                self.skus_changed.emit(changed)
            self.status_label.setText("복원 완료")
            self.status_message.emit(
                "번개 백업 복원 완료 · "
                f"복원 {result.get('restored_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건 · "
                f"실패 {result.get('failed_count', 0)}건"
            )


__all__ = ["CashflowLiquidationView"]

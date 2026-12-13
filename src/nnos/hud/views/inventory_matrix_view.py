"""Virtualized, searchable Bunjang inventory management matrix."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from PyQt6.QtCore import QModelIndex, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTableView,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku
from nnos.domain.enums import SkuState
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.hud.theme import DARK_MONOCHROME_QSS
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
    apply_unified_table_style,
    make_page_header,
)
from nnos.intelligence.band_channel_recommender import BandChannelRecommender
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    PAGE_SIZE,
    InventoryMatrixFilters,
    InventoryMatrixRepository,
    SortDirection,
)


class InventoryMatrixView(BandSessionTabMixin, SoldReconcileTabMixin, QWidget):
    """Inventory matrix screen with debounced filters and worker-backed actions."""

    open_integrated_requested = pyqtSignal(str, arguments=())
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
        """Transfer the existing Bunjang listing panel to its channel hub."""
        panel = self._take_session_tab(self.bunjang_session_tab)
        panel.setVisible(True)
        return panel

    def take_band_session_tab(self) -> QWidget:
        """Transfer the existing Band sales scanner to its channel hub."""
        return self._take_session_tab(self.band_session_tab)

    def _build_all_session_tab(self) -> QWidget:
        tab = QWidget()
        root = QVBoxLayout(tab)
        root.setContentsMargins(0, 8, 0, 0)
        root.setSpacing(8)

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
        second_bar.addStretch(1)
        self.count_label = QLabel("총 0건 / 선택 0건")
        second_bar.addWidget(self.count_label)
        root.addLayout(second_bar)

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
        horizontal_header.setStretchLastSection(True)
        horizontal_header.setSectionsClickable(True)
        horizontal_header.setSortIndicatorShown(True)
        horizontal_header.setSortIndicator(14, Qt.SortOrder.DescendingOrder)
        for column, width in {
            0: 42,
            1: 54,
            2: 90,
            3: 250,
            4: 105,
            5: 115,
            6: 95,
            7: 136,
            8: 100,
            9: 85,
            10: 100,
            11: 110,
            12: 75,
            13: 100,
            14: 125,
            15: 220,
            16: 150,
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
        root.addWidget(self.table, 1)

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
        root.addLayout(pagination)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(False)
        root.addWidget(self.progress)
        actions = QHBoxLayout()
        self._action_buttons: list[QPushButton] = []
        self._add_action(actions, "💰 판매 확정", self._run_sale)
        optimization_button = QPushButton("📊 가격·노출 관리")
        optimization_button.clicked.connect(self.optimization_requested.emit)
        actions.addWidget(optimization_button)
        actions.addStretch(1)
        root.addLayout(actions)
        return tab

    def _build_bunjang_session_tab(self) -> QWidget:
        """Bunjang-only session that reuses the shared matrix read model."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)

        header_bar = QHBoxLayout()
        self.bunjang_session_search = QComboBox()
        self.bunjang_session_search.setEditable(True)
        self.bunjang_session_search.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.bunjang_session_search.setPlaceholderText(
            "번개장터 상품명 · 브랜드 · PID 검색"
        )
        search_line = self.bunjang_session_search.lineEdit()
        if search_line is not None:
            search_line.setPlaceholderText("번개장터 상품명 · 브랜드 · PID 검색")
        self._bunjang_session_debounce = QTimer(self)
        self._bunjang_session_debounce.setSingleShot(True)
        self._bunjang_session_debounce.setInterval(200)
        self._bunjang_session_debounce.timeout.connect(self._reload_bunjang_session)
        if search_line is not None:
            search_line.textChanged.connect(self._bunjang_session_debounce.start)
        header_bar.addWidget(self.bunjang_session_search, 1)
        self.bunjang_session_count_label = QLabel("번개장터 연동 0벌")
        header_bar.addWidget(self.bunjang_session_count_label)
        layout.addLayout(header_bar)

        self.bunjang_session_model = InventoryTableModel(self)
        self.bunjang_session_proxy = InventorySortProxyModel(self)
        self.bunjang_session_proxy.setSourceModel(self.bunjang_session_model)
        self.bunjang_session_proxy.setSortRole(Qt.ItemDataRole.UserRole)
        self.bunjang_session_table = QTableView()
        self.bunjang_session_table.setModel(self.bunjang_session_proxy)
        apply_unified_table_style(self.bunjang_session_table, with_thumbnails=True)
        self.bunjang_session_table.setSortingEnabled(False)
        self.bunjang_session_table.setAlternatingRowColors(True)
        self.bunjang_session_table.setSelectionBehavior(
            QTableView.SelectionBehavior.SelectRows
        )
        self.bunjang_session_table.setSelectionMode(
            QTableView.SelectionMode.ExtendedSelection
        )
        self.bunjang_session_table.doubleClicked.connect(
            self._open_bunjang_session_dialog
        )
        vertical_header = self.bunjang_session_table.verticalHeader()
        horizontal_header = self.bunjang_session_table.horizontalHeader()
        if vertical_header is None or horizontal_header is None:
            raise RuntimeError("번개장터 세션 테이블 헤더를 만들지 못했습니다.")
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(40)
        horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        horizontal_header.setStretchLastSection(True)
        horizontal_header.setSectionsClickable(True)
        horizontal_header.setSortIndicatorShown(True)
        horizontal_header.setSortIndicator(14, Qt.SortOrder.DescendingOrder)
        horizontal_header.sectionClicked.connect(self._bunjang_header_section_clicked)
        for column, width in {
            0: 42,
            1: 54,
            3: 270,
            7: 136,
            10: 90,
            14: 170,
            15: 180,
        }.items():
            self.bunjang_session_table.setColumnWidth(column, width)
        layout.addWidget(self.bunjang_session_table, 1)

        bj_pagination = QHBoxLayout()
        self.bunjang_first_page_button = QPushButton("⏮ 처음")
        self.bunjang_first_page_button.clicked.connect(lambda: self._go_to_bunjang_page(1))
        self.bunjang_prev_page_button = QPushButton("◀ 이전")
        self.bunjang_prev_page_button.clicked.connect(
            lambda: self._go_to_bunjang_page(self._bunjang_page - 1)
        )
        self.bunjang_page_label = QLabel("0 / 0 페이지 (총 0벌 중 0~0)")
        self.bunjang_page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.bunjang_next_page_button = QPushButton("다음 ▶")
        self.bunjang_next_page_button.clicked.connect(
            lambda: self._go_to_bunjang_page(self._bunjang_page + 1)
        )
        self.bunjang_last_page_button = QPushButton("끝 ⏭")
        self.bunjang_last_page_button.clicked.connect(
            lambda: self._go_to_bunjang_page(self._bunjang_page_count())
        )
        for ctrl in (
            self.bunjang_first_page_button,
            self.bunjang_prev_page_button,
            self.bunjang_page_label,
            self.bunjang_next_page_button,
            self.bunjang_last_page_button,
        ):
            bj_pagination.addWidget(ctrl, 1 if ctrl is self.bunjang_page_label else 0)
        layout.addLayout(bj_pagination)

        actions = QHBoxLayout()
        for text, callback in (
            ("📤 선택 번개 수정 반영", self._run_push),
            ("👁 선택 숨김", lambda ids: self._run_hidden(ids, True)),
            ("👁‍🗨 선택 숨김 해제", lambda ids: self._run_hidden(ids, False)),
        ):
            button = QPushButton(text)
            button.setProperty(
                "variant",
                "danger" if "삭제" in text else "primary" if "반영" in text else "subtle",
            )
            button.clicked.connect(
                lambda _checked=False, action=callback: action(
                    self.bunjang_session_model.checked_sku_ids
                )
            )
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)
        return tab

    def _on_session_tab_changed(self, index: int) -> None:
        current = self.session_tabs.widget(index)
        if current is self.bunjang_session_tab:
            self._reload_bunjang_session()
        elif current is self.band_session_tab:
            self._refresh_band_sold_table()
        elif current is self.sold_reconcile_tab:
            self._reload_sold_reconcile_tab()

    def _bunjang_page_count(self) -> int:
        return max(1, (self._bunjang_total_rows + PAGE_SIZE - 1) // PAGE_SIZE)

    def _go_to_bunjang_page(self, page: int) -> None:
        target = min(max(1, page), self._bunjang_page_count())
        if target == self._bunjang_page:
            return
        self._bunjang_page = target
        self._reload_bunjang_session()

    def _update_bunjang_pagination(self) -> None:
        pages = self._bunjang_page_count()
        total = self._bunjang_total_rows
        start = (self._bunjang_page - 1) * PAGE_SIZE + 1 if total else 0
        end = min(self._bunjang_page * PAGE_SIZE, total)
        self.bunjang_page_label.setText(
            f"{self._bunjang_page if total else 0} / {pages if total else 0} 페이지 "
            f"(총 {total:,}벌 중 {start:,}~{end:,})"
        )
        self.bunjang_first_page_button.setEnabled(self._bunjang_page > 1 and total > 0)
        self.bunjang_prev_page_button.setEnabled(self._bunjang_page > 1 and total > 0)
        self.bunjang_next_page_button.setEnabled(self._bunjang_page < pages and total > 0)
        self.bunjang_last_page_button.setEnabled(self._bunjang_page < pages and total > 0)

    def _bunjang_header_section_clicked(self, section: int) -> None:
        sort_by = _SORT_BY_COLUMN.get(section)
        if sort_by is None:
            return
        if sort_by == self._bunjang_sort_by:
            self._bunjang_sort_dir = "ASC" if self._bunjang_sort_dir == "DESC" else "DESC"
        else:
            self._bunjang_sort_by = sort_by
            self._bunjang_sort_dir = "ASC"
        self._bunjang_page = 1
        header = self.bunjang_session_table.horizontalHeader()
        if header is not None:
            header.setSortIndicator(
                section,
                Qt.SortOrder.AscendingOrder
                if self._bunjang_sort_dir == "ASC"
                else Qt.SortOrder.DescendingOrder,
            )
        self._reload_bunjang_session()

    def _reload_bunjang_session(self) -> None:
        filters = InventoryMatrixFilters(
            search=self.bunjang_session_search.currentText().strip(),
            operating_status="ACTIVE_ONLY",
        )
        try:
            rows, total = self._repo.list_page(
                filters,
                page=self._bunjang_page,
                page_size=PAGE_SIZE,
                sort_by=self._bunjang_sort_by,
                sort_dir=self._bunjang_sort_dir,
            )
        except Exception as exc:
            self._bunjang_total_rows = 0
            self.bunjang_session_model.set_rows([])
            self._update_bunjang_pagination()
            self.bunjang_session_count_label.setText(f"번개장터 조회 실패: {exc}")
            return
        self._bunjang_total_rows = total
        pages = self._bunjang_page_count()
        if self._bunjang_page > pages:
            self._bunjang_page = pages
        self.bunjang_session_model.set_rows(rows)
        self._update_bunjang_pagination()
        self.bunjang_session_count_label.setText(
            f"번개장터 운영 {total:,}벌 · 현재 페이지 {len(rows):,}벌"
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
        layout.addWidget(QLabel(label))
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
        return InventoryMatrixFilters(**values)

    def reload(self, *_args: object) -> None:
        self._initial_load_done = True
        if self._task is not None:
            self._reload_pending = True
            return
        if self.session_tabs.currentWidget() is self.sold_reconcile_tab:
            self._reload_sold_reconcile_tab()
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
        self._task = task
        self._task_action = action
        self._task_session_context = session_context
        self.progress.setVisible(action != "load")
        if action != "load":
            self.progress.setRange(0, 100)
            self.progress.setValue(0)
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
            self.progress.setVisible(False)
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
            self.progress.setVisible(False)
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
        self.progress.setVisible(False)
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

    def _show_progress(self, completed: int, total: int, label: str) -> None:
        self.task_progress.emit(completed, total, label)
        self.progress.setRange(0, max(1, total))
        self.progress.setValue(min(completed, max(1, total)))
        self.progress.setFormat(f"{label} · {completed}/{total}")

    def reset_filters(self) -> None:
        self.search.setCurrentText("")
        for combo in self._filter_widgets.values():
            combo.setCurrentIndex(0)
        self.reload()

    def _filters_changed(self, *_args: object) -> None:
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
        self.count_label.setText(
            f"총 {self._total_rows:,}벌 / 선택 {len(self.model.checked_sku_ids):,}벌"
        )
        self._sync_select_all_checkbox()
        self._update_action_buttons()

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
        ):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(idle)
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

    def _open_bunjang_session_dialog(self, proxy_index: QModelIndex) -> None:
        source_index = self.bunjang_session_proxy.mapToSource(proxy_index)
        if source_index.isValid():
            self.open_integrated_requested.emit(
                self.bunjang_session_model.rows[source_index.row()].sku_id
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
        self._launch(
            "번개 리스트 동기화 중…",
            lambda _report: command(),
            session_context=("bunjang", "default"),
        )

    def _run_sale(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        price, accepted = QInputDialog.getInt(
            self,
            "판매 확정 · 실거래가 기록",
            f"선택한 {len(ids)}벌에 적용할 최종 실거래가",
            1_000,
            1,
            100_000_000,
            1_000,
        )
        if not accepted:
            return
        command = self._command("record_manual_sale_outcome")
        if command is None:
            QMessageBox.warning(self, "서비스 미연결", "판매 확정 서비스가 연결되지 않았습니다.")
            return

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            applied: list[str] = []
            failed: list[dict[str, str]] = []
            for index, sku_id in enumerate(ids, start=1):
                try:
                    command(sku_id, price, "BUNJANG", "")
                    applied.append(sku_id)
                except Exception as exc:
                    failed.append({"sku_id": sku_id, "error": str(exc)})
                report(index, len(ids), sku_id)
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
        self.progress.setFormat(title)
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
            analyzed: list[str] = []
            failed: list[dict[str, str]] = []
            for index, sku_id in enumerate(ids, start=1):
                try:
                    command((sku_id,))
                    analyzed.append(sku_id)
                except Exception as exc:
                    failed.append({"sku_id": sku_id, "error": f"{type(exc).__name__}: {exc}"})
                report(index, len(ids), sku_id)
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

        def operation(_report: Callable[[int, int, str], None]) -> object:
            adjustment: dict[str, int | float] = (
                {"amount_krw": amount.value()}
                if amount_mode.isChecked()
                else {"percent": percent.value()}
            )
            return command(list(ids), progress_callback=_report, **adjustment)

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
                summary = f"완료 {changed}건 · 실패 {failed}건 · 건너뜀 {skipped}건"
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
            self.bunjang_session_model.close()
            return True
        if not task.isRunning():
            task.completed.disconnect(self._finish_task)
            self._task = None
            self._task_action = ""
            self.model.close()
            self.bunjang_session_model.close()
            return True
        if self._task_action != "load":
            return False
        task.wait()
        task.completed.disconnect(self._finish_task)
        self._task = None
        self._task_action = ""
        self.model.close()
        self.bunjang_session_model.close()
        return True

    def has_running_task(self) -> bool:
        """Return whether a matrix load or bulk action is still executing."""
        return self._task is not None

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

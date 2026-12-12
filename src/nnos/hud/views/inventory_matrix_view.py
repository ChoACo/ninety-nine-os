"""Virtualized, searchable Bunjang inventory management matrix."""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

from PyQt6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThread,
    QTimer,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QCloseEvent,
    QColor,
    QImage,
    QImageReader,
    QKeySequence,
    QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QSpinBox,
    QTableView,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import KST
from nnos.domain.normalization import normalize_exact_match_title
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.hud.theme import (
    DARK_MONOCHROME_QSS,
    MUTED,
    SUCCESS,
    WARNING,
    status_color,
    status_label,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    PAGE_SIZE,
    InventoryMatrixFilters,
    InventoryMatrixRepository,
    InventoryMatrixRow,
    SortDirection,
)

_HEADERS = (
    "선택",
    "사진",
    "PID",
    "상품명",
    "브랜드",
    "카테고리",
    "성별/사이즈",
    "3-Tier · 등급",
    "상품 상태",
    "시즌",
    "현재가",
    "AI추천가",
    "노출",
    "동기화",
    "등록일/경과",
    "조회/일평균 · 찜",
)
_SORT_BY_COLUMN = {
    2: "PID",
    3: "상품명",
    4: "브랜드",
    5: "카테고리",
    6: "성별/사이즈",
    7: "3-Tier · 등급",
    8: "상품 상태",
    9: "시즌",
    10: "현재가",
    11: "AI추천가",
    12: "노출",
    13: "동기화",
    14: "등록일/경과",
    15: "조회/일평균 · 찜",
}
_INVALID_INDEX = QModelIndex()
_TIER_LABELS = {"NON_MAINSTREAM": "비주류", "MAINSTREAM": "주류", "HIGH_END": "고가"}
_BAND_SOLD_HEADERS = (
    "선택",
    "계정",
    "판정 상태",
    "낙찰가",
    "게시물 제목",
    "댓글 수",
    "낙찰·최근 댓글",
    "매칭 OS 상품",
    "매칭 근거",
    "게시일",
)
_BAND_DAILY_HEADERS = (
    "날짜",
    "판매 건수",
    "낙찰 확정",
    "입찰 후보",
    "판매 금액 합계",
    "판매 상품 내역",
)
_BAND_STATUS_ORDER = {
    "낙찰 확정": 0,
    "입찰 후보": 1,
    "판매확정 완료": 2,
    "진행중": 3,
}
_BAND_STATUS_BACKGROUNDS = {
    "낙찰 확정": QColor(16, 185, 129, 52),
    "입찰 후보": QColor(245, 158, 11, 52),
    "판매확정 완료": QColor(71, 85, 105, 64),
}


class InventoryTableModel(QAbstractTableModel):
    """Small Python row store presented through Qt's virtualized table API."""

    thumbnail_loaded = pyqtSignal(str, object, arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[InventoryMatrixRow] = []
        self._checked: set[str] = set()
        self._thumbnails: OrderedDict[str, QPixmap] = OrderedDict()
        self._thumbnail_limit = 1_000
        self._pending_thumbnails: set[str] = set()
        self._thumbnail_executor = ThreadPoolExecutor(
            max_workers=3, thread_name_prefix="nnos-matrix-thumbnail"
        )
        self.thumbnail_loaded.connect(self._cache_thumbnail)

    @property
    def rows(self) -> tuple[InventoryMatrixRow, ...]:
        return tuple(self._rows)

    @property
    def checked_sku_ids(self) -> tuple[str, ...]:
        return tuple(row.sku_id for row in self._rows if row.sku_id in self._checked)

    def set_rows(self, rows: list[InventoryMatrixRow]) -> None:
        self.beginResetModel()
        self._rows = rows
        available = {row.sku_id for row in rows}
        self._checked.intersection_update(available)
        self.endResetModel()

    def set_checked_sku_ids(self, sku_ids: Sequence[str], *, checked: bool) -> None:
        """Select or deselect a batch of rows without rebuilding the whole model."""
        requested = {str(sku_id) for sku_id in sku_ids if str(sku_id)}
        if not requested:
            return
        if checked:
            changed = requested - self._checked
            self._checked.update(requested)
        else:
            changed = requested & self._checked
            self._checked.difference_update(requested)
        if not changed or not self._rows:
            return
        top = self.index(0, 0)
        bottom = self.index(len(self._rows) - 1, 0)
        self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.CheckStateRole])

    def update_rows(
        self, rows: list[InventoryMatrixRow], requested_ids: Sequence[str]
    ) -> None:
        """Merge freshly read rows for only the SKUs touched by one ledger event."""
        requested = {str(sku_id) for sku_id in requested_ids if str(sku_id)}
        if not requested:
            return
        incoming = {row.sku_id: row for row in rows}
        for row_index in range(len(self._rows) - 1, -1, -1):
            row = self._rows[row_index]
            if row.sku_id in requested and row.sku_id not in incoming:
                self.beginRemoveRows(_INVALID_INDEX, row_index, row_index)
                del self._rows[row_index]
                self.endRemoveRows()
        existing = {row.sku_id: index for index, row in enumerate(self._rows)}
        changed_rows: list[int] = []
        appended: list[InventoryMatrixRow] = []
        for row in rows:
            existing_index = existing.get(row.sku_id)
            if existing_index is None:
                appended.append(row)
            elif self._rows[existing_index] != row:
                self._rows[existing_index] = row
                changed_rows.append(existing_index)
        for row_index in changed_rows:
            self.dataChanged.emit(
                self.index(row_index, 0),
                self.index(row_index, len(_HEADERS) - 1),
            )
        if appended:
            start = len(self._rows)
            self.beginInsertRows(_INVALID_INDEX, start, start + len(appended) - 1)
            self._rows.extend(appended)
            self.endInsertRows()

    def rowCount(self, parent: QModelIndex = _INVALID_INDEX) -> int:
        return 0 if parent.isValid() else len(self._rows)

    def columnCount(self, parent: QModelIndex = _INVALID_INDEX) -> int:
        return 0 if parent.isValid() else len(_HEADERS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return _HEADERS[section]
        return None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole) -> Any:
        if not index.isValid() or not 0 <= index.row() < len(self._rows):
            return None
        row = self._rows[index.row()]
        column = index.column()
        if role == Qt.ItemDataRole.UserRole:
            return self._sort_value(row, column)
        if role == Qt.ItemDataRole.ForegroundRole:
            if column == 6:
                return QColor(status_color(row.gender_target))
            if column == 7:
                return QColor(status_color(row.market_tier))
            if column == 8:
                return QColor(status_color(row.sku_state))
            if column == 9:
                return QColor(status_color(row.season_status))
            if column == 11 and row.ai_price_krw is not None and row.price_krw > 0:
                difference = (row.ai_price_krw - row.price_krw) / row.price_krw
                if abs(difference) >= 0.20:
                    return QColor(SUCCESS if difference > 0 else WARNING)
            if column == 13:
                return QColor(status_color(row.sync_status))
        if column == 0 and role == Qt.ItemDataRole.CheckStateRole:
            return Qt.CheckState.Checked if row.sku_id in self._checked else Qt.CheckState.Unchecked
        if column == 1 and role == Qt.ItemDataRole.DecorationRole and row.thumbnail_path:
            return self._thumbnail(row.thumbnail_path)
        if role == Qt.ItemDataRole.TextAlignmentRole and column in {0, 10, 11, 14, 15}:
            return int(Qt.AlignmentFlag.AlignCenter)
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        values = (
            "",
            "",
            row.pid or "—",
            row.title,
            row.brand or "—",
            row.category,
            f"{status_label(row.gender_target)} / {row.size}",
            f"{status_label(row.market_tier)} · {status_label(row.visual_grade)}",
            status_label(row.sku_state),
            status_label(row.season_status),
            f"{row.price_krw:,}원",
            self._ai_price_text(row),
            "숨김" if row.hidden is True else "판매중" if row.hidden is False else "미확인",
            status_label(row.sync_status),
            f"{row.registered_at or '미등록'} "
            f"({row.age_days if row.age_days is not None else '—'}일)",
            self._views_text(row),
        )
        return values[column]

    @staticmethod
    def _ai_price_text(row: InventoryMatrixRow) -> str:
        if row.ai_price_krw is None:
            return "—"
        if row.price_krw <= 0:
            return f"{row.ai_price_krw:,}원"
        difference = (row.ai_price_krw - row.price_krw) / row.price_krw
        if abs(difference) < 0.20:
            return f"{row.ai_price_krw:,}원"
        marker = "▲" if difference > 0 else "▼"
        return f"{row.ai_price_krw:,}원 {marker} {difference:+.0%}"

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == 0:
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(
        self,
        index: QModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if not index.isValid() or index.column() != 0 or role != Qt.ItemDataRole.CheckStateRole:
            return False
        sku_id = self._rows[index.row()].sku_id
        if value == Qt.CheckState.Checked.value or value == Qt.CheckState.Checked:
            self._checked.add(sku_id)
        else:
            self._checked.discard(sku_id)
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        return True

    @staticmethod
    def _sort_value(row: InventoryMatrixRow, column: int) -> Any:
        registered_timestamp = -1.0
        if row.registered_at:
            try:
                registered = datetime.fromisoformat(row.registered_at.replace("Z", "+00:00"))
                if registered.tzinfo is None:
                    registered = registered.replace(tzinfo=KST)
                registered_timestamp = registered.timestamp()
            except ValueError:
                registered_timestamp = -1.0
        values: tuple[Any, ...] = (
            row.sku_id,
            row.thumbnail_path or "",
            row.pid,
            row.title.casefold(),
            row.brand.casefold(),
            row.category.casefold(),
            f"{row.gender_target} {row.size}".casefold(),
            row.visual_grade,
            row.sku_state,
            row.season_status,
            row.price_krw,
            row.ai_price_krw if row.ai_price_krw is not None else -1,
            row.hidden if row.hidden is not None else False,
            row.sync_status,
            registered_timestamp,
            row.views if row.views is not None else -1,
        )
        return values[column]

    @staticmethod
    def _views_text(row: InventoryMatrixRow) -> str:
        views = f"조회 {row.views:,}" if row.views is not None else "조회 —"
        daily = f"일 {row.daily_views:.1f}" if row.daily_views is not None else "일 —"
        likes = f"찜 {row.likes:,}" if row.likes is not None else "찜 —"
        return f"{views} / {daily} · {likes}"

    def _thumbnail(self, path_text: str) -> QPixmap:
        cached = self._thumbnails.get(path_text)
        if cached is not None:
            self._thumbnails.move_to_end(path_text)
            return cached
        if path_text not in self._pending_thumbnails and len(self._pending_thumbnails) < 64:
            self._pending_thumbnails.add(path_text)
            future = self._thumbnail_executor.submit(self._decode_thumbnail, path_text)

            def publish(completed: Future[QImage], source: str = path_text) -> None:
                self._publish_thumbnail(source, completed)

            future.add_done_callback(publish)
        return QPixmap()

    @staticmethod
    def _decode_thumbnail(path_text: str) -> QImage:
        try:
            path = Path(path_text)
            if not path.is_file():
                return QImage()
            reader = QImageReader(str(path))
            reader.setAutoTransform(True)
            reader.setScaledSize(QSize(40, 40))
            return reader.read()
        except OSError:
            return QImage()

    def _publish_thumbnail(self, path_text: str, future: Future[QImage]) -> None:
        try:
            image = future.result()
        except Exception:
            image = QImage()
        self.thumbnail_loaded.emit(path_text, image)

    @pyqtSlot(str, object)
    def _cache_thumbnail(self, path_text: str, image: object) -> None:
        self._pending_thumbnails.discard(path_text)
        pixmap = (
            QPixmap.fromImage(image)
            if isinstance(image, QImage) and not image.isNull()
            else QPixmap()
        )
        self._thumbnails[path_text] = pixmap
        self._thumbnails.move_to_end(path_text)
        while len(self._thumbnails) > self._thumbnail_limit:
            self._thumbnails.popitem(last=False)
        for row_number, row in enumerate(self._rows):
            if row.thumbnail_path == path_text:
                index = self.index(row_number, 1)
                self.dataChanged.emit(index, index, [Qt.ItemDataRole.DecorationRole])

    def close(self) -> None:
        """Stop queued disk decoders when the matrix screen is disposed."""
        self._thumbnail_executor.shutdown(wait=False, cancel_futures=True)


class InventorySortProxyModel(QSortFilterProxyModel):
    """Sort rows using typed values instead of their formatted display strings."""

    def lessThan(self, left: QModelIndex, right: QModelIndex) -> bool:
        source_model = self.sourceModel()
        if source_model is None:
            return False
        typed_model = cast(InventoryTableModel, source_model)
        left_value = typed_model.data(left, Qt.ItemDataRole.UserRole)
        right_value = typed_model.data(right, Qt.ItemDataRole.UserRole)
        return bool(left_value < right_value)


class _MatrixTask(QThread):
    progress = pyqtSignal(int, int, str, arguments=())
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(
        self,
        operation: Callable[[Callable[[int, int, str], None]], object],
        parent: QWidget,
    ) -> None:
        super().__init__(parent)
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation(self.progress.emit)
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class InventoryMatrixView(QWidget):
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
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._db = db
        self._runtime = runtime
        self.store_profile_id = store_profile_id
        self._task: _MatrixTask | None = None
        self._task_action = ""
        self._task_session_context: tuple[str, str] | None = None
        self._reload_pending = False
        self._page = 1
        self._total_rows = 0
        self._sort_by = "listed_at"
        self._sort_dir: SortDirection = "DESC"
        self._filter_widgets: dict[str, QComboBox] = {}
        self._damine_only_buttons: list[QPushButton] = []
        self._band_scan_rows: list[dict[str, Any]] = []
        self._band_all_rows: list[dict[str, Any]] = []
        self._band_date_filter = ""
        self._band_status_filter = "낙찰 확정"
        self._band_match_scope = "ALL"
        self._sold_reconcile_all_rows: list[dict[str, Any]] = []
        self._sold_reconcile_status_filter = "SOLD"
        self.setStyleSheet(DARK_MONOCHROME_QSS)
        self._build_ui()
        self.reload()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 12, 16, 12)
        root.setSpacing(8)
        title = QLabel("상품 통합 관리")
        title.setStyleSheet("font-size: 20px; font-weight: 700; color: #f4f4f5;")
        root.addWidget(title)

        self.session_tabs = QTabWidget()
        self.session_tabs.addTab(self._build_all_session_tab(), "📦 전체 통합 관리")
        self.session_tabs.addTab(
            self._build_bunjang_session_tab(), "⚡ 번개장터 전용 관리"
        )
        self.session_tabs.addTab(
            self._build_band_session_tab(), "🟢 네이버밴드 전용 관리"
        )
        self.session_tabs.addTab(
            self._build_sold_reconcile_tab(), "💰 판매완료 · 숨김 대조"
        )
        self.session_tabs.currentChanged.connect(self._on_session_tab_changed)
        self.task_finished.connect(self._refresh_band_session_after_task)
        root.addWidget(self.session_tabs, 1)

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
            "플랫폼 상태",
            ("ALL", "VISIBLE", "HIDDEN", "DIRTY", "SOLD"),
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
        self.table.setColumnWidth(0, 42)
        self.table.setColumnWidth(1, 54)
        self.table.setColumnWidth(3, 270)
        self.table.setColumnWidth(14, 170)
        self.table.setColumnWidth(15, 180)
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
        sync_button = QPushButton("🔄 번개 리스트 동기화")
        sync_button.clicked.connect(self._sync_bunjang_list)
        actions.addWidget(sync_button)
        self._add_action(actions, "📤 선택 번개 수정 반영", self._run_push)
        self._add_action(actions, "👁 선택 숨김", lambda ids: self._run_hidden(ids, True))
        self._add_action(actions, "👁‍🗨 선택 숨김 해제", lambda ids: self._run_hidden(ids, False))
        self._add_action(actions, "💰 판매 확정", self._run_sale)
        self._add_action(actions, "🗑 선택 원격 삭제", self._run_delete)
        optimization_button = QPushButton("📊 가격·노출 관리")
        optimization_button.clicked.connect(self.optimization_requested.emit)
        actions.addWidget(optimization_button)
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
        for column, width in {
            0: 42,
            1: 54,
            3: 270,
            10: 90,
            14: 170,
            15: 180,
        }.items():
            self.bunjang_session_table.setColumnWidth(column, width)
        layout.addWidget(self.bunjang_session_table, 1)

        actions = QHBoxLayout()
        sync_button = QPushButton("🔄 번개 리스트 동기화")
        sync_button.clicked.connect(self._sync_bunjang_list)
        actions.addWidget(sync_button)
        for text, callback in (
            ("📤 선택 번개 수정 반영", self._run_push),
            ("👁 선택 숨김", lambda ids: self._run_hidden(ids, True)),
            ("👁‍🗨 선택 숨김 해제", lambda ids: self._run_hidden(ids, False)),
            ("🗑 선택 원격 삭제", self._run_delete),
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

    def _build_band_session_tab(self) -> QWidget:
        """Read-only BAND own-post review session backed by ``band_market_posts``."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)

        controls = QHBoxLayout()
        damine_only = self.store_profile_id == "damine"
        self.band_comment_close_button = QPushButton("🔒 댓글 마감 (리더·공동리더)")
        self.band_comment_close_button.setToolTip(
            "다미네 계정 1의 밴드 댓글 쓰기 권한을 리더·공동리더로 전환합니다."
        )
        self.band_comment_close_button.clicked.connect(
            lambda: self._run_band_comment_permission("리더와 공동리더")
        )
        self.band_comment_open_button = QPushButton("🔓 댓글 열기 (모든 멤버)")
        self.band_comment_open_button.setToolTip(
            "다미네 계정 1의 밴드 댓글 쓰기 권한을 모든 멤버로 전환합니다."
        )
        self.band_comment_open_button.clicked.connect(
            lambda: self._run_band_comment_permission("모든 멤버")
        )
        self._damine_only_buttons = [
            self.band_comment_close_button,
            self.band_comment_open_button,
        ]
        for button in self._damine_only_buttons:
            button.setVisible(damine_only)
            button.setEnabled(damine_only)
            controls.addWidget(button)
        self.band_scan_button = QPushButton("🔍 밴드 판매완료 스캔 (계정1+2)")
        self.band_scan_button.clicked.connect(self._scan_band_sales)
        controls.addWidget(self.band_scan_button)
        self.band_confirm_sold_button = QPushButton(
            "✅ 선택 판매 확정 (OS SOLD + 번개 숨김)"
        )
        self.band_confirm_sold_button.clicked.connect(
            self._confirm_selected_band_sales
        )
        controls.addWidget(self.band_confirm_sold_button)
        self.band_refresh_button = QPushButton("🔄 새로고침")
        self.band_refresh_button.clicked.connect(self._refresh_band_sold_table)
        controls.addWidget(self.band_refresh_button)
        self.band_permission_status_label = QLabel("")
        self.band_permission_status_label.setStyleSheet(
            f"color: {MUTED}; font-size: 11px;"
        )
        self.band_permission_status_label.setVisible(damine_only)
        controls.addWidget(self.band_permission_status_label)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.band_summary_label = QLabel(
            "낙찰 확정 0건 · 입찰 후보 0건 · 전체 내 게시물 0건"
        )
        self.band_summary_label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        layout.addWidget(self.band_summary_label)

        daily_header = QHBoxLayout()
        daily_title = QLabel("📅 날짜별 밴드 판매 정산")
        daily_title.setStyleSheet("font-weight: 600;")
        daily_header.addWidget(daily_title)
        daily_header.addStretch(1)
        self.band_date_clear_button = QPushButton("전체 날짜 보기")
        self.band_date_clear_button.clicked.connect(self._clear_band_date_filter)
        daily_header.addWidget(self.band_date_clear_button)
        layout.addLayout(daily_header)

        self.band_sales_total_label = QLabel(
            "누적 판매 0건 (낙찰 확정 0건 · 입찰 후보 0건) "
            "· 누적 판매금액 ₩0"
        )
        self.band_sales_total_label.setStyleSheet(
            f"color: {MUTED}; font-size: 11px;"
        )
        layout.addWidget(self.band_sales_total_label)

        self.band_daily_table = QTableWidget(0, len(_BAND_DAILY_HEADERS))
        self.band_daily_table.setHorizontalHeaderLabels(_BAND_DAILY_HEADERS)
        self.band_daily_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.band_daily_table.setAlternatingRowColors(True)
        self.band_daily_table.setWordWrap(False)
        self.band_daily_table.setShowGrid(False)
        self.band_daily_table.setFixedHeight(168)
        daily_vertical_header = self.band_daily_table.verticalHeader()
        daily_horizontal_header = self.band_daily_table.horizontalHeader()
        if daily_vertical_header is None or daily_horizontal_header is None:
            raise RuntimeError("밴드 날짜별 정산 테이블 헤더를 만들지 못했습니다.")
        daily_vertical_header.setVisible(False)
        daily_vertical_header.setDefaultSectionSize(28)
        daily_horizontal_header.setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        daily_horizontal_header.setStretchLastSection(False)
        for column, width in {
            0: 100,
            1: 90,
            2: 90,
            3: 90,
            4: 140,
            5: 520,
        }.items():
            self.band_daily_table.setColumnWidth(column, width)
        self.band_daily_table.cellClicked.connect(
            self._on_band_daily_date_clicked
        )
        layout.addWidget(self.band_daily_table)

        band_filter_bar = QHBoxLayout()
        band_filter_bar.addWidget(QLabel("상태"))
        self.band_status_filter_group = QButtonGroup(self)
        self.band_status_filter_group.setExclusive(True)
        self.band_status_filter_buttons: dict[str, QPushButton] = {}
        self._band_status_filter_values = (
            "낙찰 확정",
            "입찰 후보",
            "판매확정 완료",
            "ALL",
        )
        self._band_status_filter_labels = {
            "낙찰 확정": "낙찰 확정(대기)",
            "입찰 후보": "입찰 후보",
            "판매확정 완료": "판매확정 완료",
            "ALL": "전체",
        }
        for button_id, status in enumerate(self._band_status_filter_values):
            button = QPushButton(self._band_status_filter_labels[status])
            button.setCheckable(True)
            button.setProperty("bandStatus", status)
            self.band_status_filter_group.addButton(button, button_id)
            self.band_status_filter_buttons[status] = button
            band_filter_bar.addWidget(button)
        self.band_status_filter_group.idClicked.connect(
            self._on_band_status_filter_clicked
        )
        self.band_status_filter_buttons[self._band_status_filter].setChecked(True)
        band_filter_bar.addSpacing(12)
        band_filter_bar.addWidget(QLabel("날짜"))
        self.band_date_combo = QComboBox()
        self.band_date_combo.addItem("전체 날짜", "")
        self.band_date_combo.currentIndexChanged.connect(
            self._on_band_date_combo_changed
        )
        band_filter_bar.addWidget(self.band_date_combo)
        band_filter_bar.addSpacing(12)
        band_filter_bar.addWidget(QLabel("연동 구분"))
        self.band_match_scope_combo = QComboBox()
        for label, value in (
            ("전체 연동", "ALL"),
            ("번장+밴드 동시 (매칭됨)", "MATCHED"),
            ("밴드 단독 (미매칭)", "BAND_ONLY"),
        ):
            self.band_match_scope_combo.addItem(label, value)
        self.band_match_scope_combo.currentIndexChanged.connect(
            self._on_band_match_scope_changed
        )
        band_filter_bar.addWidget(self.band_match_scope_combo)
        self.band_select_all_checkbox = QCheckBox("전체 선택")
        self.band_select_all_checkbox.clicked.connect(
            self._toggle_band_select_all_visible
        )
        band_filter_bar.addWidget(self.band_select_all_checkbox)
        band_filter_bar.addStretch(1)
        layout.addLayout(band_filter_bar)

        self.band_sold_table = QTableWidget(0, len(_BAND_SOLD_HEADERS))
        self.band_sold_table.setHorizontalHeaderLabels(_BAND_SOLD_HEADERS)
        self.band_sold_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.band_sold_table.setAlternatingRowColors(True)
        self.band_sold_table.setWordWrap(False)
        self.band_sold_table.setShowGrid(False)
        vertical_header = self.band_sold_table.verticalHeader()
        horizontal_header = self.band_sold_table.horizontalHeader()
        if vertical_header is None or horizontal_header is None:
            raise RuntimeError("밴드 판매완료 테이블 헤더를 만들지 못했습니다.")
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(30)
        horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        horizontal_header.setStretchLastSection(False)
        for column, width in {
            0: 46,
            1: 78,
            2: 88,
            3: 86,
            4: 250,
            5: 60,
            6: 280,
            7: 145,
            8: 185,
            9: 110,
        }.items():
            self.band_sold_table.setColumnWidth(column, width)
        layout.addWidget(self.band_sold_table, 1)
        self._refresh_band_sold_table()
        return tab

    def _build_sold_reconcile_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)

        self.sold_reconcile_summary_label = QLabel("판매완료 0건 · 번장 숨김 0건")
        self.sold_reconcile_summary_label.setStyleSheet(
            f"color: {MUTED}; font-size: 11px;"
        )
        self.sold_reconcile_summary_label.setWordWrap(True)
        layout.addWidget(self.sold_reconcile_summary_label)

        filter_bar = QHBoxLayout()
        self.sold_reconcile_filter_group = QButtonGroup(self)
        self.sold_reconcile_filter_group.setExclusive(True)
        self.sold_reconcile_filter_buttons: dict[str, QPushButton] = {}
        self._sold_reconcile_filter_values = (
            "SOLD",
            "BAND_SOLD_BJ_ACTIVE",
            "BJ_HIDDEN_UNSOLD",
            "ALL",
        )
        filter_labels = {
            "SOLD": "전체 판매완료",
            "BAND_SOLD_BJ_ACTIVE": "⚠️ 밴드판매 · 번장 노출중",
            "BJ_HIDDEN_UNSOLD": "⚠️ 번장숨김 · 판매기록 없음",
            "ALL": "전체 대조",
        }
        for button_id, filter_value in enumerate(self._sold_reconcile_filter_values):
            button = QPushButton(filter_labels[filter_value])
            button.setCheckable(True)
            self.sold_reconcile_filter_group.addButton(button, button_id)
            self.sold_reconcile_filter_buttons[filter_value] = button
            filter_bar.addWidget(button)
        self._sold_reconcile_filter_labels = filter_labels
        self.sold_reconcile_filter_group.idClicked.connect(
            self._on_sold_reconcile_filter_clicked
        )
        self.sold_reconcile_filter_buttons[self._sold_reconcile_status_filter].setChecked(
            True
        )

        self.sold_platform_combo = QComboBox()
        for label, value in (
            ("전체 플랫폼", "ALL"),
            ("네이버밴드", "band"),
            ("번개장터", "bunjang"),
            ("기타·미판매", "other"),
        ):
            self.sold_platform_combo.addItem(label, value)
        self.sold_platform_combo.currentIndexChanged.connect(
            self._apply_sold_reconcile_filters
        )
        filter_bar.addWidget(self.sold_platform_combo)

        self.sold_search_input = QLineEdit()
        self.sold_search_input.setPlaceholderText("상품명 · 브랜드 · 번장 PID 검색")
        self.sold_search_input.textChanged.connect(self._apply_sold_reconcile_filters)
        filter_bar.addWidget(self.sold_search_input, 1)
        self.sold_reconcile_select_all_checkbox = QCheckBox("전체 선택")
        self.sold_reconcile_select_all_checkbox.clicked.connect(
            self._toggle_sold_reconcile_select_all_visible
        )
        filter_bar.addWidget(self.sold_reconcile_select_all_checkbox)
        self.sold_reconcile_refresh_button = QPushButton("🔄 새로고침")
        self.sold_reconcile_refresh_button.clicked.connect(
            self._reload_sold_reconcile_tab
        )
        filter_bar.addWidget(self.sold_reconcile_refresh_button)
        layout.addLayout(filter_bar)

        self.sold_reconcile_table = QTableWidget(0, 9)
        self.sold_reconcile_table.setHorizontalHeaderLabels(
            (
                "선택",
                "상품명",
                "브랜드",
                "판매 플랫폼",
                "판매가",
                "판매일",
                "번장 PID",
                "번장 상태",
                "대조 결과",
            )
        )
        self.sold_reconcile_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.sold_reconcile_table.setAlternatingRowColors(True)
        self.sold_reconcile_table.setWordWrap(False)
        self.sold_reconcile_table.setShowGrid(False)
        sold_vertical_header = self.sold_reconcile_table.verticalHeader()
        sold_horizontal_header = self.sold_reconcile_table.horizontalHeader()
        if sold_vertical_header is None or sold_horizontal_header is None:
            raise RuntimeError("판매완료 대조 테이블 헤더를 만들지 못했습니다.")
        sold_vertical_header.setVisible(False)
        sold_vertical_header.setDefaultSectionSize(30)
        sold_horizontal_header.setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        sold_horizontal_header.setStretchLastSection(False)
        for column, width in {
            0: 46,
            1: 250,
            2: 120,
            3: 115,
            4: 100,
            5: 110,
            6: 100,
            7: 105,
            8: 210,
        }.items():
            self.sold_reconcile_table.setColumnWidth(column, width)
        layout.addWidget(self.sold_reconcile_table, 1)

        action_bar = QHBoxLayout()
        self.sold_reconcile_hide_button = QPushButton("👁 선택 번장 숨김")
        self.sold_reconcile_hide_button.clicked.connect(
            lambda: self._run_hidden(self._selected_sold_reconcile_ids(), True)
        )
        action_bar.addWidget(self.sold_reconcile_hide_button)
        self.sold_reconcile_unhide_button = QPushButton("👁 선택 번장 숨김 해제")
        self.sold_reconcile_unhide_button.clicked.connect(
            lambda: self._run_hidden(self._selected_sold_reconcile_ids(), False)
        )
        action_bar.addWidget(self.sold_reconcile_unhide_button)
        self.sold_reconcile_sale_button = QPushButton("💰 선택 판매 확정")
        self.sold_reconcile_sale_button.clicked.connect(
            lambda: self._run_sale(self._selected_sold_reconcile_ids())
        )
        action_bar.addWidget(self.sold_reconcile_sale_button)
        action_bar.addStretch(1)
        layout.addLayout(action_bar)
        return tab

    def _on_session_tab_changed(self, index: int) -> None:
        if index == 1:
            self._reload_bunjang_session()
        elif index == 2:
            self._refresh_band_sold_table()
        elif index == 3:
            self._reload_sold_reconcile_tab()

    def _reload_bunjang_session(self) -> None:
        filters = InventoryMatrixFilters(
            search=self.bunjang_session_search.currentText().strip()
        )
        try:
            rows, total = InventoryMatrixRepository(self._db).list_page(
                filters, page=1, page_size=PAGE_SIZE
            )
        except Exception as exc:
            self.bunjang_session_model.set_rows([])
            self.bunjang_session_count_label.setText(f"번개장터 조회 실패: {exc}")
            return
        self.bunjang_session_model.set_rows(rows)
        self.bunjang_session_count_label.setText(
            f"번개장터 연동 {total:,}벌 · 현재 페이지 {len(rows):,}벌"
        )

    def _query_sold_reconcile_rows(self) -> list[dict[str, Any]]:
        """Return the deduplicated union of terminal SKUs and Bunjang-hidden SKUs."""
        with self._db.read_connection() as conn:
            sku_rows = conn.execute(
                """
                SELECT s.sku_id, s.title, s.brand, s.state, s.sold_channel,
                       s.final_sold_price, s.sold_at, s.attributes_json,
                       EXISTS (
                           SELECT 1
                           FROM channel_listings AS hidden_listing
                           WHERE hidden_listing.sku_id = s.sku_id
                             AND hidden_listing.channel_code = 'bunjang'
                             AND hidden_listing.listing_status = 'DELISTED'
                       ) AS has_bunjang_hidden
                FROM skus AS s
                WHERE s.state IN ('SOLD', 'LIQUIDATED')
                   OR EXISTS (
                       SELECT 1
                       FROM channel_listings AS hidden_listing
                       WHERE hidden_listing.sku_id = s.sku_id
                         AND hidden_listing.channel_code = 'bunjang'
                         AND hidden_listing.listing_status = 'DELISTED'
                   );
                """
            ).fetchall()
            listing_rows = conn.execute(
                """
                SELECT sku_id, remote_listing_id, listing_status,
                       listed_price_krw, updated_at, listing_id
                FROM channel_listings
                WHERE channel_code = 'bunjang'
                ORDER BY sku_id ASC, updated_at DESC, listing_id DESC;
                """
            ).fetchall()
            band_only_rows = conn.execute(
                """
                SELECT post_url, body_text, brand, list_price_krw,
                       sold_price_krw, posted_at
                FROM band_market_posts
                WHERE is_own_post = 1
                  AND unsold_reason = 'CONFIRMED_BAND_ONLY'
                ORDER BY posted_at DESC, post_url ASC;
                """
            ).fetchall()

        latest_listing: dict[str, Any] = {}
        for listing in listing_rows:
            latest_listing.setdefault(str(listing["sku_id"]), listing)

        result: list[dict[str, Any]] = []
        for row in sku_rows:
            sku_id = str(row["sku_id"] or "")
            state = str(row["state"] or "")
            sold_channel = str(row["sold_channel"] or "").casefold()
            is_sold = state in {"SOLD", "LIQUIDATED"}
            listing = latest_listing.get(sku_id)
            listing_status = str(listing["listing_status"] or "") if listing else ""
            remote_listing_id = str(listing["remote_listing_id"] or "") if listing else ""
            listed_price = listing["listed_price_krw"] if listing else None
            try:
                attributes = json.loads(str(row["attributes_json"] or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                attributes = {}
            if not isinstance(attributes, dict):
                attributes = {}
            bunjang_pid = remote_listing_id or str(attributes.get("bunjang_pid") or "")

            if is_sold:
                if sold_channel == "band" and listing_status == "ACTIVE":
                    reconcile_code = "BAND_SOLD_BJ_ACTIVE"
                    reconcile_label = "⚠️ 번장 숨김 필요"
                elif sold_channel == "band" and listing_status == "DELISTED":
                    reconcile_code = "OK_BAND_HIDDEN"
                    reconcile_label = "정상 (밴드판매·번장숨김)"
                elif sold_channel == "bunjang":
                    reconcile_code = "OK_BJ_SOLD"
                    reconcile_label = "정상 (번장 판매)"
                elif not listing_status:
                    reconcile_code = "OK_NO_BJ"
                    reconcile_label = "정상 (번장 미등록)"
                else:
                    reconcile_code = "OK_OTHER"
                    reconcile_label = "정상 (판매완료)"
            else:
                reconcile_code = "BJ_HIDDEN_UNSOLD"
                reconcile_label = "⚠️ 판매기록 없는 숨김"

            if sold_channel == "band":
                sales_platform_key = "band"
                sales_platform = "네이버밴드"
            elif sold_channel == "bunjang":
                sales_platform_key = "bunjang"
                sales_platform = "번개장터"
            else:
                sales_platform_key = "other"
                sales_platform = "기타·미판매"

            result.append(
                {
                    "sku_id": sku_id,
                    "title": str(row["title"] or ""),
                    "brand": str(row["brand"] or ""),
                    "state": state,
                    "is_sold": is_sold,
                    "sold_channel": sold_channel,
                    "sales_platform_key": sales_platform_key,
                    "sales_platform": sales_platform,
                    "final_sold_price": row["final_sold_price"],
                    "sold_at": str(row["sold_at"] or ""),
                    "bunjang_pid": bunjang_pid,
                    "bunjang_status": listing_status,
                    "bunjang_listed_price_krw": listed_price,
                    "bunjang_hidden": bool(row["has_bunjang_hidden"]),
                    "reconcile_code": reconcile_code,
                    "reconcile_label": reconcile_label,
                }
            )
        for row in band_only_rows:
            body_text = str(row["body_text"] or "")
            title = next(
                (line.strip() for line in body_text.splitlines() if line.strip()),
                "",
            )
            result.append(
                {
                    "sku_id": "",
                    "title": title,
                    "brand": str(row["brand"] or ""),
                    "state": "SOLD",
                    "is_sold": True,
                    "sold_channel": "band",
                    "sales_platform_key": "band",
                    "sales_platform": "네이버밴드 (단독)",
                    "final_sold_price": row["sold_price_krw"]
                    if row["sold_price_krw"] is not None
                    else row["list_price_krw"],
                    "sold_at": str(row["posted_at"] or ""),
                    "bunjang_pid": "",
                    "bunjang_status": "미등록",
                    "bunjang_listed_price_krw": None,
                    "bunjang_hidden": False,
                    "reconcile_code": "OK_BAND_ONLY",
                    "reconcile_label": "정상 (밴드 단독)",
                    "post_url": str(row["post_url"] or ""),
                }
            )
        return result

    def _reload_sold_reconcile_tab(self) -> None:
        try:
            self._sold_reconcile_all_rows = self._query_sold_reconcile_rows()
            self._update_sold_reconcile_summary()
            self._update_sold_reconcile_filter_counts()
            self._apply_sold_reconcile_filters()
        except Exception as exc:
            self._sold_reconcile_all_rows = []
            self._update_sold_reconcile_summary()
            self._update_sold_reconcile_filter_counts()
            self._apply_sold_reconcile_filters()
            self.status_message.emit(f"판매완료·숨김 대조 조회 실패: {exc}")

    def _update_sold_reconcile_summary(self) -> None:
        rows = self._sold_reconcile_all_rows
        sold_rows = [row for row in rows if row["is_sold"]]
        bj_sold = sum(row["sold_channel"] == "bunjang" for row in sold_rows)
        band_sold = sum(row["sold_channel"] == "band" for row in sold_rows)
        other_sold = len(sold_rows) - bj_sold - band_sold
        total_revenue = sum(
            int(row["final_sold_price"] or 0) for row in sold_rows
        )
        bj_hidden_total = sum(bool(row["bunjang_hidden"]) for row in rows)
        need_hide = sum(
            row["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE" for row in rows
        )
        hidden_unsold = sum(
            row["reconcile_code"] == "BJ_HIDDEN_UNSOLD" for row in rows
        )
        self.sold_reconcile_summary_label.setText(
            f"판매완료 {len(sold_rows):,}건 "
            f"(번개장터 {bj_sold:,} · 네이버밴드 {band_sold:,} · 기타 {other_sold:,}) "
            f"· 총 매출 ₩{total_revenue:,} | 번장 숨김 {bj_hidden_total:,}건 · "
            f"불일치: 번장숨김필요 {need_hide:,}건 · "
            f"판매기록없는숨김 {hidden_unsold:,}건"
        )

    def _update_sold_reconcile_filter_counts(self) -> None:
        counts = {
            "SOLD": sum(row["is_sold"] for row in self._sold_reconcile_all_rows),
            "BAND_SOLD_BJ_ACTIVE": sum(
                row["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE"
                for row in self._sold_reconcile_all_rows
            ),
            "BJ_HIDDEN_UNSOLD": sum(
                row["reconcile_code"] == "BJ_HIDDEN_UNSOLD"
                for row in self._sold_reconcile_all_rows
            ),
            "ALL": len(self._sold_reconcile_all_rows),
        }
        for filter_value, button in self.sold_reconcile_filter_buttons.items():
            button.setText(
                f"{self._sold_reconcile_filter_labels[filter_value]} "
                f"({counts[filter_value]:,})"
            )

    def _on_sold_reconcile_filter_clicked(self, button_id: int) -> None:
        if 0 <= button_id < len(self._sold_reconcile_filter_values):
            self._sold_reconcile_status_filter = self._sold_reconcile_filter_values[
                button_id
            ]
            self._apply_sold_reconcile_filters()

    def _apply_sold_reconcile_filters(self, *_args: object) -> None:
        rows = self._sold_reconcile_all_rows
        if self._sold_reconcile_status_filter == "SOLD":
            rows = [row for row in rows if row["is_sold"]]
        elif self._sold_reconcile_status_filter in {
            "BAND_SOLD_BJ_ACTIVE",
            "BJ_HIDDEN_UNSOLD",
        }:
            rows = [
                row
                for row in rows
                if row["reconcile_code"] == self._sold_reconcile_status_filter
            ]

        platform = str(self.sold_platform_combo.currentData() or "ALL")
        if platform != "ALL":
            rows = [row for row in rows if row["sales_platform_key"] == platform]
        search = self.sold_search_input.text().strip().casefold()
        if search:
            rows = [
                row
                for row in rows
                if search
                in " ".join(
                    (
                        str(row["title"]),
                        str(row["brand"]),
                        str(row["bunjang_pid"]),
                    )
                ).casefold()
            ]
        self._render_sold_reconcile_rows(rows)

    def _render_sold_reconcile_rows(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        priority = {"BAND_SOLD_BJ_ACTIVE": 0, "BJ_HIDDEN_UNSOLD": 1}
        ordered = sorted(rows, key=lambda row: str(row.get("sold_at") or ""), reverse=True)
        ordered.sort(
            key=lambda row: priority.get(str(row.get("reconcile_code") or ""), 2)
        )
        self.sold_reconcile_table.blockSignals(True)
        try:
            self.sold_reconcile_table.setRowCount(len(ordered))
            for row_index, row in enumerate(ordered):
                sold_price = row.get("final_sold_price")
                values = (
                    "",
                    str(row.get("title") or "—"),
                    str(row.get("brand") or "—"),
                    str(row.get("sales_platform") or "기타·미판매"),
                    f"₩{int(sold_price):,}" if sold_price is not None else "—",
                    str(row.get("sold_at") or "")[:10] or "—",
                    str(row.get("bunjang_pid") or "—"),
                    str(row.get("bunjang_status") or "미등록"),
                    str(row.get("reconcile_label") or ""),
                )
                code = str(row.get("reconcile_code") or "")
                background = {
                    "BAND_SOLD_BJ_ACTIVE": QColor(127, 29, 29, 48),
                    "BJ_HIDDEN_UNSOLD": QColor(180, 83, 9, 52),
                }.get(code)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if background is not None:
                        item.setBackground(background)
                    if column == 0:
                        item.setFlags(
                            Qt.ItemFlag.ItemIsEnabled
                            | Qt.ItemFlag.ItemIsUserCheckable
                        )
                        item.setCheckState(Qt.CheckState.Unchecked)
                        item.setData(Qt.ItemDataRole.UserRole, str(row["sku_id"]))
                        item.setData(
                            Qt.ItemDataRole.UserRole + 1,
                            str(row.get("post_url") or ""),
                        )
                    if column == 4:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    self.sold_reconcile_table.setItem(row_index, column, item)
                self.sold_reconcile_table.setRowHeight(row_index, 30)
        finally:
            self.sold_reconcile_table.blockSignals(False)

    def _selected_sold_reconcile_ids(self) -> tuple[str, ...]:
        selected = []
        for row in range(self.sold_reconcile_table.rowCount()):
            checkbox = self.sold_reconcile_table.item(row, 0)
            if checkbox is not None and checkbox.checkState() == Qt.CheckState.Checked:
                sku_id = str(checkbox.data(Qt.ItemDataRole.UserRole) or "")
                if sku_id:
                    selected.append(sku_id)
        return tuple(dict.fromkeys(selected))

    @staticmethod
    def _band_post_url_key(post_url: object) -> str:
        return str(post_url or "").strip().split("#", 1)[0].rstrip("/")

    def _load_confirmed_band_sales_by_url(self) -> dict[str, dict[str, Any]]:
        """Load permanent BAND sold-URL-to-SKU mappings from the SSOT ledger."""
        confirmed: dict[str, dict[str, Any]] = {}
        try:
            with self._db.read_connection() as conn:
                sold_rows = conn.execute(
                    """
                    SELECT sku_id, title, final_sold_price,
                           sold_reference_url, sold_at
                    FROM skus
                    WHERE state IN ('SOLD', 'LIQUIDATED')
                      AND LOWER(COALESCE(sold_channel, '')) = 'band'
                      AND COALESCE(sold_reference_url, '') != '';
                    """
                ).fetchall()
                listing_rows = conn.execute(
                    """
                    SELECT s.sku_id, s.title, s.final_sold_price,
                           l.remote_url AS sold_reference_url, s.sold_at
                    FROM channel_listings AS l
                    JOIN skus AS s ON s.sku_id = l.sku_id
                    WHERE l.channel_code = 'band'
                      AND l.listing_status = 'SOLD_HERE'
                      AND COALESCE(l.remote_url, '') != '';
                    """
                ).fetchall()
        except Exception:
            return confirmed

        for row in sold_rows:
            url = self._band_post_url_key(row["sold_reference_url"])
            if url:
                confirmed[url] = {
                    "sku_id": str(row["sku_id"] or ""),
                    "title": str(row["title"] or ""),
                    "final_sold_price": row["final_sold_price"],
                    "sold_reference_url": str(row["sold_reference_url"] or ""),
                    "sold_at": str(row["sold_at"] or ""),
                }
        for row in listing_rows:
            url = self._band_post_url_key(row["sold_reference_url"])
            if url:
                confirmed.setdefault(
                    url,
                    {
                        "sku_id": str(row["sku_id"] or ""),
                        "title": str(row["title"] or ""),
                        "final_sold_price": row["final_sold_price"],
                        "sold_reference_url": str(row["sold_reference_url"] or ""),
                        "sold_at": str(row["sold_at"] or ""),
                    },
                )
        return confirmed

    def _apply_confirmed_band_sale(
        self,
        row: Mapping[str, Any],
        confirmed_sales: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        normalized = dict(row)
        url_key = self._band_post_url_key(normalized.get("post_url"))
        confirmed = confirmed_sales.get(url_key)
        if confirmed is None:
            return normalized
        normalized["status_label"] = "판매확정 완료"
        normalized["matched_sku_id"] = str(confirmed.get("sku_id") or "")
        normalized["matched_sku_title"] = str(confirmed.get("title") or "")
        normalized["match_rationale"] = "판매확정 완료 (영구 매칭)"
        final_price = confirmed.get("final_sold_price")
        if final_price is not None:
            normalized["sold_price_krw"] = int(final_price)
        normalized["is_sold"] = True
        return normalized

    def _refresh_band_sold_table(self) -> None:
        """Reload persisted own posts; refresh always shows database truth."""
        from nnos.intelligence.band_market_learner import evaluate_band_sale_signal

        self._band_scan_rows = []
        posts: list[Any] = []
        sku_rows: list[Any] = []
        confirmed_sales = self._load_confirmed_band_sales_by_url()
        try:
            with self._db.read_connection() as conn:
                posts = conn.execute(
                    """
                    SELECT post_uid, post_url, account_id, body_text, brand, size,
                           list_price_krw, comment_count, comments_summary,
                           is_sold, sold_price_krw, unsold_reason, posted_at
                    FROM band_market_posts
                    WHERE is_own_post = 1
                    ORDER BY posted_at DESC, post_uid ASC
                    LIMIT 500;
                    """
                ).fetchall()
                sku_rows = conn.execute(
                    """
                    SELECT sku_id, title, brand, size
                    FROM skus
                    WHERE state NOT IN ('SOLD', 'LIQUIDATED')
                    ORDER BY updated_at DESC
                    LIMIT 3000;
                    """
                ).fetchall()
        except Exception:
            posts = []
            sku_rows = []
        sku_index = [
            (
                str(row["sku_id"]),
                normalize_exact_match_title(row["title"]),
                normalize_exact_match_title(row["brand"]),
                normalize_exact_match_title(row["size"]),
            )
            for row in sku_rows
        ]
        sku_titles = {
            str(row["sku_id"]): str(row["title"] or "") for row in sku_rows
        }
        rows: list[dict[str, Any]] = []
        for post in posts:
            comment_count = int(post["comment_count"] or 0)
            signal = evaluate_band_sale_signal(
                str(post["comments_summary"] or ""),
                comment_count=comment_count,
                list_price_krw=int(post["list_price_krw"] or 0),
            )
            sold_price = signal.sold_price_krw
            if sold_price is None and post["sold_price_krw"]:
                sold_price = int(post["sold_price_krw"])
            body_text = str(post["body_text"] or "").strip()
            title = next(
                (line.strip() for line in body_text.splitlines() if line.strip()),
                "",
            )
            matched_sku_id, rationale = self._match_band_post(
                title,
                normalize_exact_match_title(post["brand"]),
                normalize_exact_match_title(post["size"]),
                sku_index,
            )
            band_only_confirmed = (
                str(post["unsold_reason"] or "") == "CONFIRMED_BAND_ONLY"
            )
            status_label = "판매확정 완료" if band_only_confirmed else signal.status_label
            if band_only_confirmed:
                sold_price = int(
                    post["sold_price_krw"] or post["list_price_krw"] or 0
                ) or None
                matched_sku_id = ""
                rationale = "밴드 단독 판매확정"
            rows.append(
                {
                    "account_id": str(post["account_id"] or "default"),
                    "status_label": status_label,
                    "sold_price_krw": sold_price,
                    "list_price_krw": int(post["list_price_krw"] or 0),
                    "posted_at": str(post["posted_at"] or ""),
                    "title": title,
                    "size": str(post["size"] or ""),
                    "comment_count": comment_count,
                    "winning_or_last_comment": signal.winning_or_last_comment,
                    "post_url": str(post["post_url"] or ""),
                    "matched_sku_id": matched_sku_id,
                    "matched_sku_title": sku_titles.get(matched_sku_id, ""),
                    "match_rationale": rationale,
                    "is_sold": bool(post["is_sold"] or band_only_confirmed),
                    "candidate": None,
                }
            )
        self._render_band_rows(rows, confirmed_sales=confirmed_sales)

    def _render_band_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        confirmed_sales: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Apply permanent sold matches, refresh totals, and reapply active filters."""
        mappings = (
            confirmed_sales
            if confirmed_sales is not None
            else self._load_confirmed_band_sales_by_url()
        )
        self._band_all_rows = [
            self._apply_confirmed_band_sale(row, mappings) for row in rows
        ]
        self._refresh_band_daily_table(self._band_all_rows)
        self._refresh_band_date_combo(self._band_all_rows)
        self._apply_band_filters()

    def _render_band_sold_rows(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Render only the sold table (optionally filtered by date)."""
        ordered = sorted(
            rows,
            key=lambda row: (
                _BAND_STATUS_ORDER.get(
                    str(row.get("status_label") or "진행중"), 9
                ),
                str(row.get("account_id") or ""),
                str(row.get("post_url") or ""),
            ),
        )
        self.band_sold_table.blockSignals(True)
        try:
            self.band_sold_table.setRowCount(len(ordered))
            for row_index, row in enumerate(ordered):
                status = str(row.get("status_label") or "진행중")
                permanently_confirmed = status == "판매확정 완료"
                matched_sku_id = str(row.get("matched_sku_id") or "")
                matched_sku_title = str(row.get("matched_sku_title") or "")
                rationale = str(
                    row.get("match_rationale")
                    or ("미매칭" if not matched_sku_id else "")
                )
                sold_price = row.get("sold_price_krw")
                values = (
                    "",
                    str(row.get("account_id") or "default"),
                    status,
                    f"{int(sold_price):,}원" if sold_price is not None else "—",
                    str(row.get("title") or "—"),
                    f"{int(row.get('comment_count') or 0):,}",
                    str(row.get("winning_or_last_comment") or "—"),
                    matched_sku_title or matched_sku_id or "—",
                    rationale or "미매칭",
                    self._band_date_for_row(row),
                )
                background = _BAND_STATUS_BACKGROUNDS.get(status)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if background is not None:
                        item.setBackground(background)
                    if column == 0:
                        item.setFlags(
                            Qt.ItemFlag.ItemIsUserCheckable
                            if permanently_confirmed
                            else Qt.ItemFlag.ItemIsEnabled
                            | Qt.ItemFlag.ItemIsUserCheckable
                        )
                        item.setCheckState(
                            Qt.CheckState.Checked
                            if status == "낙찰 확정" and matched_sku_id
                            else Qt.CheckState.Unchecked
                        )
                        item.setData(Qt.ItemDataRole.UserRole, matched_sku_id)
                        item.setData(
                            Qt.ItemDataRole.UserRole + 1,
                            str(row.get("post_url") or ""),
                        )
                        item.setData(
                            Qt.ItemDataRole.UserRole + 2,
                            str(row.get("account_id") or "default"),
                        )
                        item.setData(Qt.ItemDataRole.UserRole + 3, dict(row))
                    if column in {3, 5}:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    if column in {4, 6, 8, 9}:
                        item.setToolTip(value)
                    self.band_sold_table.setItem(row_index, column, item)
                self.band_sold_table.setRowHeight(row_index, 30)
        finally:
            self.band_sold_table.blockSignals(False)

    def _refresh_band_date_combo(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        date_counts: dict[str, int] = {}
        for row in rows:
            date = self._band_date_for_row(row)
            if (
                len(date) == 10
                and date[4] == "-"
                and date[7] == "-"
                and date[:4].isdigit()
                and date[5:7].isdigit()
                and date[8:].isdigit()
            ):
                date_counts[date] = date_counts.get(date, 0) + 1
        selected_date = self._band_date_filter
        self.band_date_combo.blockSignals(True)
        try:
            self.band_date_combo.clear()
            self.band_date_combo.addItem("전체 날짜", "")
            for date in sorted(date_counts, reverse=True):
                self.band_date_combo.addItem(
                    f"{date} ({date_counts[date]:,}건)", date
                )
            selected_index = self.band_date_combo.findData(selected_date)
            if selected_date and selected_index < 0:
                self._band_date_filter = ""
                selected_index = 0
            self.band_date_combo.setCurrentIndex(max(0, selected_index))
        finally:
            self.band_date_combo.blockSignals(False)
        self._sync_band_daily_selection()

    def _update_band_status_counts(self) -> None:
        counts = {
            status: sum(
                1 for row in self._band_all_rows
                if str(row.get("status_label") or "진행중") == status
            )
            for status in ("낙찰 확정", "입찰 후보", "판매확정 완료")
        }
        counts["ALL"] = len(self._band_all_rows)
        for status, button in self.band_status_filter_buttons.items():
            button.setText(
                f"{self._band_status_filter_labels[status]} ({counts[status]:,})"
            )
        self.band_summary_label.setText(
            f"낙찰 확정(대기) {counts['낙찰 확정']:,}건 · "
            f"입찰 후보 {counts['입찰 후보']:,}건 · "
            f"판매확정 완료 {counts['판매확정 완료']:,}건 · "
            f"전체 {counts['ALL']:,}건"
        )

    def _on_band_status_filter_clicked(self, button_id: int) -> None:
        if 0 <= button_id < len(self._band_status_filter_values):
            self._band_status_filter = self._band_status_filter_values[button_id]
            self._apply_band_filters()

    def _on_band_date_combo_changed(self, _index: int) -> None:
        self._band_date_filter = str(self.band_date_combo.currentData() or "")
        self._sync_band_daily_selection()
        self._apply_band_filters()

    def _on_band_match_scope_changed(self, _index: int) -> None:
        self._band_match_scope = str(
            self.band_match_scope_combo.currentData() or "ALL"
        )
        self._apply_band_filters()

    def _sync_band_daily_selection(self) -> None:
        self.band_daily_table.clearSelection()
        if not self._band_date_filter:
            return
        for row_index in range(self.band_daily_table.rowCount()):
            date_item = self.band_daily_table.item(row_index, 0)
            if date_item is None:
                continue
            date = str(date_item.data(Qt.ItemDataRole.UserRole) or date_item.text())
            if date == self._band_date_filter:
                self.band_daily_table.selectRow(row_index)
                self.band_daily_table.setCurrentCell(row_index, 0)
                return

    def _apply_band_filters(self) -> None:
        self._update_band_status_counts()
        filtered = self._band_all_rows
        if self._band_status_filter != "ALL":
            filtered = [
                row
                for row in filtered
                if str(row.get("status_label") or "진행중")
                == self._band_status_filter
            ]
        if self._band_date_filter:
            filtered = [
                row
                for row in filtered
                if self._band_date_for_row(row) == self._band_date_filter
            ]
        if self._band_match_scope == "MATCHED":
            filtered = [row for row in filtered if row.get("matched_sku_id")]
        elif self._band_match_scope == "BAND_ONLY":
            filtered = [row for row in filtered if not row.get("matched_sku_id")]
        self._render_band_sold_rows(filtered)

    def _toggle_band_select_all_visible(self, checked: bool) -> None:
        for row in range(self.band_sold_table.rowCount()):
            checkbox = self.band_sold_table.item(row, 0)
            if checkbox is None:
                continue
            flags = checkbox.flags()
            if not flags & Qt.ItemFlag.ItemIsEnabled or not flags & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            checkbox.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )

    def _toggle_sold_reconcile_select_all_visible(self, checked: bool) -> None:
        for row in range(self.sold_reconcile_table.rowCount()):
            checkbox = self.sold_reconcile_table.item(row, 0)
            if checkbox is None:
                continue
            flags = checkbox.flags()
            if not flags & Qt.ItemFlag.ItemIsEnabled or not flags & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            checkbox.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )

    def _refresh_band_daily_table(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Rebuild the date settlement table and cumulative total label."""
        from nnos.services.cashflow_service import summarize_band_sales_by_date

        summary = summarize_band_sales_by_date(rows)
        self.band_sales_total_label.setText(
            f"누적 판매 {summary['total_sold_count']:,}건 "
            f"(낙찰 확정 {summary['total_confirmed_count']:,}건 · "
            f"입찰 후보 {summary['total_bid_candidate_count']:,}건) · "
            f"누적 판매금액 ₩{summary['total_amount_krw']:,}"
        )
        groups = summary["dates"]
        self.band_daily_table.blockSignals(True)
        try:
            self.band_daily_table.setRowCount(len(groups))
            for row_index, group in enumerate(groups):
                values = (
                    str(group["date"]),
                    f"{int(group['sold_count']):,}",
                    f"{int(group['confirmed_count']):,}",
                    f"{int(group['bid_candidate_count']):,}",
                    f"₩{int(group['total_amount_krw']):,}",
                    str(group["items_summary"]),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if column == 0:
                        item.setData(
                            Qt.ItemDataRole.UserRole, str(group["date"])
                        )
                    if column in {1, 2, 3, 4}:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    if column in {4, 5}:
                        item.setToolTip(value)
                    self.band_daily_table.setItem(row_index, column, item)
                self.band_daily_table.setRowHeight(row_index, 28)
        finally:
            self.band_daily_table.blockSignals(False)

    @staticmethod
    def _band_date_for_row(row: Mapping[str, Any]) -> str:
        posted_at = str(row.get("posted_at") or "").strip()
        return posted_at[:10] if posted_at else "날짜 미상"

    def _on_band_daily_date_clicked(self, row: int, _column: int) -> None:
        date_item = self.band_daily_table.item(row, 0)
        if date_item is None:
            return
        selected_date = str(
            date_item.data(Qt.ItemDataRole.UserRole) or date_item.text()
        )
        combo_index = self.band_date_combo.findData(selected_date)
        if combo_index < 0:
            return
        self.band_date_combo.setCurrentIndex(combo_index)
        self._apply_band_filters()

    def _clear_band_date_filter(self) -> None:
        self.band_daily_table.clearSelection()
        if self.band_date_combo.currentIndex() != 0:
            self.band_date_combo.setCurrentIndex(0)
        else:
            self._band_date_filter = ""
            self._apply_band_filters()

    def _apply_band_scan_result(self, result: object) -> None:
        raw_rows: object = None
        if isinstance(result, Mapping):
            raw_rows = result.get("rows")
        elif isinstance(result, (list, tuple)):
            raw_rows = result
        rows = (
            [dict(row) for row in raw_rows if isinstance(row, Mapping)]
            if isinstance(raw_rows, (list, tuple))
            else []
        )
        if self.session_tabs.currentIndex() != 2:
            self.session_tabs.setCurrentIndex(2)
        self._band_scan_rows = rows
        self._render_band_rows(rows)

    @staticmethod
    def _match_band_post(
        title: str,
        brand: str,
        size: str,
        skus: Sequence[tuple[str, str, str, str]],
    ) -> tuple[str, str]:
        normalized_title = normalize_exact_match_title(title)
        if not normalized_title and not brand:
            return "", "미매칭"
        fallback: tuple[str, str] | None = None
        for sku_id, sku_title, sku_brand, sku_size in skus:
            if normalized_title and normalized_title == sku_title:
                return sku_id, "게시물 제목 완전 일치"
            if brand and sku_brand and brand == sku_brand:
                if size and size == sku_size:
                    fallback = fallback or (sku_id, "브랜드·사이즈 일치")
                elif normalized_title and sku_title and (
                    normalized_title in sku_title or sku_title in normalized_title
                ):
                    fallback = fallback or (sku_id, "브랜드·제목 포함 일치")
        return fallback or ("", "미매칭")

    def _scan_band_sales(self) -> None:
        if self._task is not None:
            QMessageBox.information(
                self,
                "작업 진행 중",
                "현재 작업이 끝난 뒤 다시 시도해 주세요.",
            )
            return
        command = self._command("scan_band_own_posts_with_matches")
        if command is None:
            command = self._command("find_band_sold_match_candidates")
            if command is None:
                QMessageBox.warning(
                    self,
                    "서비스 미연결",
                    "밴드 판매완료 스캔 서비스가 연결되지 않았습니다.",
                )
                return
            self._launch(
                "밴드 판매완료 스캔 중…",
                lambda report: command(
                    progress_callback=report,
                    background=bool(
                        getattr(self._runtime, "chrome_background_mode", False)
                    ),
                ),
                session_context=("band", "default"),
            )
            return
        background = bool(getattr(self._runtime, "chrome_background_mode", False))
        title = (
            "밴드 판매완료 스캔 중… (숨김)"
            if background
            else "밴드 판매완료 스캔 중… (크롬 표시)"
        )
        self.progress.setFormat(title)
        self.task_progress.emit(0, 0, title)
        self._start_task(
            _MatrixTask(
                lambda report: command(
                    days=30, background=background, progress_callback=report
                ),
                self,
            ),
            "band_scan",
            session_context=("band", "default"),
        )

    def _run_band_comment_permission(self, target_label: str) -> None:
        """Immediately switch the Damine Band comment permission."""
        if self.store_profile_id != "damine":
            return
        if self._task is not None:
            QMessageBox.information(
                self, "작업 진행 중", "현재 작업이 끝난 뒤 다시 시도해 주세요."
            )
            return
        command = self._command("set_band_comment_permission")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "밴드 댓글 권한 서비스가 연결되지 않았습니다."
            )
            return
        background = bool(getattr(self._runtime, "chrome_background_mode", False))
        mode = "블라인드" if background else "크롬 표시"
        title = f"밴드 댓글 권한 변경 중… ({target_label} · {mode})"
        self.band_permission_status_label.setText(title)
        self.progress.setFormat(title)
        self.task_progress.emit(0, 0, title)
        self._start_task(
            _MatrixTask(
                lambda _report: command(target_label, background=background),
                self,
            ),
            "band_permission",
            session_context=("band", "default"),
        )

    def _confirm_selected_band_sales(self) -> None:
        matched: list[SimpleNamespace] = []
        band_only: list[tuple[str, int]] = []
        for row in range(self.band_sold_table.rowCount()):
            check = self.band_sold_table.item(row, 0)
            if check is None or check.checkState() != Qt.CheckState.Checked:
                continue
            sku_id = str(check.data(Qt.ItemDataRole.UserRole) or "")
            row_data = check.data(Qt.ItemDataRole.UserRole + 3)
            if not isinstance(row_data, Mapping):
                continue
            post_url = str(check.data(Qt.ItemDataRole.UserRole + 1) or "")
            if not post_url:
                continue
            sold_price = int(row_data.get("sold_price_krw") or 0)
            if sku_id:
                matched.append(
                    SimpleNamespace(
                        sku_id=sku_id,
                        account_id=str(
                            check.data(Qt.ItemDataRole.UserRole + 2) or "default"
                        ),
                        post_url=post_url,
                        sold_price_krw=sold_price,
                    )
                )
            else:
                band_only.append(
                    (post_url, sold_price or int(row_data.get("list_price_krw") or 0))
                )
        if not matched and not band_only:
            QMessageBox.information(
                self,
                "판매 확정",
                "먼저 판매 확정할 밴드 행을 선택해 주세요.",
            )
            return
        answer = QMessageBox.question(
            self,
            "밴드 판매 확정",
            f"매칭된 {len(matched)}건은 OS SOLD(band) 처리 후 번개장터 상품을 숨기고, "
            f"밴드 단독 {len(band_only)}건은 밴드 판매 기록으로 저장합니다.\n"
            "밴드 게시글은 수정·삭제하지 않습니다.\n\n계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        command = self._command("confirm_band_sold_match_candidates")
        if matched and command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "밴드 판매 확정 서비스가 연결되지 않았습니다.",
            )
            return
        self._band_scan_rows = []

        def confirm_sales(report: Callable[[int, int, str], None]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            if matched and command is not None:
                result["matched"] = command(matched, progress_callback=report)
            if band_only:
                with self._db.write_transaction() as conn:
                    for post_url, sold_price in band_only:
                        conn.execute(
                            """
                            UPDATE band_market_posts
                            SET is_sold = 1,
                                sold_price_krw = COALESCE(NULLIF(?, 0), list_price_krw),
                                unsold_reason = 'CONFIRMED_BAND_ONLY'
                            WHERE post_url = ? AND is_own_post = 1;
                            """,
                            (sold_price, post_url),
                        )
                result["band_only_confirmed"] = len(band_only)
            return result

        self._launch(
            "선택 판매 확정 처리 중…",
            confirm_sales,
        )

    def _refresh_band_session_after_task(self) -> None:
        if self.session_tabs.currentIndex() == 2 and not self._band_scan_rows:
            self._refresh_band_sold_table()
        elif self.session_tabs.currentIndex() == 3:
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
                "ALL": "전체 연동" if key == "operating_status" else "전체",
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
        if self._task is not None:
            self._reload_pending = True
            return
        if self.session_tabs.currentIndex() == 3:
            self._reload_sold_reconcile_tab()
        filters = self._filters()
        task = _MatrixTask(
            lambda _report: InventoryMatrixRepository(self._db).list_page(
                filters,
                page=self._page,
                page_size=PAGE_SIZE,
                sort_by=self._sort_by,
                sort_dir=self._sort_dir,
            ),
            self,
        )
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
            if self.session_tabs.currentIndex() == 3:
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
        if not self._selected(ids):
            return
        answer = QMessageBox.warning(
            self,
            "번개장터 원격 삭제 확인",
            f"선택한 {len(ids)}개 상품을 번개장터에서 삭제합니다.\n"
            "원격 삭제가 확인된 경우 연결된 원장 상품도 정리됩니다.\n\n계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            QMessageBox.information(self, "원격 삭제", "원격 삭제를 취소했습니다.")
            return
        command = self._command("delete_bunjang_remote_and_ledger")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 원격 삭제 파이프라인이 연결되지 않았습니다."
            )
            return
        self._launch(
            "원격 삭제 확인 및 원장 정리 중…",
            lambda report: command(list(ids), progress_callback=report),
            session_context=("bunjang", "default"),
        )

    @staticmethod
    def _result_summary(result: object) -> str:
        if isinstance(result, dict):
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


__all__ = ["InventoryMatrixView", "InventorySortProxyModel", "InventoryTableModel"]

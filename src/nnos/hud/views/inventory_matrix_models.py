"""Qt table models and lightweight worker used by the inventory matrix."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from PyQt6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QSize,
    QSortFilterProxyModel,
    Qt,
    QThread,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import QColor, QImage, QImageReader, QPixmap
from PyQt6.QtWidgets import QWidget

from nnos.domain.entities import KST
from nnos.hud.theme import SUCCESS, WARNING, status_color, status_label
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRow
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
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
    "채널 연동",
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

class InventoryTableModel(QAbstractTableModel):
    """Small Python row store presented through Qt's virtualized table API."""

    thumbnail_loaded = pyqtSignal(str, object, arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._rows: list[InventoryMatrixRow] = []
        self._checked: dict[str, None] = {}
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
        """Return all checked SKU IDs across all pages (current page first)."""
        visible_checked = [row.sku_id for row in self._rows if row.sku_id in self._checked]
        visible_set = set(visible_checked)
        other_pages = [sku_id for sku_id in self._checked if sku_id not in visible_set]
        return tuple(visible_checked + other_pages)

    def set_rows(
        self, rows: list[InventoryMatrixRow], *, preserve_selection: bool = True
    ) -> None:
        self.beginResetModel()
        self._rows = rows
        if not preserve_selection:
            available = {row.sku_id for row in rows}
            for sku_id in list(self._checked):
                if sku_id not in available:
                    self._checked.pop(sku_id, None)
        self.endResetModel()

    def clear_checked_sku_ids(self) -> None:
        """Clear all selected SKU IDs across every page."""
        if not self._checked:
            return
        self._checked.clear()
        if not self._rows:
            return
        top = self.index(0, 0)
        bottom = self.index(len(self._rows) - 1, 0)
        self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.CheckStateRole])

    def set_checked_sku_ids(self, sku_ids: Sequence[str], *, checked: bool) -> None:
        """Select or deselect a batch of rows across all pages without rebuilding."""
        ordered_req = [str(sku_id) for sku_id in sku_ids if str(sku_id)]
        if not ordered_req:
            return
        changed = False
        if checked:
            for sku_id in ordered_req:
                if sku_id not in self._checked:
                    self._checked[sku_id] = None
                    changed = True
        else:
            for sku_id in ordered_req:
                if sku_id in self._checked:
                    self._checked.pop(sku_id, None)
                    changed = True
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
        if role == Qt.ItemDataRole.ToolTipRole and row.channel_recommendation:
            return row.channel_recommendation_reason or row.channel_recommendation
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
        if role == Qt.ItemDataRole.TextAlignmentRole and column in {0, 10, 11, 14, 15, 16}:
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
            self._registered_text(row),
            self._views_text(row),
            self._channel_badge_text(row),
        )
        return values[column]

    @staticmethod
    def _registered_text(row: InventoryMatrixRow) -> str:
        raw = row.registered_at or "미등록"
        short_date = raw[5:10] if len(raw) >= 10 and raw[4] == "-" else raw
        age = row.age_days if row.age_days is not None else "—"
        return f"{short_date} ({age}일)"

    @staticmethod
    def _channel_badge_text(row: InventoryMatrixRow) -> str:
        badges: list[str] = []
        if row.bunjang_linked or row.pid:
            badges.append("⚡")
        if row.band_linked or row.band_only:
            badges.append("🟢")
        base = " · ".join(badges) if badges else "미등록"
        if row.channel_recommendation:
            return f"{base} ({row.channel_recommendation})"
        return base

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
            self._checked[sku_id] = None
        else:
            self._checked.pop(sku_id, None)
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
            row.channel_recommendation,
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

__all__ = ["InventoryMatrixRow", "InventorySortProxyModel", "InventoryTableModel"]

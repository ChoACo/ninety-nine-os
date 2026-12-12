"""Layer-5 product photo review, catalog editing, and analysis workspace."""

from __future__ import annotations

import inspect
import re
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import cast

from PyQt6.QtCore import (
    QItemSelectionModel,
    QSize,
    Qt,
    QThread,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QKeyEvent,
    QKeySequence,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.channels.bunjang.exporter import IMAGE_LIMIT_PER_PRODUCT
from nnos.channels.fruits.mapper import map_sku_to_fruits
from nnos.domain.categories import (
    BUNJANG_LEAVES_BY_ID,
    is_size_exempt_category,
    resolve_category_id,
)
from nnos.domain.entities import LiquidateTransitionCommand, Sku, SkuMedia
from nnos.domain.enums import ChannelCode, GenderTarget, MediaRole, ShotType, SkuState
from nnos.domain.media_order import (
    effective_media,
    studio_shadow_original_map,
)
from nnos.domain.normalization import normalize_size
from nnos.domain.uid import compute_item_uid
from nnos.hud.theme import ERROR, MUTED, SUCCESS, WARNING, status_label
from nnos.hud.widgets.image_canvas import AspectImageCanvas
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.hud.widgets.thumbnails import load_thumbnail_pixmap
from nnos.intelligence.grouping import sort_images_chronologically
from nnos.ledger.grouping_cache_repo import GroupingCacheRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

FolderImport = Callable[[Path], object]
AnalyzeCommand = Callable[..., object]
StudioCommand = Callable[..., object]
TryonCommand = Callable[[str], object]
SaveCommand = Callable[[str, int, dict[str, object]], Sku]
ShotTypeCommand = Callable[[str, ShotType], SkuMedia]
RegroupCommand = Callable[[str], tuple[str, ...]]
ChannelCommand = Callable[[str, str], object]
LookbookCommand = Callable[[str, str], object]
BatchBunjangCommand = Callable[..., object]
BandDirectReserveCommand = Callable[..., object]
BandSessionErrorPrompt = Callable[[str, str], object]
ManualBunjangExportCommand = Callable[[list[str], Path], object]
RecordSaleOutcomeCommand = Callable[[str, int, str, str], object]
BunjangRecoveryImport = Callable[[Path], object]
HideBunjangCommand = Callable[[list[str]], object]
PushBunjangUpdatesCommand = Callable[..., object]
SetBunjangHiddenBatchCommand = Callable[..., object]
DeleteBunjangRemoteCommand = Callable[..., object]
BunjangLiveListSyncCommand = Callable[[], object]
ProgressReporter = Callable[[int, int, str], None]
BackgroundOperation = Callable[[ProgressReporter], object]
_PROGRESS_THROTTLE_NS = 120_000_000
_THUMBNAIL_CACHE_LIMIT = 512


@dataclass(frozen=True, slots=True)
class _StudioBatchResult:
    """Per-SKU outcomes for a sequential studio cutout batch."""

    completed_sku_ids: tuple[str, ...]
    skipped_sku_ids: tuple[str, ...]
    failures: tuple[tuple[str, str], ...]


@dataclass(frozen=True, slots=True)
class _AnalysisBatchResult:
    """Per-SKU outcomes for a parallel AI analysis batch."""

    completed_sku_ids: tuple[str, ...]
    failures: tuple[tuple[str, str], ...]

PREMIUM_TRYON_CONFIRMATION_TEXT = (
    "선택한 상품 1벌에만 상업용 FASHN 모델 착샷을 생성합니다.\n"
    "예상 비용: 약 $0.075 (약 100원)\n\n"
    "진행하시겠습니까?"
)
LOOKBOOK_MODEL_OPTIONS = (
    ("Gemini 3.1 Flash Image (~95원)", "google/gemini-3.1-flash-image", 95),
    ("GPT Image 2 (~20원)", "openai/gpt-image-2", 20),
)


class _BackgroundTask(QThread):
    """Run one long-running workspace command without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    outcome = pyqtSignal(bool, object, arguments=())

    def __init__(self, operation: BackgroundOperation, parent: QWidget) -> None:
        super().__init__(parent)
        self._operation = operation
        self._progress_lock = Lock()
        self._last_progress_ns = 0

    def _report_progress(self, current: int, total: int, label: str) -> None:
        now = time.monotonic_ns()
        is_final = current == total
        with self._progress_lock:
            if not is_final and now - self._last_progress_ns < _PROGRESS_THROTTLE_NS:
                return
            self._last_progress_ns = now
        self.progress.emit(current, total, label)

    def run(self) -> None:
        try:
            result = self._operation(self._report_progress)
        except Exception as exc:
            self.outcome.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.outcome.emit(True, result)


class _SaleOutcomeDialog(QDialog):
    """Small optional form for manually confirming actual proceeds."""

    def __init__(self, current_price_krw: int, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("판매 확정 · 실거래가 기록")
        self.setMinimumWidth(380)
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.price_input = QSpinBox()
        self.price_input.setRange(1, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        self.price_input.setValue(max(1, current_price_krw))
        form.addRow("최종 실거래가", self.price_input)
        self.channel_input = QComboBox()
        for label, code in (
            ("번개장터", "BUNJANG"),
            ("채팅 네고", "DIRECT_CHAT"),
            ("당근", "KARROT"),
            ("후루츠", "FRUITS"),
            ("밴드", "BAND"),
            ("기타", "OTHER"),
        ):
            self.channel_input.addItem(label, code)
        form.addRow("판매 채널", self.channel_input)
        self.notes_input = QLineEdit()
        self.notes_input.setPlaceholderText("선택 · 네고/판매 메모")
        form.addRow("메모", self.notes_input)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def final_price_krw(self) -> int:
        return self.price_input.value()

    @property
    def channel_code(self) -> str:
        return str(self.channel_input.currentData())

    @property
    def notes(self) -> str:
        return self.notes_input.text().strip()


class _BandDirectReservationDialog(QDialog):
    """Account and start-time options for direct BAND-only reservations."""

    def __init__(self, sku_count: int, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle("네이버밴드 단독 예약 설정")
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        notice = QLabel(
            f"선택한 {sku_count}벌을 번개장터 등록 없이 네이버밴드에만 예약 발행합니다.\n"
            "본문은 2줄 형식(제목 + 10,000원/5,000원)으로 자동 생성됩니다."
        )
        notice.setWordWrap(True)
        layout.addWidget(notice)

        form = QFormLayout()
        self.account_combo = QComboBox()
        for label, accounts in (
            ("계정 1 + 계정 2 자동 분산", ("default", "slot2")),
            ("계정 1만 (default)", ("default",)),
            ("계정 2만 (slot2)", ("slot2",)),
        ):
            self.account_combo.addItem(label, accounts)
        form.addRow("예약 계정", self.account_combo)

        self.start_hour_spin = QSpinBox()
        self.start_hour_spin.setRange(0, 23)
        self.start_hour_spin.setValue(10)
        self.start_hour_spin.setSuffix("시")
        form.addRow("시작 시각", self.start_hour_spin)

        self.start_minute_combo = QComboBox()
        for minute in (0, 10, 20, 30, 40, 50):
            self.start_minute_combo.addItem(f"{minute:02d}분", minute)
        form.addRow("시작 분", self.start_minute_combo)

        self.interval_combo = QComboBox()
        for interval in (10, 20, 30, 60):
            self.interval_combo.addItem(f"{interval}분", interval)
        form.addRow("게시 간격", self.interval_combo)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def reservation_options(self) -> dict[str, object]:
        accounts = self.account_combo.currentData()
        return {
            "accounts": tuple(accounts) if isinstance(accounts, (tuple, list)) else (),
            "start_hour_kst": self.start_hour_spin.value(),
            "start_minute_kst": int(self.start_minute_combo.currentData() or 0),
            "interval_minutes": int(self.interval_combo.currentData() or 10),
        }


class _InventoryList(QListWidget):
    delete_pressed = pyqtSignal(arguments=())

    def resizeEvent(self, event: object) -> None:
        super().resizeEvent(event)  # type: ignore[arg-type]
        viewport = self.viewport()
        if viewport is None:
            return
        # QListView keeps a small horizontal item inset even with the
        # horizontal scrollbar disabled; reserve it so item widgets never
        # extend underneath the vertical scrollbar.
        width = max(0, viewport.width() - 8)
        for row in range(self.count()):
            item = self.item(row)
            if item is None:
                continue
            item.setSizeHint(QSize(width, item.sizeHint().height()))

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        if event is None:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Delete:
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _FilmstripList(QListWidget):
    """Horizontal photo strip that forwards Delete to media removal."""

    delete_pressed = pyqtSignal(arguments=())

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        if event is None:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Delete:
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class _ReviewCanvas(AspectImageCanvas):
    """Aspect canvas that can delete the currently selected photo via Delete."""

    delete_pressed = pyqtSignal(arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setToolTip("사진을 클릭한 뒤 Delete 키로 선택 사진을 삭제할 수 있습니다.")

    def keyPressEvent(self, event: QKeyEvent | None) -> None:
        if event is None:
            super().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Delete:
            self.delete_pressed.emit()
            event.accept()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent | None) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        super().mousePressEvent(event)


_STATE_FILTERS = (
    ("작업 대기 (미등록)", "UNLISTED"),
    ("동기화 · 활성 상품 (전체)", "SYNCED_ACTIVE"),
    ("폐기됨", SkuState.LIQUIDATED.value),
)
_DRAFT_STATES = (
    SkuState.SOURCED,
    SkuState.PHOTOGRAPHED,
    SkuState.ANALYZED,
)
_SHOT_LABELS = {
    ShotType.FRONT: "정면",
    ShotType.BACK: "후면",
    ShotType.UPPER: "상반신",
    ShotType.DETAIL: "디테일",
    ShotType.DEFECT: "하자",
    ShotType.TAG: "목택",
    ShotType.CARE_LABEL: "케어택",
}
_STATE_LABELS = {
    SkuState.SOURCED: "입고",
    SkuState.PHOTOGRAPHED: "촬영",
    SkuState.ANALYZED: "분석",
    SkuState.LISTED: "등록",
    SkuState.ROTATING: "순환",
    SkuState.SOLD: "판매",
    SkuState.LIQUIDATED: "폐기",
}
_FILENAME_CAPTURE_TIME = re.compile(r"(?<!\d)(\d{8})_(\d{6})(?!\d)")

_INVENTORY_CARD_QSS = """
QListWidget#inventoryList, QListWidget#filmstrip {
    background-color: #121212;
    border: 0;
}
QListWidget#inventoryList::item, QListWidget#filmstrip::item {
    background: transparent;
    border: 0;
    padding: 0;
}
QLabel#inventoryThumbnail, QLabel#filmstripThumbnailImage,
QLabel#inventoryTitle, QLabel#inventoryPhotoCount, QLabel#inventoryPrice,
QLabel#inventoryProgressLabel, QWidget#inventoryProgress {
    background: transparent;
    border: 0;
    padding: 0;
}
QFrame#inventoryCard {
    background-color: #1a1a1d;
    border: 1px solid #29292d;
    border-radius: 9px;
}
QFrame#inventoryCard[selected="true"] {
    background-color: #26262b;
    border: 1px solid #85858f;
}
QLabel#inventoryTitle {
    color: #f4f4f5;
    font-size: 13px;
    font-weight: 600;
}
QLabel#inventoryPhotoCount {
    color: #f4f4f5;
    font-size: 12px;
    font-weight: 700;
}
QLabel#inventoryPrice {
    color: #b8b8c0;
    font-size: 11px;
}
QLabel#inventoryState {
    color: #c9c9d1;
    background-color: #2b2b31;
    border: 1px solid #38383f;
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 10px;
}
QLabel#inventoryProgressLabel {
    color: #bcbcc4;
    font-size: 10px;
}
QProgressBar#inventoryProgressBar {
    background-color: #2b2b31;
    border: 0;
    border-radius: 3px;
    min-height: 6px;
    max-height: 6px;
}
QProgressBar#inventoryProgressBar::chunk {
    background-color: #f4f4f5;
    border-radius: 3px;
}
QFrame#filmstripThumbnail {
    background-color: #1a1a1d;
    border: 2px solid #2b2b31;
    border-radius: 9px;
}
QFrame#filmstripThumbnail[selected="true"] {
    background-color: #26262b;
    border: 2px solid #f4f4f5;
}
QLabel#filmstripNumber {
    background-color: rgba(18, 18, 18, 225);
    color: #ffffff;
    border: 1px solid rgba(255, 255, 255, 135);
    border-radius: 9px;
    font-size: 11px;
    font-weight: 700;
}
"""


class _ElidedLabel(QLabel):
    """Single-line label that paints an ellipsis without losing full text."""

    def __init__(self, text: str, parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(0)

    def paintEvent(self, event: QPaintEvent | None) -> None:
        del event
        painter = QPainter(self)
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, rect.width()
        )
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.drawText(
            rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            elided,
        )


class _InventoryCard(QFrame):
    """Large-thumbnail inventory row with an opt-in per-SKU progress row."""

    def __init__(
        self,
        sku: Sku,
        media_count: int,
        thumbnail: QPixmap,
        *,
        shipping_hold: bool = False,
        bunjang_dirty: bool = False,
        bunjang_synced: bool = False,
        bunjang_hidden: bool | None = None,
        bunjang_registered_at: str | None = None,
        bunjang_views: int | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.sku_id = sku.sku_id
        self.setObjectName("inventoryCard")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setMinimumWidth(0)
        self.setMinimumHeight(86)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

        root = QHBoxLayout(self)
        root.setContentsMargins(5, 7, 10, 7)
        root.setSpacing(7)

        self.thumbnail_label = QLabel()
        self.thumbnail_label.setObjectName("inventoryThumbnail")
        self.thumbnail_label.setFixedSize(72, 72)
        self.thumbnail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_label.setPixmap(thumbnail)
        root.addWidget(self.thumbnail_label)

        info = QVBoxLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setSpacing(2)
        identity = sku.title.strip() or " · ".join(
            part for part in (sku.brand.strip(), sku.size.strip()) if part
        ) or "상품명 미입력"
        self.title_label = _ElidedLabel(identity)
        self.title_label.setObjectName("inventoryTitle")
        self.title_label.setToolTip(identity)
        info.addWidget(self.title_label)

        meta = QHBoxLayout()
        meta.setContentsMargins(0, 0, 0, 0)
        meta.setSpacing(7)
        self.price_label = QLabel(f"{sku.base_list_price_krw:,}원")
        self.price_label.setObjectName("inventoryPrice")
        meta.addWidget(self.price_label)
        separator = QLabel("·")
        separator.setObjectName("inventoryPrice")
        meta.addWidget(separator)
        self.photo_count_label = QLabel(f"사진 {media_count}장")
        self.photo_count_label.setObjectName("inventoryPhotoCount")
        meta.addWidget(self.photo_count_label)
        meta.addStretch(1)
        state_text = (
            "수정 미반영"
            if bunjang_dirty
            else "출고 확인 필요"
            if shipping_hold
            else "동기화됨"
            if bunjang_synced
            else status_label(sku.state.value)
        )
        if bunjang_hidden is not None:
            state_text = (
                f"{state_text} · " if bunjang_dirty or shipping_hold else ""
            ) + ("숨김" if bunjang_hidden else "판매중")
        self.state_label = QLabel("●")
        self.state_label.setObjectName("inventoryState")
        self.state_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        tint = (
            ERROR if shipping_hold else WARNING if bunjang_dirty
            else SUCCESS if bunjang_synced else MUTED
        )
        self.state_label.setStyleSheet(f"color: {tint}; font-size: 14px; font-weight: 800;")
        self.state_label.setToolTip(state_text)
        meta.addWidget(self.state_label)
        info.addLayout(meta)

        self.progress_container = QWidget()
        self.progress_container.setObjectName("inventoryProgress")
        progress_row = QHBoxLayout(self.progress_container)
        progress_row.setContentsMargins(0, 0, 0, 0)
        progress_row.setSpacing(6)
        self.progress_label = QLabel()
        self.progress_label.setObjectName("inventoryProgressLabel")
        progress_row.addWidget(self.progress_label)
        self.progress_bar = QProgressBar()
        self.progress_bar.setObjectName("inventoryProgressBar")
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setTextVisible(False)
        self.progress_bar.setFixedHeight(6)
        progress_row.addWidget(self.progress_bar, 1)
        info.addWidget(self.progress_container)
        root.addLayout(info, 1)
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.set_progress(None)
        self.set_selected(False)

    @property
    def is_busy(self) -> bool:
        return not self.progress_container.isHidden()

    @property
    def recommended_height(self) -> int:
        return 112 if self.is_busy else 92

    def set_progress(self, label: str | None) -> None:
        if label:
            self.progress_label.setText(label)
            self.progress_bar.setVisible(True)
            self.progress_container.setVisible(True)
        else:
            self.progress_label.clear()
            self.progress_bar.setVisible(False)
            self.progress_container.setVisible(False)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", selected)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


class _FilmstripThumbnail(QFrame):
    """Square numbered thumbnail card used by the media filmstrip."""

    def __init__(
        self,
        number: int,
        thumbnail: QPixmap,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("filmstripThumbnail")
        self.setFixedSize(96, 96)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.thumbnail_label = QLabel(self)
        self.thumbnail_label.setObjectName("filmstripThumbnailImage")
        self.thumbnail_label.setGeometry(4, 4, 88, 88)
        self.thumbnail_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumbnail_label.setPixmap(thumbnail)
        self.number_label = QLabel(str(number), self)
        self.number_label.setObjectName("filmstripNumber")
        self.number_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.number_label.setFixedSize(19, 19)
        self.number_label.move(7, 7)
        self.number_label.raise_()
        self.set_selected(False)

    def set_selected(self, selected: bool) -> None:
        self.setProperty("selected", selected)
        style = self.style()
        if style is not None:
            style.unpolish(self)
            style.polish(self)
        self.update()


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _capture_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        captured = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return captured.replace(tzinfo=UTC) if captured.tzinfo is None else captured.astimezone(UTC)


def _sku_capture_sort_key(
    sku_code: str, media: list[SkuMedia]
) -> tuple[int, datetime, str]:
    capture_times: list[datetime] = []
    for item in media:
        captured = _capture_datetime(item.captured_at)
        if captured is None:
            match = _FILENAME_CAPTURE_TIME.search(Path(item.original_path).stem)
            if match is not None:
                try:
                    captured = datetime.strptime(
                        "".join(match.groups()), "%Y%m%d%H%M%S"
                    ).replace(tzinfo=UTC)
                except ValueError:
                    captured = None
        if captured is not None:
            capture_times.append(captured)
    if capture_times:
        return (0, min(capture_times), sku_code)
    return (1, datetime.max.replace(tzinfo=UTC), sku_code)


class _ChipGroup(QWidget):
    """Compact exclusive set of pill-shaped options."""

    def __init__(
        self,
        entries: tuple[tuple[str, str], ...],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        self._group = QButtonGroup(self)
        self._group.setExclusive(True)
        self._buttons: dict[str, QPushButton] = {}
        for label, value in entries:
            button = QPushButton(label)
            button.setCheckable(True)
            button.setStyleSheet(
                "QPushButton { padding: 5px 8px; border-radius: 12px; }"
                "QPushButton:checked { background: #45454d; border-color: #9b9ba3; }"
            )
            self._group.addButton(button)
            self._buttons[value] = button
            row.addWidget(button)
        if self._buttons:
            next(iter(self._buttons.values())).setChecked(True)

    @property
    def selected_value(self) -> str | None:
        button = self._group.checkedButton()
        return next(
            (value for value, candidate in self._buttons.items() if candidate is button),
            None,
        )

    def set_selected(self, value: str) -> bool:
        button = self._buttons.get(value)
        if button is None:
            return False
        button.setChecked(True)
        return True

    def clear_selection(self) -> None:
        self._group.setExclusive(False)
        for button in self._buttons.values():
            button.setChecked(False)
        self._group.setExclusive(True)


class StudioWorkspace(QWidget):
    """Three-column inventory, media, and product-review workspace."""

    status_message = pyqtSignal(str, arguments=())
    channel_action_requested = pyqtSignal(str, str, arguments=())
    sku_progress = pyqtSignal(str, str, arguments=())
    sku_studio_completed = pyqtSignal(str, arguments=())
    sku_analysis_saved = pyqtSignal(str, arguments=())
    skus_changed = pyqtSignal(object, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())

    def __init__(
        self,
        db: object,
        parent: QWidget | None = None,
        *,
        folder_import: FolderImport | None = None,
        analyze_command: AnalyzeCommand | None = None,
        studio_command: StudioCommand | None = None,
        tryon_command: TryonCommand | None = None,
        lookbook_command: LookbookCommand | None = None,
        studio_background_command: Callable[[str, str], object] | None = None,
        studio_background_default: str = "AUTO",
        custom_backgrounds: tuple[str, ...] = (),
        save_command: SaveCommand | None = None,
        shot_type_command: ShotTypeCommand | None = None,
        regroup_command: RegroupCommand | None = None,
        channel_command: ChannelCommand | None = None,
        bunjang_batch_command: BatchBunjangCommand | None = None,
        band_direct_reserve_command: BandDirectReserveCommand | None = None,
        band_session_error_prompt: BandSessionErrorPrompt | None = None,
        hide_bunjang_command: HideBunjangCommand | None = None,
        push_bunjang_updates_command: PushBunjangUpdatesCommand | None = None,
        set_bunjang_hidden_batch_command: SetBunjangHiddenBatchCommand | None = None,
        delete_bunjang_remote_command: DeleteBunjangRemoteCommand | None = None,
        record_sale_outcome_command: RecordSaleOutcomeCommand | None = None,
        show_vton_controls: bool = False,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self.setMinimumHeight(640)
        self._repository = SkuRepository(db)  # type: ignore[arg-type]
        self._uow = LedgerUnitOfWork(db)  # type: ignore[arg-type]
        self._folder_import = folder_import
        self._analyze_command = analyze_command
        self._studio_command = studio_command
        self._tryon_command = tryon_command
        self._lookbook_command = lookbook_command
        self._studio_background_command = studio_background_command
        self._studio_background_default = studio_background_default
        self._custom_backgrounds = custom_backgrounds
        self._save_command = save_command
        self._shot_type_command = shot_type_command
        self._regroup_command = regroup_command
        self._channel_command = channel_command
        self._bunjang_batch_command = bunjang_batch_command
        self._band_direct_reserve_command = band_direct_reserve_command
        self._band_session_error_prompt = band_session_error_prompt
        self._hide_bunjang_command = hide_bunjang_command
        self._push_bunjang_updates_command = push_bunjang_updates_command
        self._set_bunjang_hidden_batch_command = set_bunjang_hidden_batch_command
        self._delete_bunjang_remote_command = delete_bunjang_remote_command
        self._record_sale_outcome_command = record_sale_outcome_command
        self._show_vton_controls = show_vton_controls
        self._thumbnail_cache: OrderedDict[tuple[str, int], QPixmap] = OrderedDict()
        self._sku_progress_lock = Lock()
        self._last_sku_progress_ns: dict[str, int] = {}
        self._active_task: _BackgroundTask | None = None
        self._task_outcome: tuple[bool, object] | None = None
        self._task_success_handler: Callable[[object], None] | None = None
        self._skus: list[Sku] = []
        self._media: list[SkuMedia] = []
        self._shadow_sources: dict[str, SkuMedia] = {}
        self._current_sku: Sku | None = None
        self._selected_media: SkuMedia | None = None
        self._preview_mode = "original"
        self._ai_recommended_price: int | None = None
        self._price_evidence_dialog: PriceEvidenceDialog | None = None
        self._inventory_cards: dict[str, _InventoryCard] = {}
        self._inventory_items: dict[str, QListWidgetItem] = {}
        self._filmstrip_widgets: dict[str, _FilmstripThumbnail] = {}
        self._busy_skus: dict[str, str] = {}
        self._reconcile_channels: dict[str, tuple[str, ...]] = {}
        self.sku_progress.connect(self._apply_sku_progress)
        self.sku_studio_completed.connect(self._refresh_sku_thumbnail)
        self.sku_analysis_saved.connect(self._refresh_after_analysis_sku)

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)
        self._job_buttons: list[QWidget] = []
        root.addWidget(self._build_toolbar())
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_inventory_panel())
        splitter.addWidget(self._build_media_panel())
        splitter.addWidget(self._build_review_panel())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 6)
        splitter.setStretchFactor(2, 4)
        root.addWidget(splitter, 1)
        status_row = QHBoxLayout()
        self.progress_label = QLabel("대기 중")
        self.progress_label.setMinimumWidth(240)
        status_row.addWidget(self.progress_label, 1)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setMinimumWidth(220)
        self.progress_bar.setVisible(False)
        status_row.addWidget(self.progress_bar)
        root.addLayout(status_row)
        self.refresh()

    @property
    def inventory_cards(self) -> dict[str, _InventoryCard]:
        """Cards keyed by SKU id, for progress-state inspection."""
        return self._inventory_cards

    def _build_toolbar(self) -> QWidget:
        toolbar = QHBoxLayout()
        self.import_button = QPushButton("📁 촬영 폴더 불러오기")
        self.import_button.clicked.connect(self._choose_folder)
        self._job_buttons.append(self.import_button)
        toolbar.addWidget(self.import_button)
        self.analyze_selected_button = QPushButton("✨ 선택 AI 분석")
        self.analyze_selected_button.setProperty("variant", "ai")
        self.analyze_selected_button.clicked.connect(self._analyze_selected)
        self._job_buttons.append(self.analyze_selected_button)
        toolbar.addWidget(self.analyze_selected_button)
        self.force_refresh_selected_button = QPushButton("🔄 캐시 무시 재분석")
        self.force_refresh_selected_button.setProperty("variant", "ai")
        self.force_refresh_selected_button.setToolTip(
            "선택 상품의 분석·시세 검수·웹 앵커 캐시를 무시하고 새로 분석합니다."
        )
        self.force_refresh_selected_button.clicked.connect(self._force_refresh_selected)
        self._job_buttons.append(self.force_refresh_selected_button)
        toolbar.addWidget(self.force_refresh_selected_button)
        self.analyze_all_button = QPushButton("✨ 전체 AI 분석")
        self.analyze_all_button.setProperty("variant", "ai")
        self.analyze_all_button.clicked.connect(self._analyze_all)
        self._job_buttons.append(self.analyze_all_button)
        toolbar.addWidget(self.analyze_all_button)
        self.cutout_button = QPushButton("🎨 스튜디오 누끼")
        self.cutout_button.clicked.connect(lambda: self._run_studio("shadow"))
        self._job_buttons.append(self.cutout_button)
        toolbar.addWidget(self.cutout_button)
        self.studio_all_button = QPushButton("🎨 전체 스튜디오 누끼")
        self.studio_all_button.clicked.connect(self._run_studio_all)
        self._job_buttons.append(self.studio_all_button)
        toolbar.addWidget(self.studio_all_button)
        self.studio_background_combo = QComboBox()
        for label, value in (
            ("자동 배경", "AUTO"),
            ("오프화이트", "EDITORIAL_OFFWHITE"),
            ("쿨그레이", "SOFT_COOL_GRAY"),
            ("웜스톤", "WARM_STONE"),
            ("순백", "PURE_WHITE"),
        ):
            self.studio_background_combo.addItem(label, value)
        for filename in self._custom_backgrounds:
            self.studio_background_combo.addItem(f"사용자 배경 · {filename}", filename)
        background_index = self.studio_background_combo.findData(self._studio_background_default)
        self.studio_background_combo.setCurrentIndex(max(0, background_index))
        toolbar.addWidget(self.studio_background_combo)
        self.apply_studio_background_button = QPushButton("배경 변경 재합성")
        self.apply_studio_background_button.clicked.connect(self._apply_studio_background)
        self._job_buttons.append(self.apply_studio_background_button)
        toolbar.addWidget(self.apply_studio_background_button)
        self.lookbook_button = QPushButton("✨ 고가 착샷 생성 (OpenRouter)")
        self.lookbook_button.setProperty("variant", "ai")
        self.lookbook_button.clicked.connect(self._request_openrouter_lookbook)
        self._job_buttons.append(self.lookbook_button)
        toolbar.addWidget(self.lookbook_button)
        self.vton_button = QPushButton("👗 프리미엄 착샷 (선택 1벌)")
        self.vton_button.setProperty("variant", "ai")
        self.vton_button.clicked.connect(self._request_premium_tryon)
        self.vton_button.setVisible(self._show_vton_controls)
        self._job_buttons.append(self.vton_button)
        toolbar.addWidget(self.vton_button)
        toolbar.addStretch(1)
        self.state_filter = QComboBox()
        for label, state in _STATE_FILTERS:
            self.state_filter.addItem(label, state)
        self.state_filter.currentIndexChanged.connect(self.refresh)
        self._job_buttons.append(self.state_filter)
        toolbar.addWidget(QLabel("상태"))
        toolbar.addWidget(self.state_filter)
        container = QWidget()
        container.setLayout(toolbar)
        return container

    def _build_inventory_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        panel.setMinimumWidth(300)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.addWidget(QLabel("재고 · 상품"))
        self.inventory_list = _InventoryList()
        self.inventory_list.setObjectName("inventoryList")
        self.inventory_list.setStyleSheet(_INVENTORY_CARD_QSS)
        self.inventory_list.setMinimumWidth(0)
        self.inventory_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.inventory_list.setSpacing(4)
        self.inventory_list.setUniformItemSizes(False)
        self.inventory_list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.select_all_shortcut = QShortcut(
            QKeySequence(QKeySequence.StandardKey.SelectAll), self.inventory_list
        )
        self.select_all_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.select_all_shortcut.activated.connect(self.inventory_list.selectAll)
        self.inventory_list.currentItemChanged.connect(self._select_sku)
        self.inventory_list.itemSelectionChanged.connect(
            self._sync_inventory_card_selection
        )
        self.inventory_list.itemSelectionChanged.connect(self._update_restore_button)
        self.inventory_list.itemSelectionChanged.connect(self._update_bunjang_hide_button)
        self.inventory_list.delete_pressed.connect(self.delete_selected_skus)
        layout.addWidget(self.inventory_list, 1)
        actions = QHBoxLayout()
        self.merge_button = QPushButton("그룹 병합")
        self.merge_button.clicked.connect(self.merge_selected_skus)
        actions.addWidget(self.merge_button)
        self.split_button = QPushButton("사진 분할")
        self.split_button.clicked.connect(self.split_selected_media)
        actions.addWidget(self.split_button)
        self.delete_button = QPushButton("삭제")
        self.delete_button.clicked.connect(self.delete_selected_skus)
        actions.addWidget(self.delete_button)
        self.restore_button = QPushButton("복구")
        self.restore_button.setEnabled(False)
        self.restore_button.clicked.connect(self.restore_selected_skus)
        actions.addWidget(self.restore_button)
        layout.addLayout(actions)
        self.regroup_button = QPushButton("자동 재분할")
        self.regroup_button.clicked.connect(self.regroup_current_sku)
        self._job_buttons.append(self.regroup_button)
        layout.addWidget(self.regroup_button)
        return panel

    def _build_media_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        header = QHBoxLayout()
        self.preview_title = QLabel("대표 사진")
        header.addWidget(self.preview_title)
        header.addStretch(1)
        self.compare_button = QPushButton("원본 ↔ 스튜디오")
        self.compare_button.clicked.connect(self._cycle_preview_mode)
        header.addWidget(self.compare_button)
        self.delete_photo_button = QPushButton("🗑 선택 사진 삭제")
        self.delete_photo_button.setToolTip(
            "현재 선택한 사진 1장을 상품에서 제거합니다. 원본 파일은 보존됩니다."
        )
        self.delete_photo_button.clicked.connect(self.delete_selected_photo)
        header.addWidget(self.delete_photo_button)
        layout.addLayout(header)
        self.image_canvas = _ReviewCanvas()
        self.image_canvas.delete_pressed.connect(self.delete_selected_photo)
        layout.addWidget(self.image_canvas, 1)
        self.filmstrip = _FilmstripList()
        self.filmstrip.setObjectName("filmstrip")
        self.filmstrip.setStyleSheet(_INVENTORY_CARD_QSS)
        self.filmstrip.setViewMode(QListWidget.ViewMode.IconMode)
        self.filmstrip.setFlow(QListWidget.Flow.LeftToRight)
        self.filmstrip.setWrapping(False)
        self.filmstrip.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.filmstrip.setMovement(QListWidget.Movement.Static)
        self.filmstrip.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.filmstrip.setIconSize(QSize(88, 88))
        self.filmstrip.setGridSize(QSize(100, 100))
        self.filmstrip.setSpacing(3)
        self.filmstrip.setFixedHeight(118)
        self.filmstrip.setHorizontalScrollMode(
            QListWidget.ScrollMode.ScrollPerPixel
        )
        self.filmstrip.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.filmstrip.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.filmstrip.currentItemChanged.connect(self._select_media)
        self.filmstrip.itemSelectionChanged.connect(
            self._update_filmstrip_selection
        )
        self.filmstrip.delete_pressed.connect(self.delete_selected_photo)
        layout.addWidget(self.filmstrip)
        order_row = QHBoxLayout()
        self.set_primary_button = QPushButton("대표 이미지 지정")
        self.set_primary_button.clicked.connect(self.set_selected_media_primary)
        order_row.addWidget(self.set_primary_button)
        self.move_media_up_button = QPushButton("순서 앞")
        self.move_media_up_button.clicked.connect(lambda: self.move_selected_media(-1))
        order_row.addWidget(self.move_media_up_button)
        self.move_media_down_button = QPushButton("순서 뒤")
        self.move_media_down_button.clicked.connect(lambda: self.move_selected_media(1))
        order_row.addWidget(self.move_media_down_button)
        order_row.addStretch(1)
        layout.addLayout(order_row)
        shot_row = QHBoxLayout()
        shot_row.addWidget(QLabel("샷타입"))
        self.shot_buttons: dict[str, QPushButton] = {}
        for shot_type, label in _SHOT_LABELS.items():
            button = QPushButton(label)
            button.setCheckable(True)
            button.clicked.connect(
                lambda _checked=False, shot=shot_type: self._set_shot_type(shot)
            )
            self._job_buttons.append(button)
            self.shot_buttons[label] = button
            shot_row.addWidget(button)
        layout.addLayout(shot_row)
        return panel

    def _build_review_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        root = QVBoxLayout(panel)
        root.setContentsMargins(10, 10, 10, 10)
        root.addWidget(QLabel("상품 검수"))
        self.bunjang_sync_label = QLabel("번개 연결 정보 없음")
        self.bunjang_sync_label.setObjectName("bunjangSyncState")
        self.bunjang_sync_label.setWordWrap(True)
        self.bunjang_sync_label.setStyleSheet(
            "QLabel { padding: 5px 7px; border-radius: 6px; background: #25252a; }"
        )
        root.addWidget(self.bunjang_sync_label)
        readiness_row = QVBoxLayout()
        self.bunjang_readiness_label = QLabel("번개장터 · 상품 선택 필요")
        self.bunjang_readiness_label.setObjectName("channelReadiness")
        self.fruits_readiness_label = QLabel("후루츠패밀리 · 상품 선택 필요")
        self.fruits_readiness_label.setObjectName("channelReadiness")
        for badge in (self.bunjang_readiness_label, self.fruits_readiness_label):
            badge.setWordWrap(True)
            badge.setStyleSheet(
                "QLabel { padding: 5px 7px; border-radius: 6px; background: #25252a; }"
            )
            readiness_row.addWidget(badge)
        root.addLayout(readiness_row)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(2, 2, 2, 2)

        price_row = QHBoxLayout()
        self.price_input = QSpinBox()
        self.price_input.setObjectName("studioPriceInput")
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        price_row.addWidget(self.price_input, 1)
        self.ai_price_button = QPushButton("AI 추천가 적용")
        self.ai_price_button.clicked.connect(self.apply_ai_recommended_price)
        self.ai_price_button.setToolTip("마지막 AI 분석에서 저장한 추천 가격을 적용합니다.")
        price_row.addWidget(self.ai_price_button)
        self.price_evidence_button = QPushButton("📊 가격 산정 근거")
        self.price_evidence_button.setObjectName("priceEvidenceButton")
        self.price_evidence_button.setToolTip(
            "저장된 국내 시세 매물과 단계별 가격 산출 근거를 확인합니다."
        )
        self.price_evidence_button.clicked.connect(self.show_price_evidence)
        self.price_evidence_button.setEnabled(False)
        price_row.addWidget(self.price_evidence_button)
        price_adjust_row = QHBoxLayout()
        price_adjust_row.setContentsMargins(0, 0, 0, 0)
        price_adjust_row.setSpacing(4)
        for amount, label in (
            (-5_000, "-5천"),
            (-1_000, "-1천"),
            (1_000, "+1천"),
            (5_000, "+5천"),
        ):
            button = QPushButton(label)
            button.setObjectName(f"priceAdjust{label.replace('+', 'plus').replace('-', 'minus')}")
            button.clicked.connect(
                lambda _checked=False, delta=amount: self.price_input.setValue(
                    max(0, self.price_input.value() + delta)
                )
            )
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            price_adjust_row.addWidget(button)
        price_widget = QWidget()
        price_layout = QVBoxLayout(price_widget)
        price_layout.setContentsMargins(0, 0, 0, 0)
        price_layout.setSpacing(4)
        price_layout.addLayout(price_row)
        price_layout.addLayout(price_adjust_row)
        form.addRow("가격", price_widget)
        self.price_evidence_label = QLabel("AI 추정가: - (번개 시세 표본 없음)")
        self.price_evidence_label.setObjectName("priceEvidence")
        self.price_evidence_label.setWordWrap(True)
        self.price_evidence_label.setStyleSheet(
            "QLabel#priceEvidence { color: #9a9aa2; font-size: 11px; padding-left: 2px; }"
        )
        form.addRow(self.price_evidence_label)
        self.title_input = QLineEdit()
        self.brand_input = QLineEdit()
        self.category_input = QLineEdit()
        self.model_line_input = QLineEdit()
        self.model_line_input.setPlaceholderText("예: MEXICO 66 NM")
        self.style_code_input = QLineEdit()
        self.style_code_input.setPlaceholderText("예: 1183C522-200")
        form.addRow("상품명", self.title_input)
        form.addRow("브랜드", self.brand_input)
        model_code_row = QHBoxLayout()
        model_line_column = QVBoxLayout()
        model_line_column.addWidget(QLabel("모델명/라인"))
        model_line_column.addWidget(self.model_line_input)
        style_code_column = QVBoxLayout()
        style_code_column.addWidget(QLabel("품번"))
        style_code_column.addWidget(self.style_code_input)
        model_code_row.addLayout(model_line_column)
        model_code_row.addLayout(style_code_column)
        model_code_widget = QWidget()
        model_code_widget.setLayout(model_code_row)
        form.addRow("모델 식별", model_code_widget)
        form.addRow("카테고리", self.category_input)
        self.gender_input = _ChipGroup(
            (("남성", GenderTarget.MEN.value), ("여성", GenderTarget.WOMEN.value),
             ("아동", GenderTarget.KIDS.value), ("공용", GenderTarget.UNISEX.value)),
        )
        form.addRow("성별", self.gender_input)
        size_row = QHBoxLayout()
        self.size_input = _ChipGroup(
            tuple((size, size) for size in ("XS", "S", "M", "L", "XL", "2XL", "Free"))
        )
        size_row.addWidget(self.size_input)
        self.size_custom_input = QLineEdit()
        self.size_custom_input.setPlaceholderText("직접 입력")
        self.size_custom_input.setMaximumWidth(86)
        self.size_custom_input.textEdited.connect(self._size_text_changed)
        for button in self.size_input.findChildren(QPushButton):
            button.clicked.connect(
                lambda _checked=False, chip=button: self.size_custom_input.setText(chip.text())
            )
        size_row.addWidget(self.size_custom_input)
        form.addRow("사이즈", size_row)
        self.condition_input = _ChipGroup(
            tuple(
                (condition, condition)
                for condition in ("새상품", "사용감 없음", "사용감 적음", "사용감 많음")
            )
        )
        form.addRow("상태", self.condition_input)
        self.color_input = QLineEdit()
        form.addRow("색상", self.color_input)
        self.description_input = QTextEdit()
        self.description_input.setMaximumHeight(94)
        form.addRow("상세 설명", self.description_input)
        self.tags_label = QLabel("태그 없음")
        self.tags_label.setWordWrap(True)
        form.addRow("태그", self.tags_label)
        scroll.setWidget(form_widget)
        root.addWidget(scroll, 1)

        self.save_button = QPushButton("💾 수정 저장")
        self.save_button.setProperty("variant", "primary")
        self.save_button.clicked.connect(self.save_current)
        reconcile_row = QHBoxLayout()
        reconcile_row.setContentsMargins(0, 0, 0, 0)
        reconcile_row.setSpacing(4)
        self.reconcile_channel_input = QComboBox()
        self.reconcile_channel_input.setMinimumWidth(72)
        self.reconcile_channel_input.setMaximumWidth(112)
        reconcile_row.addWidget(self.reconcile_channel_input)
        self.release_reconcile_button = QPushButton(
            "✓ 미등록 확인 · 출고 보류 해제"
        )
        self.release_reconcile_button.clicked.connect(self.release_unlisted_reconcile)
        self.release_reconcile_button.setEnabled(False)
        reconcile_row.addWidget(self.release_reconcile_button, 1)
        actions_widget = QWidget()
        actions = QGridLayout(actions_widget)
        actions.setObjectName("studioActionGrid")
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(6)
        actions.setVerticalSpacing(5)
        actions.setColumnStretch(0, 1)
        actions.setColumnStretch(1, 1)
        actions.addWidget(self.save_button, 0, 0)
        reconcile_widget = QWidget()
        reconcile_widget.setLayout(reconcile_row)
        actions.addWidget(reconcile_widget, 0, 1)

        self.bunjang_selected_button = QPushButton("⚡ 번개 선택 등록")
        self.bunjang_selected_button.setProperty("variant", "primary")
        self.bunjang_selected_button.clicked.connect(self._publish_bunjang_selected)
        self._job_buttons.append(self.bunjang_selected_button)
        actions.addWidget(self.bunjang_selected_button, 1, 0)
        self.bunjang_all_button = QPushButton("⚡ 번개 전체 등록")
        self.bunjang_all_button.setProperty("variant", "primary")
        self.bunjang_all_button.clicked.connect(self._publish_bunjang_all)
        self._job_buttons.append(self.bunjang_all_button)
        actions.addWidget(self.bunjang_all_button, 1, 1)
        root.addWidget(actions_widget)
        band_reserve_row = QHBoxLayout()
        band_reserve_row.addStretch(1)
        self.publish_band_selected_button = QPushButton("🟢 선택 밴드 단독 예약")
        self.publish_band_selected_button.clicked.connect(self._publish_band_selected)
        self._job_buttons.append(self.publish_band_selected_button)
        band_reserve_row.addWidget(self.publish_band_selected_button)
        root.addLayout(band_reserve_row)
        self.review_scroll = scroll
        return panel

    def refresh(self, *_args: object) -> None:
        current_id = self._current_sku.sku_id if self._current_sku else None
        scrollbar = self.inventory_list.verticalScrollBar()
        assert scrollbar is not None
        scroll_val = scrollbar.value()
        prev_row = self.inventory_list.currentRow()
        selected_ids = {
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        } if hasattr(self, "inventory_list") else set()
        state = str(self.state_filter.currentData() or "") if hasattr(self, "state_filter") else ""
        with self._repository.db.read_connection() as conn:
            draft_states = tuple(item.value for item in _DRAFT_STATES)
            if state in {"", "UNLISTED"}:
                rows = conn.execute(
                    """
                    SELECT s.* FROM skus AS s
                    WHERE s.state IN (?, ?, ?)
                      AND NOT EXISTS (
                        SELECT 1 FROM channel_listings AS active
                        WHERE active.sku_id = s.sku_id
                          AND active.listing_status = 'ACTIVE'
                      )
                      AND (
                        NOT EXISTS (
                          SELECT 1 FROM channel_listings AS l
                          WHERE l.sku_id = s.sku_id
                        )
                        OR EXISTS (
                          SELECT 1 FROM channel_listings AS l
                          WHERE l.sku_id = s.sku_id
                            AND l.listing_status = 'RECONCILE_REQUIRED'
                        )
                        OR EXISTS (
                          SELECT 1 FROM outbox_jobs AS o
                          WHERE o.sku_id = s.sku_id
                            AND o.job_type = 'PUBLISH'
                            AND o.status = 'RECONCILE_REQUIRED'
                        )
                      );
                    """,
                    draft_states,
                ).fetchall()
            elif state == "SYNCED_ACTIVE":
                rows = conn.execute(
                    """
                    SELECT DISTINCT s.* FROM skus AS s
                    WHERE s.state NOT IN (?, ?)
                      AND EXISTS (
                        SELECT 1 FROM channel_listings AS l
                        WHERE l.sku_id = s.sku_id
                          AND l.remote_listing_id IS NOT NULL
                          AND l.remote_listing_id != ''
                          AND l.listing_status != 'SOLD_HERE'
                      );
                    """,
                    (SkuState.SOLD.value, SkuState.LIQUIDATED.value),
                ).fetchall()
            elif state == "BUNJANG_DIRTY":
                rows = conn.execute(
                    """
                    SELECT DISTINCT s.* FROM skus AS s
                    WHERE json_extract(s.attributes_json, '$.bunjang_sync_dirty') = 1
                      AND EXISTS (
                        SELECT 1 FROM channel_listings AS l
                        WHERE l.sku_id = s.sku_id
                          AND l.channel_code = 'bunjang'
                          AND l.remote_listing_id IS NOT NULL
                          AND l.remote_listing_id != ''
                      );
                    """
                ).fetchall()
            elif state == "LISTED_ACTIVE":
                rows = conn.execute(
                    """
                    SELECT DISTINCT s.* FROM skus AS s
                    WHERE s.state IN (?, ?)
                       OR EXISTS (
                           SELECT 1 FROM channel_listings AS l
                           WHERE l.sku_id = s.sku_id AND l.listing_status = 'ACTIVE'
                       );
                    """,
                    (
                        SkuState.LISTED.value,
                        SkuState.ROTATING.value,
                    ),
                ).fetchall()
            elif state == "ACTIVE":
                rows = conn.execute(
                    """
                    SELECT DISTINCT s.* FROM skus AS s
                    LEFT JOIN channel_listings AS l ON l.sku_id = s.sku_id
                    WHERE s.state IN (?, ?, ?, ?, ?)
                       OR (l.listing_id IS NOT NULL
                           AND s.state NOT IN (?, ?));
                    """,
                    (
                        *draft_states,
                        SkuState.LISTED.value,
                        SkuState.ROTATING.value,
                        SkuState.SOLD.value,
                        SkuState.LIQUIDATED.value,
                    ),
                ).fetchall()
            elif state:
                rows = conn.execute(
                    "SELECT * FROM skus WHERE state = ?;", (state,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM skus;").fetchall()
            hold_rows = conn.execute(
                """
                SELECT sku_id, channel_code FROM channel_listings
                WHERE listing_status = 'RECONCILE_REQUIRED'
                UNION
                SELECT sku_id, channel_code FROM outbox_jobs
                WHERE status = 'RECONCILE_REQUIRED' AND job_type = 'PUBLISH';
                """
            ).fetchall()
            linked_rows = conn.execute(
                """
                SELECT DISTINCT sku_id FROM channel_listings
                WHERE channel_code = 'bunjang'
                  AND remote_listing_id IS NOT NULL
                  AND remote_listing_id != '';
                """
            ).fetchall()

        channels_by_sku: dict[str, set[str]] = {}
        for row in hold_rows:
            channels_by_sku.setdefault(str(row["sku_id"]), set()).add(
                str(row["channel_code"])
            )
        self._reconcile_channels = {
            sku_id: tuple(sorted(channels))
            for sku_id, channels in channels_by_sku.items()
        }
        linked_bunjang_skus = {str(row["sku_id"]) for row in linked_rows}
        from nnos.ledger.mappers import row_to_sku

        self._skus = [row_to_sku(row) for row in rows]
        media_by_sku = {
            sku.sku_id: self._repository.list_media(sku.sku_id) for sku in self._skus
        }
        self._skus.sort(
            key=lambda sku: _sku_capture_sort_key(
                sku.sku_code, media_by_sku[sku.sku_id]
            )
        )
        self.inventory_list.blockSignals(True)
        self.inventory_list.clear()
        self._inventory_cards.clear()
        self._inventory_items.clear()
        selected_item: QListWidgetItem | None = None
        for sku in self._skus:
            media = media_by_sku[sku.sku_id]
            visible_media = effective_media(media)
            primary = next((entry for entry in visible_media if entry.is_primary), None)
            if primary is None:
                primary = next(
                    (
                        entry
                        for entry in visible_media
                        if entry.media_role == MediaRole.STUDIO_SHADOW
                    ),
                    None,
                )
            if primary is None and visible_media:
                primary = visible_media[0]
            thumbnail = (
                self._load_cached_thumbnail(self._media_thumbnail_path(primary))
                if primary is not None
                else QPixmap()
            )
            hold_channels = self._reconcile_channels.get(sku.sku_id, ())
            bunjang_dirty = sku.attributes.get("bunjang_sync_dirty") is True
            bunjang_hidden_value = sku.attributes.get("bunjang_hidden")
            bunjang_hidden = (
                bunjang_hidden_value
                if isinstance(bunjang_hidden_value, bool)
                else None
            )
            registered_at = sku.attributes.get("bunjang_registered_at")
            bunjang_registered_at = (
                registered_at if isinstance(registered_at, str) else None
            )
            views_value = sku.attributes.get("bunjang_views")
            bunjang_views = (
                views_value
                if isinstance(views_value, int) and not isinstance(views_value, bool)
                else None
            )
            card = _InventoryCard(
                sku,
                len(visible_media),
                thumbnail,
                shipping_hold=bool(hold_channels),
                bunjang_dirty=bunjang_dirty,
                bunjang_synced=(
                    sku.sku_id in linked_bunjang_skus and not bunjang_dirty
                ),
                bunjang_hidden=bunjang_hidden,
                bunjang_registered_at=bunjang_registered_at,
                bunjang_views=bunjang_views,
            )
            busy_label = self._busy_skus.get(sku.sku_id)
            if busy_label:
                card.set_progress(busy_label)
            identity = card.title_label.text()
            inventory_state = (
                "미반영"
                if bunjang_dirty
                else "출고 확인필요"
                if hold_channels
                else "동기화됨"
                if sku.sku_id in linked_bunjang_skus
                else _STATE_LABELS[sku.state]
            )
            if bunjang_hidden is not None:
                inventory_state += " · 숨김" if bunjang_hidden else " · 노출중"
            if bunjang_registered_at:
                inventory_state += f" · 등록 {bunjang_registered_at}"
            if bunjang_views is not None:
                inventory_state += f" · 조회 {bunjang_views:,}"
            item = QListWidgetItem(
                f"{identity}\n{sku.base_list_price_krw:,}원 · 사진 {len(visible_media)}장 · "
                f"{inventory_state}"
            )
            item.setData(Qt.ItemDataRole.UserRole, sku.sku_id)
            viewport = self.inventory_list.viewport()
            item.setSizeHint(
                QSize(
                    max(0, viewport.width() - 8) if viewport is not None else 0,
                    card.recommended_height,
                )
            )
            self.inventory_list.addItem(item)
            self.inventory_list.setItemWidget(item, card)
            self._inventory_cards[sku.sku_id] = card
            self._inventory_items[sku.sku_id] = item
            if sku.sku_id == current_id:
                selected_item = item
        self.inventory_list.blockSignals(False)
        if selected_item is not None:
            self.inventory_list.setCurrentItem(
                selected_item, QItemSelectionModel.SelectionFlag.NoUpdate
            )
        elif self.inventory_list.count():
            fallback_row = min(max(prev_row, 0), self.inventory_list.count() - 1)
            selected_item = self.inventory_list.item(fallback_row)
            self.inventory_list.setCurrentRow(fallback_row)
        else:
            self._current_sku = None
            self._media = []
            self._clear_review_panel()
            self._render_media()
        for sku_id in selected_ids:
            selected_to_restore = self._inventory_items.get(sku_id)
            if selected_to_restore is not None:
                selected_to_restore.setSelected(True)
        self._sync_inventory_card_selection()
        self._update_restore_button()
        if selected_item is not None and self.inventory_list.currentItem() is selected_item:
            self._select_sku(selected_item, None)
        scrollbar.setValue(min(scroll_val, scrollbar.maximum()))
        if self._current_sku is not None and hasattr(self, "bunjang_readiness_label"):
            self._update_readiness_badges(self._current_sku)
        self._update_bunjang_hide_button()

    def _update_bunjang_hide_button(self) -> None:
        if not hasattr(self, "hide_bunjang_button"):
            return
        enabled = bool(
            self._active_task is None
            and self._linked_bunjang_sku_ids(self._selected_sku_ids())
        )
        self.hide_bunjang_button.setEnabled(enabled)
        if hasattr(self, "unhide_bunjang_button"):
            self.unhide_bunjang_button.setEnabled(enabled)

    def _hide_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self,
                "번개 상품숨김",
                "선택 상품 중 원격 PID가 연결된 번개장터 상품이 없습니다.",
            )
            return
        names: list[str] = []
        for sku_id in sku_ids:
            names.append(self._bunjang_operator_label(sku_id))
        warning = (
            f"원격 PID가 연결된 번개장터 상품 {len(sku_ids)}건을 상품숨김 처리합니다.\n"
            "판매상태를 판매완료로 바꾸지 않습니다.\n\n"
            + "\n".join(f"• {name}" for name in names[:8])
        )
        if len(names) > 8:
            warning += f"\n외 {len(names) - 8}건"
        answer = QMessageBox.question(
            self,
            "번개 상품숨김 확인",
            warning + "\n\n진행하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        command = self._hide_bunjang_command
        if command is None:
            self.status_message.emit("번개장터 상품숨김 서비스가 연결되지 않았습니다.")
            return
        self._start_background_task(
            "번개장터 선택 상품숨김 중...",
            lambda _progress: command(sku_ids),
            self._finish_bunjang_hide,
        )

    def _finish_bunjang_hide(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        hidden_ids = result.get("hidden_sku_ids", ())
        self.refresh()
        if isinstance(hidden_ids, (list, tuple)) and hidden_ids:
            self.skus_changed.emit(tuple(str(sku_id) for sku_id in hidden_ids))
        self.status_message.emit(
            "번개 상품숨김 완료 · "
            f"숨김 {result.get('hidden_count', 0)}건 · "
            f"확인 필요 {result.get('failed_count', 0)}건 · "
            f"미등록/건너뜀 {result.get('skipped_count', 0)}건"
        )

    def _linked_bunjang_sku_ids(self, sku_ids: Sequence[str]) -> list[str]:
        repository = ListingRepository(self._repository.db)
        linked: list[str] = []
        for sku_id in dict.fromkeys(sku_ids):
            listings = [
                listing
                for listing in repository.list_for_sku(sku_id)
                if listing.channel_code == ChannelCode.BUNJANG
                and bool(listing.remote_listing_id)
            ]
            if listings:
                linked.append(sku_id)
        return linked

    def _push_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self, "번개 수정 반영", "선택 상품 중 번개장터에 연결된 상품이 없습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 수정 반영 확인",
            f"선택한 {len(sku_ids)}벌의 수정 내용(제목·가격·설명·태그·변경된 사진)을 "
            "번개장터에 반영합니다. (숨김 상태는 유지됩니다)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._push_bunjang_updates_command,
            "번개 반영 중...",
            "번개 수정 반영",
            "applied_count",
        )

    def _unhide_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self,
                "번개 숨김 해제",
                "선택 상품 중 원격 PID가 연결된 번개장터 상품이 없습니다.",
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 숨김 해제 확인",
            f"선택한 {len(sku_ids)}벌의 번개장터 상품숨김을 해제합니다. 계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._set_bunjang_hidden_batch_command,
            "숨김해제 중...",
            "번개 숨김 해제",
            "changed_count",
            hidden=False,
        )

    def _delete_bunjang_remote_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self, "번개 원격 삭제", "선택 상품 중 번개장터에 연결된 상품이 없습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 원격 삭제 확인",
            f"선택한 {len(sku_ids)}벌을 번개장터에서 영구 삭제하고 등록 연결을 해제합니다. "
            "계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._delete_bunjang_remote_command,
            "원격 삭제 중...",
            "번개 원격 삭제",
            "deleted_count",
        )

    def _start_bunjang_control_task(
        self,
        sku_ids: Sequence[str],
        command: Callable[..., object] | None,
        stage_label: str,
        action_label: str,
        success_key: str,
        *,
        hidden: bool | None = None,
    ) -> None:
        if command is None:
            self.status_message.emit(f"{action_label} 서비스가 연결되지 않았습니다.")
            return
        ids = tuple(dict.fromkeys(sku_ids))

        def operation(progress: ProgressReporter) -> object:
            if ids:
                self._emit_sku_progress(ids[0], stage_label)

            def report(current: int, total: int, sku_id: str) -> None:
                self._emit_sku_progress(sku_id, "")
                if current < total:
                    self._emit_sku_progress(ids[current], stage_label)
                progress(current, total, f"[{current}/{total}] {action_label} 중...")

            try:
                if hidden is None:
                    return command(list(ids), progress_callback=report)
                return command(list(ids), hidden=hidden, progress_callback=report)
            finally:
                for sku_id in ids:
                    self._emit_sku_progress(sku_id, "")

        def finish(payload: object) -> None:
            result = payload if isinstance(payload, Mapping) else {}
            self.refresh()
            succeeded = int(result.get(success_key, 0))
            skipped = int(result.get("skipped_count", 0))
            failed = int(result.get("failed_count", 0))
            message = f"성공 {succeeded}건 · 스킵 {skipped}건 · 실패 {failed}건"
            success_ids_key = {
                "applied_count": "applied_sku_ids",
                "changed_count": "changed_sku_ids",
                "hidden_count": "hidden_sku_ids",
                "deleted_count": "deleted_sku_ids",
            }.get(success_key)
            success_ids = result.get(success_ids_key, ()) if success_ids_key else ()
            if isinstance(success_ids, (tuple, list)) and success_ids:
                self.skus_changed.emit(tuple(str(sku_id) for sku_id in success_ids))
                labels = [
                    f"• {self._bunjang_operator_label(str(sku_id))}"
                    for sku_id in success_ids[:10]
                ]
                if len(success_ids) > 10:
                    labels.append(f"외 {len(success_ids) - 10}건")
                message += "\n\n완료 상품:\n" + "\n".join(labels)
            failures = result.get("failed", ())
            if isinstance(failures, (tuple, list)) and failures:
                reasons: list[str] = []
                for item in failures[:10]:
                    if not isinstance(item, Mapping):
                        continue
                    sku_id = str(item.get("sku_id", ""))
                    label = self._bunjang_operator_label(sku_id) if sku_id else "?"
                    reasons.append(
                        f"• {label}: {item.get('error', '알 수 없는 오류')}"
                    )
                if len(failures) > 10:
                    reasons.append(f"외 {len(failures) - 10}건")
                if reasons:
                    message += "\n\n실패 사유:\n" + "\n".join(reasons)
            skipped_details = result.get("skipped_details", ())
            if isinstance(skipped_details, (tuple, list)) and skipped_details:
                reasons = [
                    f"• {self._bunjang_operator_label(str(item.get('sku_id', '')))}: "
                    f"{item.get('reason', '수동 검수 필요')}"
                    for item in skipped_details[:10]
                    if isinstance(item, Mapping)
                ]
                if len(skipped_details) > 10:
                    reasons.append(f"외 {len(skipped_details) - 10}건")
                if reasons:
                    message += "\n\n안전 잠금으로 건너뜀:\n" + "\n".join(reasons)
            QMessageBox.information(self, f"{action_label} 완료", message)

        self._start_background_task(
            f"{action_label} 대상 {len(ids)}벌 준비 중...", operation, finish
        )

    def _bunjang_operator_label(self, sku_id: str) -> str:
        sku = self._repository.get_sku(sku_id)
        if sku is None:
            return sku_id or "?"
        remote_pid = next(
            (
                listing.remote_listing_id
                for listing in ListingRepository(self._repository.db).list_for_sku(
                    sku_id
                )
                if listing.channel_code == ChannelCode.BUNJANG
                and listing.remote_listing_id
            ),
            None,
        )
        pid = remote_pid or sku.attributes.get("bunjang_pid") or sku.sku_code
        return f"PID {pid} · {sku.title}" if sku.title else f"PID {pid}"

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "촬영 폴더 불러오기")
        if not folder:
            return
        if self._folder_import is None:
            self.status_message.emit("폴더 등록 서비스가 연결되지 않았습니다.")
            return
        command = self._folder_import
        self._start_background_task(
            "촬영 폴더 불러오는 중...",
            lambda progress: command(Path(folder)),
            self._finish_folder_import,
        )

    def _finish_folder_import(self, result: object) -> None:
        created_ids = getattr(result, "created_sku_ids", result)
        if not isinstance(created_ids, (tuple, list)):
            created_ids = ()
        created = tuple(str(sku_id) for sku_id in created_ids)
        duplicate_count = int(getattr(result, "duplicate_count", 0))
        liquidated_duplicate_count = int(
            getattr(result, "liquidated_duplicate_count", 0)
        )
        errors = tuple(str(error) for error in getattr(result, "errors", ()))
        message = f"불러오기 완료 · 신규 {len(created)}벌"
        if liquidated_duplicate_count:
            message += f", 기존 중복 {duplicate_count}벌(폐기 포함) 스킵"
        else:
            message += f", 기존 중복 {duplicate_count}벌 스킵"
        if errors:
            message += f" · 오류 {len(errors)}건: {'; '.join(errors[:2])}"
            if len(errors) > 2:
                message += f" 외 {len(errors) - 2}건"
        if created:
            filter_data = self.state_filter.currentData()
            if filter_data != "UNLISTED":
                unlisted_index = self.state_filter.findData("UNLISTED")
                if unlisted_index >= 0:
                    self.state_filter.setCurrentIndex(unlisted_index)
            self._current_sku = self._repository.get_sku(created[0])
        self.refresh()
        self.status_message.emit(message)
        if not created and liquidated_duplicate_count:
            guidance = (
                f"이미 폐기된 상품 {liquidated_duplicate_count}벌이 있습니다. "
                "상단 필터를 '폐기'로 바꾸어 복구하거나 새 폴더를 선택하세요."
            )
            QMessageBox.information(self, "이미 폐기된 상품", guidance)

    def _update_restore_button(self, *_args: object) -> None:
        if not hasattr(self, "restore_button"):
            return
        state_filter = str(self.state_filter.currentData() or "")
        eligible_filter = state_filter in {"ACTIVE", SkuState.LIQUIDATED.value}
        selected_ids = self._selected_ids()
        selected_skus = [
            self._repository.get_sku(sku_id) for sku_id in selected_ids
        ]
        self.restore_button.setEnabled(
            eligible_filter
            and bool(selected_skus)
            and all(
                sku is not None and sku.state == SkuState.LIQUIDATED
                for sku in selected_skus
            )
        )

    def restore_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if not self.restore_button.isEnabled() or not sku_ids:
            self.status_message.emit("복구할 폐기 상품을 선택하세요.")
            return
        try:
            restored: list[str] = []
            with self._uow.db.write_transaction():
                for sku_id in sku_ids:
                    sku = self._uow.restore_liquidated_sku(
                        sku_id, actor="studio_workspace"
                    )
                    restored.append(sku.sku_code)
            self.status_message.emit(f"폐기 상품 {len(restored)}개를 촬영 상태로 복구했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _selected_ids(self) -> tuple[str, ...]:
        selected = sorted(
            self.inventory_list.selectedItems(),
            key=self.inventory_list.row,
        )
        current = self.inventory_list.currentItem()
        if not selected and current is not None:
            selected = [current]
        return tuple(
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in selected
        )

    def delete_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if not sku_ids:
            self.status_message.emit("삭제할 상품을 선택하세요.")
            return
        selected_skus = [self._repository.get_sku(sku_id) for sku_id in sku_ids]
        if any(sku is None for sku in selected_skus):
            self.status_message.emit("선택한 상품을 원장에서 찾을 수 없습니다.")
            return
        if any(sku.state == SkuState.SOLD for sku in selected_skus if sku):
            self.status_message.emit("판매 완료 상품은 삭제할 수 없습니다.")
            return
        liquidated_ids = tuple(
            sku_id
            for sku_id, sku in zip(sku_ids, selected_skus, strict=True)
            if sku is not None and sku.state == SkuState.LIQUIDATED
        )
        if len(liquidated_ids) == len(sku_ids):
            confirmation = (
                f"선택한 폐기 상품 {len(liquidated_ids)}건을 원장 DB에서 영구 삭제합니다.\n"
                "(원본 사진 파일은 유지되며 같은 폴더를 다시 불러올 수 있습니다)\n\n"
                "계속하시겠습니까?"
            )
        else:
            confirmation = ""
        unlisted_ids: list[str] = []
        for sku_id, sku in zip(sku_ids, selected_skus, strict=True):
            assert sku is not None
            if sku.state == SkuState.LIQUIDATED:
                continue
            has_listing = self._sku_has_listing(sku_id)
            if sku.state in _DRAFT_STATES and not has_listing:
                unlisted_ids.append(sku_id)
        unlisted_count = len(unlisted_ids)
        registered_count = len(sku_ids) - unlisted_count - len(liquidated_ids)
        if confirmation:
            pass
        elif liquidated_ids:
            confirmation = (
                f"폐기 {len(liquidated_ids)}건은 원장 DB에서 영구 삭제하고, "
                f"미등록 {unlisted_count}건은 완전 삭제, 등록 완료 {registered_count}건은 "
                "폐기 처리합니다. 진행하시겠습니까?"
            )
        elif unlisted_count and not registered_count:
            confirmation = (
                f"선택한 미등록 상품 {unlisted_count}건을 완전히 삭제합니다"
                "(원본 사진 파일은 유지되며 재작업 가능). 진행하시겠습니까?"
            )
        elif unlisted_count:
            confirmation = (
                f"미등록 {unlisted_count}건은 완전 삭제, 등록 완료 {registered_count}건은 "
                "폐기 처리됩니다. 진행하시겠습니까?"
            )
        else:
            confirmation = (
                f"등록 완료 상품 {registered_count}건을 폐기 처리합니다. "
                "연결된 활성 채널 등록도 내림 대기 처리됩니다. 진행하시겠습니까?"
            )
        answer = QMessageBox.question(
            self,
            "상품 삭제",
            confirmation,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            deleted_count = 0
            liquidated_count = 0
            hard_deleted_count = 0
            with self._uow.db.write_transaction():
                if liquidated_ids:
                    hard_deleted_count = self._repository.hard_delete_skus(liquidated_ids)
                for sku_id in sku_ids:
                    if sku_id in liquidated_ids:
                        continue
                    outcome = self._uow.delete_or_liquidate_sku(
                        sku_id,
                        actor="studio_workspace",
                        reason="studio_delete",
                    )
                    if outcome == "deleted":
                        deleted_count += 1
                    else:
                        liquidated_count += 1
            message = f"완전 삭제 {deleted_count}건 · 폐기 {liquidated_count}건"
            if liquidated_ids:
                message = f"원장 영구 삭제 {hard_deleted_count}건 · {message}"
            self.status_message.emit(message)
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _sku_has_listing(self, sku_id: str) -> bool:
        with self._repository.db.read_connection() as conn:
            return conn.execute(
                "SELECT 1 FROM channel_listings WHERE sku_id = ? LIMIT 1;",
                (sku_id,),
            ).fetchone() is not None

    def delete_selected_photo(self, *_args: object) -> None:
        """Remove exactly the selected media row while preserving its file."""
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("사진을 삭제할 상품을 선택하세요.")
            return
        selected = self._selected_media
        if selected is None:
            current = self.filmstrip.currentItem()
            if current is not None:
                selected = next(
                    (
                        media
                        for media in self._media
                        if media.media_id
                        == str(current.data(Qt.ItemDataRole.UserRole))
                    ),
                    None,
                )
        current_media = self._repository.list_media(sku.sku_id)
        if len(current_media) <= 1:
            message = "최소 1장의 사진이 필요합니다"
            self.progress_label.setText(message)
            self.status_message.emit(message)
            return
        if selected is None:
            self.status_message.emit("삭제할 사진을 선택하세요.")
            return
        selected_index = next(
            (
                index
                for index, media in enumerate(current_media)
                if media.media_id == selected.media_id
            ),
            None,
        )
        if selected_index is None:
            self.status_message.emit("선택한 사진을 원장에서 찾을 수 없습니다.")
            return
        try:
            remaining = self._repository.delete_media_and_reorder(
                sku.sku_id, selected.media_id
            )
            self._uow.record_sku_media_change(
                sku.sku_id,
                event_type="SKU_MEDIA_DELETED",
                actor="studio_workspace",
                payload={
                    "media_id": selected.media_id,
                    "remaining_count": len(remaining),
                },
            )
        except ValueError as exc:
            message = str(exc)
            self.progress_label.setText(message)
            self.status_message.emit(message)
            return
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        next_index = min(selected_index, len(remaining) - 1) if remaining else 0
        self._selected_media = remaining[next_index] if remaining else None
        self.refresh()
        message = f"사진 1장을 삭제했습니다. (남은 {len(remaining)}장)"
        self.progress_label.setText(message)
        self.status_message.emit(message)

    def _learn_merged_boundaries(
        self,
        target_media: Sequence[SkuMedia],
        source_media_by_id: Mapping[str, Sequence[SkuMedia]],
    ) -> None:
        """Record the exact adjacent photos whose product boundary the user merged."""
        all_media = [*target_media]
        media_owner = {item.media_id: "target" for item in target_media}
        for source_id, media_items in source_media_by_id.items():
            all_media.extend(media_items)
            media_owner.update({item.media_id: source_id for item in media_items})
        by_path = {str(Path(item.original_path)): item for item in all_media}
        captured_times: dict[Path, datetime] = {}
        for item in all_media:
            if item.captured_at is None:
                continue
            try:
                captured_at = datetime.fromisoformat(item.captured_at)
            except ValueError:
                continue
            if captured_at.tzinfo is None:
                captured_at = captured_at.replace(tzinfo=UTC)
            captured_times[Path(item.original_path)] = captured_at
        ordered_paths = sort_images_chronologically(
            (Path(item.original_path) for item in all_media),
            captured_times,
        )
        cache = GroupingCacheRepository(self._uow.db)
        for before_path, after_path in zip(ordered_paths, ordered_paths[1:], strict=False):
            before = by_path[str(before_path)]
            after = by_path[str(after_path)]
            if media_owner[before.media_id] == media_owner[after.media_id]:
                continue
            cache.record_boundary_decision(
                after_image_sha256=before.original_sha256,
                before_image_sha256=after.original_sha256,
                after_shot_type=before.shot_type.value,
                before_shot_type=after.shot_type.value,
                is_cut=False,
            )

    def merge_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if len(sku_ids) < 2:
            self.status_message.emit("그룹 병합은 상품을 2개 이상 선택하세요.")
            return
        target_id, *source_ids = sku_ids
        try:
            target = self._repository.get_sku(target_id)
            if target is None or target.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                raise ValueError("판매/폐기된 상품은 병합 대상으로 사용할 수 없습니다.")
            with self._uow.db.write_transaction():
                moved_ids: list[str] = []
                source_media_by_id = {
                    source_id: self._repository.list_media(source_id)
                    for source_id in source_ids
                }
                target_media_before = self._repository.list_media(target_id)
                for source_id in source_ids:
                    source = self._repository.get_sku(source_id)
                    if source is None or source.state in {
                        SkuState.SOLD,
                        SkuState.LIQUIDATED,
                    }:
                        raise ValueError("판매/폐기된 상품은 병합할 수 없습니다.")
                    moved = self._repository.transfer_media(source_id, target_id)
                    moved_ids.extend(item.media_id for item in moved)
                    self._uow.liquidate_sku_and_delist_all(
                        LiquidateTransitionCommand(
                            sku_id=source_id,
                            actor="studio_workspace",
                            reason=f"merged_into:{target_id}",
                        )
                    )
                self._learn_merged_boundaries(
                    target_media_before,
                    source_media_by_id,
                )
                self._uow.record_sku_media_change(
                    target_id,
                    event_type="SKU_MEDIA_MERGED",
                    actor="studio_workspace",
                    payload={
                        "source_sku_ids": source_ids,
                        "media_ids": moved_ids,
                    },
                )
            self.status_message.emit(f"상품 {len(source_ids) + 1}개 그룹을 병합했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def split_selected_media(self, *_args: object) -> None:
        source = self._current_sku
        selected_items = sorted(
            self.filmstrip.selectedItems(), key=self.filmstrip.row
        )
        media_ids = tuple(
            str(item.data(Qt.ItemDataRole.UserRole)) for item in selected_items
        )
        if source is None or not media_ids:
            self.status_message.emit("분리할 상품과 사진을 선택하세요.")
            return
        if source.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            self.status_message.emit("판매/폐기된 상품에서는 사진을 분리할 수 없습니다.")
            return
        current_media = self._repository.list_media(source.sku_id)
        if len(media_ids) >= len(current_media):
            self.status_message.emit("원본 상품에 사진을 한 장 이상 남겨야 합니다.")
            return
        selected_media = [item for item in current_media if item.media_id in media_ids]
        if len(selected_media) != len(media_ids):
            self.status_message.emit("선택한 사진을 원장에 찾을 수 없습니다.")
            return
        try:
            content_uid = compute_item_uid(
                item.original_path for item in selected_media
            )
            if self._repository.content_uid_exists(content_uid):
                raise ValueError("같은 사진으로 등록된 상품이 이미 있습니다.")
            sku_code = f"NN-{content_uid.upper()}"
            with self._uow.db.write_transaction():
                created = self._uow.register_sku(
                    sku_code=sku_code,
                    content_uid=content_uid,
                    title=source.title,
                    brand=source.brand,
                    size=source.size,
                    category=source.category,
                    gender_target=source.gender_target,
                    base_list_price_krw=source.base_list_price_krw,
                    band_list_price_krw=source.band_list_price_krw,
                    actor="studio_workspace",
                )
                moved = self._repository.transfer_media(
                    source.sku_id, created.sku_id, media_ids=media_ids
                )
                self._uow.transition_sku_state(
                    created.sku_id,
                    SkuState.PHOTOGRAPHED,
                    event_type="SKU_PHOTOGRAPHED",
                    actor="studio_workspace",
                    payload={"photo_count": len(moved), "content_uid": content_uid},
                )
                self._uow.record_sku_media_change(
                    source.sku_id,
                    event_type="SKU_MEDIA_SPLIT",
                    actor="studio_workspace",
                    payload={
                        "new_sku_id": created.sku_id,
                        "media_ids": list(media_ids),
                    },
                )
                selected_set = set(media_ids)
                cache = GroupingCacheRepository(self._uow.db)
                for before, after in zip(current_media, current_media[1:], strict=False):
                    if (before.media_id in selected_set) == (after.media_id in selected_set):
                        continue
                    cache.record_boundary_decision(
                        after_image_sha256=before.original_sha256,
                        before_image_sha256=after.original_sha256,
                        after_shot_type=before.shot_type.value,
                        before_shot_type=after.shot_type.value,
                        is_cut=True,
                    )
            self.status_message.emit(f"사진을 새 상품 {created.sku_code}으로 분리했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def regroup_current_sku(self, *_args: object) -> None:
        source = self._current_sku
        if source is None:
            self.status_message.emit("자동 재분할할 상품을 선택하세요.")
            return
        if self._regroup_command is None:
            self.status_message.emit("자동 재분할 서비스가 연결되지 않았습니다.")
            return
        command = self._regroup_command
        self._start_background_task(
            "자동 재분할 중...",
            self._with_sku_progress(
                source.sku_id,
                "자동 재분할 중...",
                lambda progress: command(source.sku_id),
            ),
            self._finish_regroup,
        )

    def _finish_regroup(self, result: object) -> None:
        created_ids = tuple(str(sku_id) for sku_id in cast(Sequence[object], result))
        if not created_ids:
            self.status_message.emit("촬영 시각 기준으로 분할된 상품이 없습니다.")
            return
        unlisted_index = self.state_filter.findData("UNLISTED")
        if unlisted_index >= 0:
            self.state_filter.setCurrentIndex(unlisted_index)
        self._current_sku = self._repository.get_sku(created_ids[0])
        self.refresh()
        self.status_message.emit(
            f"자동 재분할 완료 · {len(created_ids)}벌 생성, 기존 묶음 상품 폐기"
        )

    def _analyze_selected(self) -> None:
        self._run_analysis(self._selected_ids())

    def _force_refresh_selected(self) -> None:
        sku_ids = self._selected_ids()
        current = self._current_sku
        if current is not None and current.sku_id in sku_ids and self._save_command is not None:
            attributes = dict(current.attributes)
            attributes["model_line"] = self.model_line_input.text().strip()
            attributes["style_code"] = self.style_code_input.text().strip()
            try:
                self._current_sku = self._save_command(
                    current.sku_id,
                    current.lock_version,
                    {"attributes": attributes},
                )
                self._bind_sku(self._current_sku)
            except Exception as exc:
                self.status_message.emit(
                    f"모델명/품번 저장 실패: {type(exc).__name__}: {exc}"
                )
                return
        self._run_analysis(sku_ids, force_refresh=True)

    def _analyze_all(self) -> None:
        self._run_analysis(tuple(sku.sku_id for sku in self._skus))

    def _run_analysis(
        self, sku_ids: tuple[str, ...], *, force_refresh: bool = False
    ) -> None:
        if not sku_ids:
            self.status_message.emit("분석할 상품을 선택하세요.")
            return
        if self._analyze_command is None:
            self.status_message.emit("AI 분석 서비스가 연결되지 않았습니다.")
            return
        command = self._analyze_command

        def analyze(progress: ProgressReporter) -> _AnalysisBatchResult:
            completed: list[str] = []
            failures: list[tuple[str, str]] = []

            def analyze_one(sku_id: str) -> tuple[str, str | None]:
                self._emit_sku_progress(sku_id, "AI 분석 중...")
                try:
                    if force_refresh:
                        command((sku_id,), force_refresh=True)
                    else:
                        command((sku_id,))
                    return sku_id, None
                except Exception as exc:
                    return sku_id, f"{type(exc).__name__}: {exc}"
                finally:
                    self._emit_sku_progress(sku_id, "")

            with ThreadPoolExecutor(max_workers=4, thread_name_prefix="nnos-analysis") as pool:
                futures = [pool.submit(analyze_one, sku_id) for sku_id in sku_ids]
                for index, future in enumerate(as_completed(futures), start=1):
                    sku_id, error = future.result()
                    if error is None:
                        completed.append(sku_id)
                        self.sku_analysis_saved.emit(sku_id)
                    else:
                        failures.append((sku_id, error))
                    progress(
                        index,
                        len(sku_ids),
                        f"AI 분석 중... ({index}/{len(sku_ids)})",
                    )
            return _AnalysisBatchResult(tuple(completed), tuple(failures))

        self._start_background_task(
            "AI 분석 준비 중...", analyze, self._finish_analysis
        )

    def _finish_analysis(self, result: object) -> None:
        self.refresh()
        if not isinstance(result, _AnalysisBatchResult):
            summary = f"AI 분석 완료 · 결과 확인 필요: {result}"
            self.progress_label.setText(summary)
            self.status_message.emit(summary)
            QMessageBox.information(self, "AI 분석 완료", summary)
            return

        if result.completed_sku_ids:
            self.skus_changed.emit(result.completed_sku_ids)

        failure_counts: dict[str, int] = {}
        for _sku_id, reason in result.failures:
            failure_counts[reason] = failure_counts.get(reason, 0) + 1
        top_reasons = sorted(
            failure_counts.items(), key=lambda item: (-item[1], item[0])
        )[:3]
        summary = (
            f"AI 분석 완료 · 성공 {len(result.completed_sku_ids)}건 · "
            f"실패 {len(result.failures)}건"
        )
        details = ""
        if top_reasons:
            details = "\n\n주요 실패 사유:\n" + "\n".join(
                f"• {reason} ({count}건)" for reason, count in top_reasons
            )
        if result.failures:
            failed_skus = "\n".join(
                f"• {sku_id}: {reason}"
                for sku_id, reason in result.failures[:5]
            )
            details += "\n\n실패 상품:\n" + failed_skus
            if len(result.failures) > 5:
                details += f"\n외 {len(result.failures) - 5}건"
        message = summary + details
        self.progress_label.setText(summary)
        self.status_message.emit(message)
        QMessageBox.information(self, "AI 분석 완료", message)

    def _request_premium_tryon(self, *_args: object) -> None:
        """Ask for explicit cost approval, then render exactly one selected SKU."""
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("프리미엄 착샷을 생성할 상품 1벌을 선택하세요.")
            return
        tryon_command = self._tryon_command
        studio_command = self._studio_command
        if tryon_command is None and studio_command is None:
            self.status_message.emit("프리미엄 착샷 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "프리미엄 착샷 비용 확인",
            PREMIUM_TRYON_CONFIRMATION_TEXT,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status_message.emit("프리미엄 착샷 생성을 취소했습니다.")
            return
        sku_id = sku.sku_id
        operation: BackgroundOperation
        if tryon_command is not None:
            def run_tryon(_progress: ProgressReporter) -> object:
                return tryon_command(sku_id)

            operation = run_tryon
        else:
            assert studio_command is not None

            def run_studio_vton(_progress: ProgressReporter) -> object:
                return studio_command(sku_id, "vton")

            operation = run_studio_vton
        self._start_background_task(
            "프리미엄 착샷 생성 중... (선택 1벌)",
            self._with_sku_progress(
                sku_id, "프리미엄 착샷 생성 중...", operation
            ),
            self._finish_studio,
        )

    def _request_openrouter_lookbook(self, *_args: object) -> None:
        """Require explicit model/cost approval before a paid lookbook request."""
        sku = self._current_sku
        command = self._lookbook_command
        if sku is None:
            self.status_message.emit("착샷을 생성할 상품 1벌을 선택하세요.")
            return
        if command is None:
            self.status_message.emit("OpenRouter 착샷 서비스가 연결되지 않았습니다.")
            return
        model = self._confirm_openrouter_lookbook(sku.base_list_price_krw)
        if model is None:
            self.status_message.emit(
                "OpenRouter 착샷 생성을 취소했습니다. API를 호출하지 않았습니다."
            )
            return
        sku_id = sku.sku_id

        def generate(_progress: ProgressReporter) -> object:
            return command(sku_id, model)

        self._start_background_task(
            "OpenRouter 에디토리얼 착샷 생성 중...",
            self._with_sku_progress(sku_id, "에디토리얼 착샷 생성 중...", generate),
            self._finish_studio,
        )

    def _confirm_openrouter_lookbook(self, price_krw: int) -> str | None:
        dialog = QDialog(self)
        dialog.setWindowTitle("OpenRouter 에디토리얼 착샷 비용 확인")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("생성 모델과 예상 1장 비용을 확인해 주세요."))
        model_combo = QComboBox()
        for label, model, cost in LOOKBOOK_MODEL_OPTIONS:
            model_combo.addItem(label, (model, cost))
        layout.addWidget(model_combo)
        if price_krw < 100_000:
            warning = QLabel("현재 10만원 미만 상품입니다. 그래도 착샷을 생성할까요?")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        cost_label = QLabel()
        layout.addWidget(cost_label)

        def update_cost(_index: int = 0) -> None:
            selected = model_combo.currentData()
            cost_label.setText(f"예상 비용: 약 {selected[1]}원 / 1장")

        model_combo.currentIndexChanged.connect(update_cost)
        update_cost()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Yes | QDialogButtonBox.StandardButton.Cancel
        )
        yes_button = buttons.button(QDialogButtonBox.StandardButton.Yes)
        if yes_button is not None:
            yes_button.setText("비용 확인 후 생성")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        selected = model_combo.currentData()
        return str(selected[0])

    def _apply_studio_background(self, *_args: object) -> None:
        sku = self._current_sku
        command = self._studio_background_command
        if sku is None or command is None:
            self.status_message.emit("배경을 다시 합성할 상품 또는 서비스가 없습니다.")
            return
        sku_id = sku.sku_id
        preset = str(self.studio_background_combo.currentData())

        def compose(_progress: ProgressReporter) -> object:
            return command(sku_id, preset)

        self._start_background_task(
            "스튜디오 배경 재합성 중...",
            self._with_sku_progress(sku_id, "배경 재합성 중...", compose),
            self._finish_studio,
        )

    def _call_studio_command(self, command: StudioCommand, sku_id: str, mode: str) -> object:
        """Pass the selected background when supported, preserving older injected callbacks."""
        try:
            parameters = inspect.signature(command).parameters.values()
            accepts_background = any(
                item.kind == inspect.Parameter.VAR_POSITIONAL for item in parameters
            ) or len(inspect.signature(command).parameters) >= 3
        except (TypeError, ValueError):
            accepts_background = False
        if mode == "shadow" and accepts_background:
            return command(sku_id, mode, str(self.studio_background_combo.currentData()))
        return command(sku_id, mode)

    def _run_studio(self, mode: str) -> None:
        if mode == "shadow":
            self._run_studio_batch(self._selected_ids())
            return
        if self._current_sku is None or self._studio_command is None:
            self.status_message.emit("상품 또는 스튜디오 서비스가 연결되지 않았습니다.")
            return
        sku_id = self._current_sku.sku_id
        command = self._studio_command
        title = (
            "CatVTON 착샷 작업 중... (1/1)"
            if mode == "vton"
            else "스튜디오 누끼 작업 중... (1/1)"
        )
        stage_label = "착샷 생성 중..." if mode == "vton" else "누끼 처리 중..."
        self._start_background_task(
            title,
            self._with_sku_progress(
                sku_id,
                stage_label,
                lambda progress: self._call_studio_command(command, sku_id, mode),
            ),
            self._finish_studio,
        )

    def _run_studio_all(self, *_args: object) -> None:
        eligible = tuple(
            sku.sku_id
            for sku in self._skus
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}
        )
        if not eligible:
            self.status_message.emit("현재 목록에 스튜디오 누끼를 실행할 활성 상품이 없습니다.")
            return
        if self._studio_command is None:
            self.status_message.emit("스튜디오 서비스가 연결되지 않았습니다.")
            return

        skipped = tuple(
            sku_id for sku_id in eligible if self._has_studio_shadow(sku_id)
        )
        skipped_set = set(skipped)
        targets = tuple(sku_id for sku_id in eligible if sku_id not in skipped_set)
        if not targets:
            self._finish_studio_batch(_StudioBatchResult((), skipped, ()))
            return
        self._run_studio_batch(targets, skipped_sku_ids=skipped)

    def _has_studio_shadow(self, sku_id: str) -> bool:
        media = self._repository.list_media(sku_id)
        originals = [
            item for item in media if item.media_role == MediaRole.ORIGINAL
        ]
        required = [
            next(
                (item for item in originals if item.shot_type == shot_type),
                None,
            )
            for shot_type in (ShotType.FRONT, ShotType.BACK)
        ]
        required_ids = {
            item.media_id for item in required if item is not None
        }
        replacements = studio_shadow_original_map(media)
        mapped_sources = {
            source.media_id
            for shadow_id, source in replacements.items()
            if (
                shadow := next(
                    (item for item in media if item.media_id == shadow_id), None
                )
            ) is not None
            and Path(shadow.studio_path or shadow.original_path).is_file()
        }
        if required_ids:
            return required_ids <= mapped_sources
        return any(
            item.media_role == MediaRole.STUDIO_SHADOW
            and Path(item.studio_path or item.original_path).is_file()
            for item in media
        )

    def _run_studio_batch(
        self,
        sku_ids: tuple[str, ...],
        *,
        skipped_sku_ids: tuple[str, ...] = (),
    ) -> None:
        if not sku_ids and not skipped_sku_ids:
            self.status_message.emit("누끼 처리할 상품을 선택하세요.")
            return
        if self._studio_command is None:
            self.status_message.emit("스튜디오 서비스가 연결되지 않았습니다.")
            return
        command = self._studio_command
        total = len(sku_ids) + len(skipped_sku_ids)

        def cutout(progress: ProgressReporter) -> _StudioBatchResult:
            completed: list[str] = []
            failures: list[tuple[str, str]] = []
            skipped_count = len(skipped_sku_ids)
            progress(
                skipped_count,
                total,
                f"스튜디오 누끼 준비 중... ({skipped_count}/{total})",
            )
            for index, sku_id in enumerate(sku_ids, start=skipped_count + 1):
                self._emit_sku_progress(sku_id, "누끼 처리 중...")
                progress(index - 1, total, f"누끼 처리 중... ({index}/{total})")
                succeeded = False
                try:
                    self._call_studio_command(command, sku_id, "shadow")
                    completed.append(sku_id)
                    succeeded = True
                except Exception as exc:
                    failures.append((sku_id, f"{type(exc).__name__}: {exc}"))
                finally:
                    self._emit_sku_progress(sku_id, "")
                if succeeded:
                    self.sku_studio_completed.emit(sku_id)
                progress(index, total, f"스튜디오 누끼 처리 중... ({index}/{total})")
            return _StudioBatchResult(
                tuple(completed), skipped_sku_ids, tuple(failures)
            )

        self._start_background_task(
            f"스튜디오 누끼 준비 중... ({total}개)",
            cutout,
            self._finish_studio_batch,
        )

    def _finish_studio_batch(self, result: object) -> None:
        if not isinstance(result, _StudioBatchResult):
            self.status_message.emit(f"스튜디오 누끼 완료: {result}")
            self.refresh()
            return
        self.refresh()
        if result.completed_sku_ids:
            self.skus_changed.emit(result.completed_sku_ids)
        current = self._current_sku
        if current is not None and current.sku_id in result.completed_sku_ids:
            shadow = next(
                (
                    item
                    for item in self._repository.list_media(current.sku_id)
                    if item.media_role == MediaRole.STUDIO_SHADOW
                    and item.is_primary
                ),
                None,
            )
            if shadow is not None:
                self._preview_mode = "studio"
                self._media = self._repository.list_media(current.sku_id)
                self._selected_media = next(
                    (item for item in self._media if item.media_id == shadow.media_id),
                    shadow,
                )
                self._render_media()
        message = (
            "스튜디오 누끼 완료 · "
            f"성공 {len(result.completed_sku_ids)}건, "
            f"스킵 {len(result.skipped_sku_ids)}건, "
            f"실패 {len(result.failures)}건"
        )
        if result.failures:
            message += f" · 첫 오류: {result.failures[0][1]}"
        self.status_message.emit(message)

    def _finish_studio(self, result: object) -> None:
        self.status_message.emit(f"스튜디오 처리 완료: {result}")
        self.refresh()
        if isinstance(result, (tuple, list)):
            result_paths = {str(Path(str(path)).resolve(strict=False)) for path in result}
            shadow_media = next(
                (
                    item
                    for item in self._media
                    if item.media_role == MediaRole.STUDIO_SHADOW
                    and str(Path(item.original_path).resolve(strict=False)) in result_paths
                ),
                None,
            )
            vton_media = next(
                (
                    item for item in self._media
                    if item.media_role.value == "STUDIO_VTON"
                    and str(Path(item.original_path).resolve(strict=False)) in result_paths
                ),
                None,
            )
        else:
            shadow_media = None
            vton_media = None
        if shadow_media is not None:
            self._preview_mode = "studio"
            self._selected_media = shadow_media
            self._render_media()
        if vton_media is None:
            vton_media = next(
                (item for item in self._media if item.media_role.value == "STUDIO_VTON"),
                None,
            )
        if vton_media is not None:
            self._preview_mode = "vton"
            self._selected_media = vton_media
            self._render_media()
            for row in range(self.filmstrip.count()):
                item = self.filmstrip.item(row)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == vton_media.media_id:
                    self.filmstrip.setCurrentItem(item)
                    break

    def _request_channel_action(self, channel: str) -> None:
        self._request_channel_batch(channel, self._selected_sku_ids())

    def _selected_sku_ids(self) -> list[str]:
        selected = [
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        ]
        if not selected and self._current_sku is not None:
            selected = [self._current_sku.sku_id]
        return list(dict.fromkeys(selected))

    def _unlisted_sku_ids(self) -> list[str]:
        with self._repository.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT s.sku_id FROM skus AS s
                WHERE s.state IN (?, ?, ?)
                  AND NOT EXISTS (
                    SELECT 1 FROM channel_listings AS l
                    WHERE l.sku_id = s.sku_id AND l.listing_status = 'ACTIVE'
                  )
                ORDER BY s.sku_id;
                """,
                tuple(state.value for state in _DRAFT_STATES),
            ).fetchall()
        return [str(row["sku_id"]) for row in rows]

    def _ready_bunjang_ids(self, sku_ids: Sequence[str]) -> list[str]:
        ready: list[str] = []
        for sku_id in dict.fromkeys(sku_ids):
            sku = self._repository.get_sku(sku_id)
            if sku is None or not sku.title.strip() or sku.base_list_price_krw <= 0:
                continue
            try:
                resolve_category_id(sku.category, sku.gender_target)
            except (KeyError, ValueError):
                continue
            photos = effective_media(
                [
                    media
                    for media in self._repository.list_media(sku_id)
                    if media.media_role != MediaRole.STUDIO_VTON
                ]
            )
            if (
                photos
                and len(photos) <= IMAGE_LIMIT_PER_PRODUCT
                and all(Path(item.original_path).is_file() for item in photos)
            ):
                ready.append(sku_id)
        return ready

    def _publish_bunjang_selected(self) -> None:
        self._publish_bunjang(self._selected_sku_ids(), all_items=False)

    def _publish_bunjang_all(self) -> None:
        self._publish_bunjang(self._unlisted_sku_ids(), all_items=True)

    def _publish_band_selected(self, *_args: object) -> None:
        sku_ids = self._selected_sku_ids()
        if not sku_ids:
            QMessageBox.information(
                self, "밴드 단독 예약", "먼저 밴드에 예약할 상품을 선택해 주세요."
            )
            return
        command = self._band_direct_reserve_command
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "밴드 단독 예약 서비스가 연결되지 않았습니다."
            )
            return
        options = self._band_direct_reservation_options(len(sku_ids))
        if options is None:
            return
        ids = tuple(dict.fromkeys(sku_ids))

        def reserve(progress: ProgressReporter) -> object:
            try:
                return command(
                    list(ids),
                    **options,
                    progress_callback=progress,
                )
            except Exception as exc:
                return {
                    "queued_count": 0,
                    "skipped_count": 0,
                    "failed_count": 1,
                    "failed": [
                        {"error": f"{type(exc).__name__}: {exc}"}
                    ],
                }

        self._start_background_task(
            f"네이버밴드 단독 예약 중... ({len(ids)}벌)",
            reserve,
            self._finish_band_direct_reservations,
        )

    def _band_direct_reservation_options(
        self, sku_count: int
    ) -> dict[str, object] | None:
        dialog = _BandDirectReservationDialog(sku_count, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        return dialog.reservation_options

    def _finish_band_direct_reservations(self, payload: object) -> None:
        self.refresh()
        if not isinstance(payload, Mapping):
            payload = {}
        queued_count = max(0, int(payload.get("queued_count") or 0))
        skipped_count = max(0, int(payload.get("skipped_count") or 0))
        failed_count = max(0, int(payload.get("failed_count") or 0))
        summary = (
            f"예약 완료 {queued_count}건 · 건너뜀 {skipped_count}건 · 실패 {failed_count}건"
        )
        self.status_message.emit(summary)
        QMessageBox.information(self, "밴드 단독 예약 결과", summary)
        failures = payload.get("failed", ())
        if not isinstance(failures, (list, tuple)):
            return
        prompted_accounts: set[str] = set()
        for failure in failures:
            if not isinstance(failure, Mapping) or not failure.get("session_error"):
                continue
            account = str(failure.get("account_id") or "default")
            if account in prompted_accounts:
                continue
            prompted_accounts.add(account)
            prompt = self._band_session_error_prompt
            if prompt is not None:
                prompt(account, str(failure.get("error") or "밴드 세션 오류"))

        queued = payload.get("queued", ())
        if isinstance(queued, (list, tuple)):
            completed_ids = tuple(
                str(item.get("sku_id") or "")
                for item in queued
                if isinstance(item, Mapping) and str(item.get("sku_id") or "")
            )
            if completed_ids:
                self.skus_changed.emit(completed_ids)

    def _publish_bunjang(self, sku_ids: Sequence[str], *, all_items: bool) -> None:
        ready_ids = self._ready_bunjang_ids(sku_ids)
        if not ready_ids:
            self.status_message.emit("번개장터 필수값과 사진이 준비된 상품이 없습니다.")
            return
        if all_items:
            answer = QMessageBox.question(
                self,
                "번개장터 전체 등록",
                f"번개장터 준비 완료 상품 {len(ready_ids)}벌을 일괄 등록합니다. 진행하시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        command = self._bunjang_batch_command
        if command is None:
            self.status_message.emit("번개장터 일괄 등록 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_batch(command, ready_ids)

    def _start_bunjang_batch(
        self,
        command: BatchBunjangCommand,
        sku_ids: Sequence[str],
        *,
        submit: bool = True,
    ) -> None:
        ids = tuple(dict.fromkeys(sku_ids))
        stage_label = (
            "번개장터 일괄 등록 중..." if submit else "번개장터 준비 테스트 중..."
        )

        def operation(progress: ProgressReporter) -> object:
            for sku_id in ids:
                self._emit_sku_progress(sku_id, stage_label)

            def report(current: int, total: int, label: str) -> None:
                progress(current, total, label)

            try:
                return command(
                    list(ids),
                    submit=submit,
                    progress_callback=report,
                )
            finally:
                for sku_id in ids:
                    self._emit_sku_progress(sku_id, "")

        def finish_batch(result: object) -> None:
            self.refresh()
            if submit:
                self.skus_changed.emit(ids)
                with self._repository.db.read_connection() as conn:
                    placeholders = ",".join("?" for _ in ids)
                    completed = int(
                        conn.execute(
                            f"""
                            SELECT COUNT(DISTINCT s.sku_id)
                            FROM skus AS s JOIN channel_listings AS l ON l.sku_id = s.sku_id
                            WHERE s.sku_id IN ({placeholders})
                              AND l.channel_code = 'bunjang'
                              AND l.listing_status = 'ACTIVE'
                              AND l.remote_listing_id IS NOT NULL
                              AND l.remote_listing_id != '';
                            """,
                            ids,
                        ).fetchone()[0]
                    )
                self.status_message.emit(
                    f"{completed}벌 번개 등록 완료 → [상품 통합 관리]로 이동됨"
                )
            else:
                self.status_message.emit(str(result))

        action_label = "일괄 등록" if submit else "준비 테스트"
        self._start_background_task(
            f"번개장터 {len(ids)}벌 {action_label} 중...",
            operation,
            finish_batch,
        )

    def _request_channel_batch(self, channel: str, sku_ids: Sequence[str]) -> None:
        ids = tuple(dict.fromkeys(sku_ids))
        if not ids:
            self.status_message.emit("먼저 상품을 선택하세요.")
            return
        if self._channel_command is None:
            for sku_id in ids:
                self.channel_action_requested.emit(sku_id, channel)
            return
        command = self._channel_command

        def run_channel_batch(progress: ProgressReporter) -> object:
            results: list[str] = []
            failures: list[str] = []
            for index, sku_id in enumerate(ids, start=1):
                self._emit_sku_progress(sku_id, f"{channel} 등록 중...")
                progress(index, len(ids), f"{channel} 등록 {index}/{len(ids)}")
                try:
                    results.append(str(command(sku_id, channel)))
                except Exception as exc:
                    failures.append(f"{sku_id}: {type(exc).__name__}: {exc}")
                finally:
                    self._emit_sku_progress(sku_id, "")
            result = (
                f"{channel} 순차 등록 처리 · 성공 {len(results)}벌 · "
                f"실패 {len(failures)}벌"
            )
            if failures:
                result += " · " + " / ".join(failures[:5])
            return result

        def finish_channel(result: object) -> None:
            self.status_message.emit(str(result))
            self.refresh()

        self._start_background_task(
            f"{channel} {len(ids)}벌 순차 등록 중...",
            run_channel_batch,
            finish_channel,
        )

    def _with_sku_progress(
        self,
        sku_id: str,
        stage_label: str,
        operation: BackgroundOperation,
    ) -> BackgroundOperation:
        """Wrap a single-SKU operation with start/end progress signals."""

        def run(progress: ProgressReporter) -> object:
            self._emit_sku_progress(sku_id, stage_label)
            try:
                return operation(progress)
            finally:
                self._emit_sku_progress(sku_id, "")

        return run

    def _start_background_task(
        self,
        label: str,
        operation: BackgroundOperation,
        success_handler: Callable[[object], None],
    ) -> None:
        if self._active_task is not None:
            return
        self._clear_all_sku_progress()
        self._task_outcome = None
        self._task_success_handler = success_handler
        self.progress_label.setText(label)
        self.progress_bar.setRange(0, 0)
        self.progress_bar.setVisible(True)
        for button in self._job_buttons:
            button.setEnabled(False)
        task = _BackgroundTask(operation, self)
        self._active_task = task
        task.progress.connect(self._update_task_progress)
        task.outcome.connect(self._record_task_outcome)
        task.finished.connect(self._finish_background_task)
        task.start()

    @pyqtSlot(int, int, str)
    def _update_task_progress(self, current: int, total: int, label: str) -> None:
        self.task_progress.emit(current, total, label)
        self.progress_label.setText(label)
        if total <= 0:
            self.progress_bar.setRange(0, 0)
        else:
            self.progress_bar.setRange(0, total)
            self.progress_bar.setValue(min(current, total))

    @pyqtSlot(bool, object)
    def _record_task_outcome(self, succeeded: bool, result: object) -> None:
        self._task_outcome = succeeded, result

    @pyqtSlot()
    def _finish_background_task(self) -> None:
        self.task_finished.emit()
        outcome = self._task_outcome
        task = self._active_task
        self._active_task = None
        if task is not None:
            task.deleteLater()
        self._task_outcome = None
        self._clear_all_sku_progress()
        self.progress_bar.setVisible(False)
        for button in self._job_buttons:
            button.setEnabled(True)
        if outcome is None:
            return
        succeeded, result = outcome
        if succeeded:
            self.progress_label.setText("작업 완료")
            handler = self._task_success_handler
            if handler is not None:
                try:
                    handler(result)
                except Exception as exc:
                    self.status_message.emit(f"{type(exc).__name__}: {exc}")
        else:
            message = str(result)
            self.refresh()
            if message.startswith("ModelTemplateNotFoundError:"):
                guidance = (
                    "착샷 기준 모델 사진(mens_minimal_01.jpg, "
                    "womens_minimal_01.jpg, kids_minimal_01.jpg)을 "
                    "vton_templates 폴더에 넣어주세요"
                )
                self.progress_label.setText(guidance)
                self.status_message.emit(guidance)
                QMessageBox.warning(self, "CatVTON 모델 사진 필요", guidance)
            elif message.startswith("FashnConfigurationError:"):
                guidance = (
                    "fal.ai API 키가 설정되지 않았습니다. "
                    "[⚙ 설정 · 로그인] 화면에서 'fal.ai API 키 (프리미엄 착샷 전용)'를 "
                    "저장한 뒤 다시 시도하세요."
                )
                self.progress_label.setText(guidance)
                self.status_message.emit(guidance)
                QMessageBox.warning(self, "fal.ai API 키 필요", guidance)
            else:
                self.progress_label.setText(message)
                self.status_message.emit(message)
        self._task_success_handler = None

    def has_running_task(self) -> bool:
        """Return whether a background studio/channel operation is still active."""
        return self._active_task is not None

    @pyqtSlot(str, str)
    def _apply_sku_progress(self, sku_id: str, stage_label: str) -> None:
        """Show the inline gauge only on the SKU currently being processed."""
        if self._active_task is None:
            return
        if stage_label:
            for other_id in tuple(self._busy_skus):
                if other_id != sku_id:
                    self._busy_skus.pop(other_id, None)
                    self._set_inventory_progress(other_id, None)
            self._busy_skus[sku_id] = stage_label
            self._set_inventory_progress(sku_id, stage_label)
        else:
            self._busy_skus.pop(sku_id, None)
            self._set_inventory_progress(sku_id, None)

    def _set_inventory_progress(self, sku_id: str, label: str | None) -> None:
        card = self._inventory_cards.get(sku_id)
        if card is None:
            return
        card.set_progress(label)
        item = self._inventory_items.get(sku_id)
        if item is not None:
            item.setSizeHint(QSize(280, card.recommended_height))
            self.inventory_list.updateGeometries()

    @pyqtSlot(str)
    def _refresh_sku_thumbnail(self, sku_id: str) -> None:
        """Update one inventory card as soon as its studio output is persisted."""
        card = self._inventory_cards.get(sku_id)
        if card is None:
            return
        media = self._repository.list_media(sku_id)
        visible_media = effective_media(media)
        thumbnail_media = next(
            (item for item in visible_media if item.media_role == MediaRole.STUDIO_SHADOW),
            None,
        )
        if thumbnail_media is None:
            thumbnail_media = next(
                (item for item in visible_media if item.is_primary),
                visible_media[0] if visible_media else None,
            )
        thumbnail = (
            self._load_cached_thumbnail(self._media_thumbnail_path(thumbnail_media))
            if thumbnail_media is not None
            else QPixmap()
        )
        card.thumbnail_label.setPixmap(thumbnail)
        card.photo_count_label.setText(f"사진 {len(visible_media)}장")

    def _load_cached_thumbnail(
        self, path: str, *, size: int = 72, radius: int = 10
    ) -> QPixmap:
        """Load a left-list thumbnail once per path/mtime, retaining an LRU of 512."""
        try:
            mtime_ns = Path(path).stat().st_mtime_ns
        except OSError:
            mtime_ns = -1
        key = (path, mtime_ns)
        cached = self._thumbnail_cache.get(key)
        if cached is not None:
            self._thumbnail_cache.move_to_end(key)
            return cached
        pixmap = load_thumbnail_pixmap(path, size=size, radius=radius)
        self._thumbnail_cache[key] = pixmap
        self._thumbnail_cache.move_to_end(key)
        while len(self._thumbnail_cache) > _THUMBNAIL_CACHE_LIMIT:
            self._thumbnail_cache.popitem(last=False)
        return pixmap

    @pyqtSlot(str)
    def _refresh_after_analysis_sku(self, sku_id: str) -> None:
        """Update only the saved SKU card while a batch is running."""
        self.refresh_sku_card(sku_id)

    def refresh_sku_card(self, sku_id: str) -> None:
        """Refresh one visible card's price/status text without rebuilding the list."""
        card = self._inventory_cards.get(sku_id)
        item = self._inventory_items.get(sku_id)
        if card is None or item is None:
            return
        sku = self._repository.get_sku(sku_id)
        if sku is None:
            return
        self._skus = [sku if existing.sku_id == sku_id else existing for existing in self._skus]
        card.price_label.setText(f"{sku.base_list_price_krw:,}원")
        hold = bool(self._reconcile_channels.get(sku_id, ()))
        with self._repository.db.read_connection() as conn:
            linked = conn.execute(
                "SELECT 1 FROM channel_listings WHERE sku_id = ? AND channel_code = 'bunjang' "
                "AND remote_listing_id IS NOT NULL AND remote_listing_id != '' LIMIT 1;",
                (sku_id,),
            ).fetchone() is not None
        dirty = sku.attributes.get("bunjang_sync_dirty") is True
        state_text = (
            "미반영"
            if dirty
            else "출고 확인필요"
            if hold
            else "동기화됨"
            if linked
            else _STATE_LABELS[sku.state]
        )
        hidden = sku.attributes.get("bunjang_hidden")
        if isinstance(hidden, bool):
            state_text += " · 숨김" if hidden else " · 노출중"
        registered_at = sku.attributes.get("bunjang_registered_at")
        if isinstance(registered_at, str):
            state_text += f" · 등록 {registered_at}"
        views = sku.attributes.get("bunjang_views")
        if isinstance(views, int) and not isinstance(views, bool):
            state_text += f" · 조회 {views:,}"
        card.state_label.setText(state_text)
        media_count = int(card.photo_count_label.text().removeprefix("사진 ").removesuffix("장"))
        product_title = sku.title.strip() or "상품명 미입력"
        identity = f"[{sku.brand.strip()}] {product_title}" if sku.brand.strip() else product_title
        card.title_label.setText(identity)
        card.title_label.setToolTip(identity)
        item.setText(
            f"{identity}\n{sku.base_list_price_krw:,}원 · 사진 {media_count}장 · {state_text}"
        )

    def _emit_sku_progress(self, sku_id: str, stage_label: str) -> None:
        """Throttle repeated per-SKU card progress events to protect the GUI queue."""
        now = time.monotonic_ns()
        with self._sku_progress_lock:
            last = self._last_sku_progress_ns.get(sku_id, 0)
            if now - last < _PROGRESS_THROTTLE_NS:
                return
            self._last_sku_progress_ns[sku_id] = now
        self.sku_progress.emit(sku_id, stage_label)

    def _clear_all_sku_progress(self) -> None:
        visible_busy_skus = tuple(self._busy_skus)
        self._busy_skus.clear()
        for sku_id in visible_busy_skus:
            self._set_inventory_progress(sku_id, None)

    def _sync_inventory_card_selection(self, *_args: object) -> None:
        selected_ids = {
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        }
        current = self.inventory_list.currentItem()
        if not selected_ids and current is not None:
            selected_ids.add(str(current.data(Qt.ItemDataRole.UserRole)))
        for sku_id, card in self._inventory_cards.items():
            card.set_selected(sku_id in selected_ids)

    def select_sku(self, sku_id: str) -> bool:
        """Refresh the list and select a SKU by stable ledger identity."""
        for attempt in range(2):
            for row in range(self.inventory_list.count()):
                item = self.inventory_list.item(row)
                if item is not None and str(item.data(Qt.ItemDataRole.UserRole)) == sku_id:
                    self.inventory_list.setCurrentRow(row)
                    self.inventory_list.scrollToItem(item)
                    return True
            if attempt == 0:
                self.state_filter.setCurrentIndex(0)
                self.refresh()
        self.status_message.emit(f"상품 작업실 목록에서 SKU를 찾지 못했습니다: {sku_id}")
        return False

    def _select_sku(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._sync_inventory_card_selection()
        if current is None:
            return
        sku_id = str(current.data(Qt.ItemDataRole.UserRole))
        self._current_sku = next((sku for sku in self._skus if sku.sku_id == sku_id), None)
        if self._current_sku is None:
            return
        self._media = self._repository.list_media(sku_id)
        self._bind_sku(self._current_sku)
        self._render_media()

    def _bind_sku(self, sku: Sku) -> None:
        self.save_button.setEnabled(True)
        bunjang_pid = sku.attributes.get("bunjang_pid")
        with self._repository.db.read_connection() as conn:
            listing = conn.execute(
                """
                SELECT remote_listing_id FROM channel_listings
                WHERE sku_id = ? AND channel_code = ?
                  AND remote_listing_id IS NOT NULL AND remote_listing_id != ''
                ORDER BY updated_at DESC LIMIT 1;
                """,
                (sku.sku_id, ChannelCode.BUNJANG.value),
            ).fetchone()
        if (not isinstance(bunjang_pid, str) or not bunjang_pid) and listing is not None:
            bunjang_pid = str(listing["remote_listing_id"])
        if isinstance(bunjang_pid, str) and bunjang_pid:
            exposure = "숨김" if sku.attributes.get("bunjang_hidden") is True else "노출중"
            sync_state = (
                "미반영"
                if sku.attributes.get("bunjang_sync_dirty") is True
                else "동기화됨"
            )
            details = [f"번개 PID: {bunjang_pid}", exposure, sync_state]
            registered = sku.attributes.get("bunjang_registered_at")
            if isinstance(registered, str) and registered:
                details.append(f"등록 {registered}")
            views = sku.attributes.get("bunjang_views")
            if isinstance(views, int) and not isinstance(views, bool):
                details.append(f"조회 {views:,}")
            self.bunjang_sync_label.setText(" · ".join(details))
            self.bunjang_sync_label.setVisible(True)
        else:
            self.bunjang_sync_label.setText("번개 연결 정보 없음")
            self.bunjang_sync_label.setVisible(False)
        self.price_input.setValue(sku.base_list_price_krw)
        evidence = sku.attributes.get("bunjang_price_evidence")
        recommended = _non_negative_int(sku.attributes.get("ai_recommended_price_krw"))
        if recommended is None:
            recommended = _non_negative_int(sku.attributes.get("ai_suggested_price_krw"))
        if recommended is None and isinstance(evidence, Mapping):
            recommended = _non_negative_int(evidence.get("recommended_krw"))
        self._ai_recommended_price = recommended
        self.price_evidence_label.setText(self._price_evidence_text(evidence))
        self.price_evidence_label.setToolTip(
            str(evidence.get("query") or "") if isinstance(evidence, Mapping) else ""
        )
        if sku.attributes.get("price_review_required") is True:
            reason = str(
                sku.attributes.get("price_review_reason") or "고가/가격급락 수동 검수 필요"
            )
            self.status_message.emit(
                f"⚠ {reason} · 가격 확인 후 💾 수정 저장을 눌러 잠금을 해제하세요."
            )
        self.ai_price_button.setEnabled(self._ai_recommended_price is not None)
        self.price_evidence_button.setEnabled(isinstance(evidence, Mapping))
        self.ai_price_button.setText(
            "AI 추천가 적용" if self._ai_recommended_price is not None else "AI 추천가"
        )
        self.title_input.setText(sku.title)
        self.brand_input.setText(sku.brand)
        self.model_line_input.setText(str(sku.attributes.get("model_line") or ""))
        self.style_code_input.setText(str(sku.attributes.get("style_code") or ""))
        self.category_input.setText(sku.category)
        self.gender_input.set_selected(sku.gender_target.value)
        if self.size_input.set_selected(sku.size):
            self.size_custom_input.setText(sku.size)
        else:
            self.size_input.clear_selection()
            self.size_custom_input.setText(sku.size)
        self.condition_input.set_selected(sku.condition_grade)
        self.color_input.setText(sku.color)
        self.description_input.setPlainText(sku.description)
        raw_tags = sku.attributes.get("hashtags")
        tags = (
            [str(tag) for tag in raw_tags if str(tag).strip()]
            if isinstance(raw_tags, (list, tuple))
            else [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
            if isinstance(raw_tags, str)
            else []
        )
        self.tags_label.setText(" · ".join(tags) if tags else "태그 없음")
        self._update_readiness_badges(sku)
        self._refresh_reconcile_controls(sku.sku_id)

    def _clear_review_panel(self) -> None:
        """Clear all review data when the active filter has no matching SKU."""
        self.bunjang_sync_label.setText("번개 연결 정보 없음")
        self.bunjang_sync_label.setVisible(False)
        self.bunjang_readiness_label.setText("번개장터 · 상품 선택 필요")
        self.bunjang_readiness_label.setToolTip("")
        self.bunjang_readiness_label.setStyleSheet(
            "QLabel { padding: 5px 7px; border-radius: 6px; background: #25252a; }"
        )
        self.fruits_readiness_label.setText("후루츠패밀리 · 상품 선택 필요")
        self.fruits_readiness_label.setToolTip("")
        self.fruits_readiness_label.setStyleSheet(
            "QLabel { padding: 5px 7px; border-radius: 6px; background: #25252a; }"
        )
        self.price_input.setValue(0)
        self._ai_recommended_price = None
        self.ai_price_button.setText("AI 추천가 적용")
        self.ai_price_button.setEnabled(False)
        self.price_evidence_button.setEnabled(False)
        self.price_evidence_label.setText("AI 추정가: - (번개 시세 표본 없음)")
        self.price_evidence_label.setToolTip("")
        self.title_input.clear()
        self.brand_input.clear()
        self.model_line_input.clear()
        self.style_code_input.clear()
        self.category_input.clear()
        self.gender_input.clear_selection()
        self.size_input.clear_selection()
        self.size_custom_input.clear()
        self.condition_input.clear_selection()
        self.color_input.clear()
        self.description_input.clear()
        self.tags_label.setText("태그 없음")
        self.save_button.setEnabled(False)
        self.reconcile_channel_input.clear()
        self.reconcile_channel_input.setEnabled(False)
        self.release_reconcile_button.setEnabled(False)
        self.release_reconcile_button.setVisible(False)

    def _price_evidence_text(self, evidence: object) -> str:
        recommended = self._ai_recommended_price
        if isinstance(evidence, Mapping):
            sample_count = _non_negative_int(evidence.get("sample_count")) or 0
            source = str(evidence.get("source") or "")
            if "market_tier" in evidence:
                final_price = _non_negative_int(evidence.get("recommended_krw"))
                details = [
                    f"추천가 {final_price:,}원" if final_price is not None else "추천가 -"
                ]
                tier_labels = {
                    "NON_MAINSTREAM": "비주류",
                    "MAINSTREAM": "주류",
                    "HIGH_END": "고가",
                }
                tier = tier_labels.get(str(evidence.get("market_tier") or ""))
                if tier:
                    details.append(tier)
                grade = str(evidence.get("visual_condition_grade") or "").strip()
                percentile = str(evidence.get("percentile_used") or "").strip()
                if grade:
                    grade_text = f"상태 {grade}"
                    if percentile.startswith("P"):
                        grade_text += f" ({percentile})"
                    details.append(grade_text)
                season_labels = {
                    "PEAK": "제철",
                    "SHOULDER": "환절기",
                    "OFF_SEASON": "역시즌",
                }
                season = season_labels.get(str(evidence.get("season_status") or ""))
                if season:
                    details.append(season)
                retail_price = _non_negative_int(evidence.get("retail_price_krw"))
                if retail_price:
                    details.append(f"신품가 참고 {retail_price:,}원")
                if evidence.get("defer_markdown_until_season") is True:
                    details.append("제철까지 마크다운 보류")
                if evidence.get("retail_anchor_warning"):
                    details.append("신품가 대비 시세 저평가 확인")
                learned_count = _non_negative_int(
                    evidence.get("learned_sample_count")
                )
                learned_multiplier = evidence.get("learned_multiplier")
                learned_basis = str(evidence.get("learned_basis") or "none")
                if (
                    learned_count is not None
                    and learned_count >= 3
                    and learned_basis != "none"
                    and isinstance(learned_multiplier, (int, float))
                    and not isinstance(learned_multiplier, bool)
                ):
                    percent = round((float(learned_multiplier) - 1.0) * 100)
                    percent_text = f"{percent:+d}%" if percent else "0%"
                    details.append(
                        f"자체학습 {percent_text} (판매 {learned_count}건)"
                    )
                return " · ".join(details)
            market_recommended = _non_negative_int(evidence.get("recommended_krw"))
            if market_recommended is not None and market_recommended > 0:
                recommended = market_recommended
            min_krw = _non_negative_int(evidence.get("min_krw")) or 0
            max_krw = _non_negative_int(evidence.get("max_krw")) or 0
            platforms_raw = evidence.get("platforms_used")
            platforms = (
                [str(value) for value in platforms_raw]
                if isinstance(platforms_raw, (tuple, list))
                else []
            )
            platform_labels = {
                "bunjang": "번개",
                "karrot": "당근",
                "joongna": "중고나라",
                "fruitsfamily": "후루츠패밀리",
            }
            if source == "global_ai_fallback":
                amount = f"{recommended:,}원" if recommended is not None else "-"
                return (
                    f"글로벌/AI 추정가: {amount} "
                    "(국내 시세 표본 부족 · 해외/아카이브 기준)"
                )
            if source in {
                "bunjang_live",
                "karrot_live",
                "joongna_live",
                "fruitsfamily_live",
                "multi_kr_live",
            } and sample_count > 0 and recommended is not None:
                used_labels = [
                    platform_labels[name]
                    for name in platforms
                    if name in platform_labels
                ]
                label = "·".join(used_labels) if used_labels else {
                    "bunjang_live": "번개",
                    "karrot_live": "당근",
                    "joongna_live": "중고나라",
                    "fruitsfamily_live": "후루츠패밀리",
                    "multi_kr_live": "국내 통합",
                }[source]
                return (
                    f"{label} 시세: {recommended:,}원 "
                    f"(표본 {sample_count}건 · {min_krw:,}~{max_krw:,}원)"
                )
            if sample_count > 0:
                prefix = (
                    f"AI 추정가: {recommended:,}원"
                    if recommended is not None
                    else "AI 추정가: -"
                )
                return f"{prefix} (번개 시세 표본 부족: {sample_count}건)"
        if recommended is not None and recommended > 0:
            return f"AI 추정가: {recommended:,}원 (번개 시세 표본 없음)"
        return "AI 추정가: - (번개 시세 표본 없음)"

    def _refresh_reconcile_controls(self, sku_id: str) -> None:
        channels = self._reconcile_channels.get(sku_id, ())
        self.reconcile_channel_input.clear()
        labels = {
            ChannelCode.BUNJANG.value: "번개장터",
            ChannelCode.FRUITS.value: "후루츠패밀리",
            ChannelCode.BAND.value: "네이버 밴드",
        }
        for channel in channels:
            self.reconcile_channel_input.addItem(
                labels.get(channel, channel), channel
            )
        enabled = bool(channels)
        self.reconcile_channel_input.setEnabled(enabled)
        self.release_reconcile_button.setEnabled(enabled)

    def release_unlisted_reconcile(self, *_args: object) -> None:
        sku = self._current_sku
        channel = str(self.reconcile_channel_input.currentData() or "")
        if sku is None or not channel:
            self.status_message.emit("미등록 확인이 필요한 출고 보류 상품을 선택하세요.")
            return
        answer = QMessageBox.question(
            self,
            "미등록 확인",
            (
                "실제 마켓에 올라가지 않은 것을 확인했습니다. "
                "출고 보류를 해제하고 작업 대기로 되돌립니다."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = self._repository.release_unlisted_reconcile(
                sku.sku_id,
                ChannelCode(channel),
                actor="studio_workspace",
            )
            self.status_message.emit(
                f"미등록 확인 완료 · {channel} 출고 보류 해제 ({removed}건)"
            )
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def apply_ai_recommended_price(self, *_args: object) -> None:
        """Restore the last ledgered AI suggestion to the editable price field."""
        if self._ai_recommended_price is None:
            self.status_message.emit("저장된 AI 추천가가 없습니다. AI 분석을 먼저 실행하세요.")
            return
        self.price_input.setValue(self._ai_recommended_price)
        self.status_message.emit(f"AI 추천가 {self._ai_recommended_price:,}원을 적용했습니다.")

    def show_price_evidence(self, *_args: object) -> None:
        sku = self._current_sku
        if sku is None:
            return
        evidence = sku.attributes.get("bunjang_price_evidence")
        if not isinstance(evidence, Mapping):
            return
        dialog = PriceEvidenceDialog(evidence, self)
        self._price_evidence_dialog = dialog
        dialog.exec()

    def _update_readiness_badges(self, sku: Sku | None = None) -> None:
        current = sku or self._current_sku
        if current is None:
            return
        media = effective_media(
            [
                item
                for item in self._repository.list_media(current.sku_id)
                if item.media_role != MediaRole.STUDIO_VTON
            ]
        )
        media_paths = [item.original_path for item in media]
        category_id = resolve_category_id(current.category, current.gender_target)
        leaf = BUNJANG_LEAVES_BY_ID.get(category_id)
        size = normalize_size(
            current.size,
            evidence=current.attributes.values(),
            category=current.category,
        )
        size_ok = is_size_exempt_category(current.category, category_id=category_id) or (
            bool(size.strip())
            and size.casefold() not in {"확인 필요", "미확인", "미상", "기타"}
        )
        bunjang_missing: list[str] = []
        if leaf is None:
            bunjang_missing.append("카테고리 매핑")
        if not size_ok:
            bunjang_missing.append("사이즈 매핑")
        if not current.title.strip():
            bunjang_missing.append("상품명")
        elif len(current.title.strip()) > 40:
            bunjang_missing.append("상품명(40자 초과)")
        if not current.description.strip():
            bunjang_missing.append("상세 설명")
        if current.base_list_price_krw <= 0:
            bunjang_missing.append("판매가")
        if not media_paths:
            bunjang_missing.append("사진")
        if len(media_paths) > 12:
            bunjang_missing.append("사진 수(최대 12장)")
        self._set_readiness_badge(
            self.bunjang_readiness_label,
            "번개장터",
            bunjang_missing,
            detail=(
                f"카테고리: {leaf.path if leaf is not None else '매핑 불가'} · "
                f"사이즈: {size if size_ok else '매핑 불가'}"
            ),
        )

        fruits = map_sku_to_fruits(current, photos=media_paths)
        fruits_missing = [str(field) for field in fruits["missing_fields"]]
        self._set_readiness_badge(
            self.fruits_readiness_label,
            "후루츠패밀리",
            fruits_missing,
            detail=(
                f"카테고리: {fruits['category'] or '매핑 불가'}"
                f"/{fruits['subcategory'] or '매핑 불가'} · "
                f"사이즈: {fruits['size'] or '매핑 불가'}"
            ),
        )

    @staticmethod
    def _set_readiness_badge(
        label: QLabel, channel: str, missing: list[str], *, detail: str
    ) -> None:
        if missing:
            missing_detail = "필수 누락: " + ", ".join(missing)
            label.setText(
                f"{channel} · 준비 미완료 · 필수 누락 {len(missing)} ({missing_detail})"
            )
            label.setStyleSheet(
                "QLabel { padding: 5px 7px; border-radius: 6px; "
                "background: #3b2922; color: #ffd0ad; }"
            )
            label.setToolTip(detail + "\n" + missing_detail)
        else:
            label.setText(f"{channel} · 등록 준비됨 · 카테고리/사이즈/필수값 확인")
            label.setStyleSheet(
                "QLabel { padding: 5px 7px; border-radius: 6px; "
                "background: #20362d; color: #c6f3d5; }"
            )
            label.setToolTip(detail + "\n필수 항목 누락 없음")

    def save_current(self) -> None:
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("저장할 상품이 선택되지 않았습니다.")
            return
        if self._save_command is None:
            self.status_message.emit("상품 저장 서비스가 연결되지 않았습니다.")
            return
        try:
            fields: dict[str, object] = {
                "title": self.title_input.text().strip(),
                "brand": self.brand_input.text().strip(),
                "category": self.category_input.text().strip(),
                "size": self.size_custom_input.text().strip() or "Free",
                "gender_target": GenderTarget(
                    self.gender_input.selected_value or GenderTarget.UNISEX.value
                ),
                "condition_grade": self.condition_input.selected_value or "사용감 없음",
                "color": self.color_input.text().strip(),
                "description": self.description_input.toPlainText().strip(),
                "base_list_price_krw": self.price_input.value(),
                "band_list_price_krw": self.price_input.value(),
                "attributes": {
                    **sku.attributes,
                    "model_line": self.model_line_input.text().strip(),
                    "style_code": self.style_code_input.text().strip(),
                },
            }
            updated = self._save_command(
                sku.sku_id,
                sku.lock_version,
                fields,
            )
            self._current_sku = updated
            self._bind_sku(updated)
            self.status_message.emit(f"{updated.sku_code} 수정 내용을 저장했습니다.")
            self.skus_changed.emit((updated.sku_id,))
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _record_sale_outcome(self, *_args: object) -> None:
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("판매 확정할 상품을 선택하세요.")
            return
        command = self._record_sale_outcome_command
        if command is None:
            self.status_message.emit("판매 확정 서비스가 연결되지 않았습니다.")
            return
        default_price = (
            sku.final_sold_price
            if sku.final_sold_price is not None and sku.final_sold_price > 0
            else sku.base_list_price_krw
        )
        dialog = _SaleOutcomeDialog(default_price, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            command(
                sku.sku_id,
                dialog.final_price_krw,
                dialog.channel_code,
                dialog.notes,
            )
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self.status_message.emit(detail)
            QMessageBox.warning(self, "판매 확정 실패", detail)
            return
        message = (
            f"{sku.sku_code} 상품을 {dialog.final_price_krw:,}원으로 판매 확정했습니다.\n"
            f"판매 채널: {dialog.channel_code}"
        )
        self.status_message.emit(message)
        QMessageBox.information(self, "판매 확정 완료", message)
        self.skus_changed.emit((sku.sku_id,))
        self.refresh()
        refreshed = self._repository.get_sku(sku.sku_id)
        if refreshed is not None:
            self._current_sku = refreshed
            self._bind_sku(refreshed)

    def _render_media(self) -> None:
        if self._preview_mode == "vton" and not any(
            item.media_role == MediaRole.STUDIO_VTON for item in self._media
        ):
            self._preview_mode = "original"
        self._shadow_sources = studio_shadow_original_map(self._media)
        visible_media = effective_media(self._media, preserve_order=True)
        visible_ids = {item.media_id for item in visible_media}
        if (
            self._selected_media is not None
            and self._selected_media.media_id not in visible_ids
        ):
            replacement_id = next(
                (
                    shadow_id
                    for shadow_id, source in self._shadow_sources.items()
                    if source.media_id == self._selected_media.media_id
                ),
                None,
            )
            self._selected_media = next(
                (
                    item
                    for item in visible_media
                    if item.media_id == replacement_id
                ),
                visible_media[0] if visible_media else None,
            )
        self.filmstrip.blockSignals(True)
        self.filmstrip.clear()
        self._filmstrip_widgets.clear()
        for number, media in enumerate(visible_media, start=1):
            pixmap = load_thumbnail_pixmap(
                self._media_thumbnail_path(media), size=88, radius=8
            )
            item = QListWidgetItem(str(number))
            item.setData(Qt.ItemDataRole.UserRole, media.media_id)
            item.setSizeHint(QSize(100, 100))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.filmstrip.addItem(item)
            thumbnail = _FilmstripThumbnail(number, pixmap)
            self.filmstrip.setItemWidget(item, thumbnail)
            self._filmstrip_widgets[media.media_id] = thumbnail
            if self._selected_media and media.media_id == self._selected_media.media_id:
                self.filmstrip.setCurrentItem(item)
        self.filmstrip.blockSignals(False)
        if visible_media:
            if self.filmstrip.currentItem() is None:
                self.filmstrip.setCurrentRow(0)
                self._selected_media = visible_media[0]
            self._update_filmstrip_selection()
            self._show_current_image()
        else:
            self._selected_media = None
            self.image_canvas.clear()
        self.delete_photo_button.setEnabled(bool(visible_media))
        self._update_media_order_controls()

    def _update_filmstrip_selection(self, *_args: object) -> None:
        current = self.filmstrip.currentItem()
        selected_id = (
            str(current.data(Qt.ItemDataRole.UserRole))
            if current is not None
            else None
        )
        for media_id, widget in self._filmstrip_widgets.items():
            widget.set_selected(media_id == selected_id)

    def _select_media(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._update_filmstrip_selection()
        if current is None:
            return
        media_id = str(current.data(Qt.ItemDataRole.UserRole))
        self._selected_media = next(
            (media for media in self._media if media.media_id == media_id), None
        )
        self._show_current_image()
        self._update_media_order_controls()

    def set_selected_media_primary(self, *_args: object) -> None:
        selected = self._selected_media
        if selected is None:
            self.status_message.emit("대표 이미지로 지정할 사진을 선택하세요.")
            return
        ordered_visible = [
            item.media_id
            for item in effective_media(self._media, preserve_order=True)
        ]
        ordered_visible.remove(selected.media_id)
        ordered_visible.insert(0, selected.media_id)
        ordered = self._full_media_order(ordered_visible)
        self._persist_media_order(ordered, event_type="SKU_MEDIA_PRIMARY_CHANGED")

    def move_selected_media(self, direction: int) -> None:
        selected = self._selected_media
        if selected is None or direction not in {-1, 1}:
            return
        visible = effective_media(self._media, preserve_order=True)
        ordered = [item.media_id for item in visible]
        source_index = ordered.index(selected.media_id)
        target_index = max(0, min(len(ordered) - 1, source_index + direction))
        if target_index == source_index:
            return
        ordered.pop(source_index)
        ordered.insert(target_index, selected.media_id)
        self._persist_media_order(
            self._full_media_order(ordered), event_type="SKU_MEDIA_REORDERED"
        )

    def _full_media_order(self, visible_ids: list[str]) -> list[str]:
        """Expand the filmstrip order to the repository's complete row set.

        A hidden source row follows its visible studio replacement so manual
        changes keep the pair in one slot while satisfying reorder_media's
        complete-ID contract.
        """
        media_by_id = {item.media_id: item for item in self._media}
        source_by_shadow = studio_shadow_original_map(self._media)
        ordered: list[str] = []
        for media_id in visible_ids:
            if media_id not in ordered:
                ordered.append(media_id)
            source = source_by_shadow.get(media_id)
            if source is not None and source.media_id not in ordered:
                ordered.append(source.media_id)
        for item in self._media:
            if item.media_id in media_by_id and item.media_id not in ordered:
                ordered.append(item.media_id)
        return ordered

    def _persist_media_order(self, ordered_ids: list[str], *, event_type: str) -> None:
        sku = self._current_sku
        if sku is None:
            return
        selected_id = self._selected_media.media_id if self._selected_media else ordered_ids[0]
        try:
            self._media = list(
                self._repository.reorder_media(sku.sku_id, tuple(ordered_ids))
            )
            self._selected_media = next(
                (item for item in self._media if item.media_id == selected_id),
                self._media[0] if self._media else None,
            )
            self._uow.record_sku_media_change(
                sku.sku_id,
                event_type=event_type,
                actor="studio_workspace",
                payload={
                    "media_ids": ordered_ids,
                    "primary_media_id": ordered_ids[0],
                },
            )
            self._render_media()
            self._refresh_sku_thumbnail(sku.sku_id)
            self._update_readiness_badges(sku)
            self.status_message.emit("대표 사진과 업로드 순서를 저장했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _update_media_order_controls(self) -> None:
        visible_media = effective_media(self._media, preserve_order=True)
        selected_index = next(
            (
                index
                for index, item in enumerate(visible_media)
                if self._selected_media is not None
                and item.media_id == self._selected_media.media_id
            ),
            -1,
        )
        available = selected_index >= 0
        self.set_primary_button.setEnabled(available)
        self.move_media_up_button.setEnabled(available and selected_index > 0)
        self.move_media_down_button.setEnabled(
            available and selected_index < len(visible_media) - 1
        )

    def _show_current_image(self) -> None:
        media = self._selected_media
        if media is None:
            self.image_canvas.clear()
            return
        self.image_canvas.load_path(self._media_preview_path(media))

    def _media_thumbnail_path(self, media: SkuMedia) -> str:
        """Filmstrip/card thumbnails always show the catalog cutout when present."""
        if media.media_role == MediaRole.STUDIO_VTON:
            return media.studio_path or media.original_path
        if media.media_role == MediaRole.STUDIO_SHADOW:
            return media.studio_path or media.original_path
        return media.original_path

    def _media_preview_path(self, media: SkuMedia) -> str:
        if media.media_role == MediaRole.STUDIO_VTON:
            return media.studio_path or media.original_path
        if media.media_role == MediaRole.STUDIO_SHADOW:
            if self._preview_mode == "original":
                source = self._shadow_sources.get(media.media_id)
                return source.original_path if source is not None else media.original_path
            return media.studio_path or media.original_path
        if self._preview_mode == "studio" and media.studio_path:
            return media.studio_path
        return media.original_path

    def _cycle_preview_mode(self, *_args: object) -> None:
        modes = ["original", "studio"]
        if any(item.media_role == MediaRole.STUDIO_VTON for item in self._media):
            modes.append("vton")
        if self._preview_mode not in modes:
            self._preview_mode = "original"
        current_index = modes.index(self._preview_mode)
        self._preview_mode = modes[(current_index + 1) % len(modes)]
        if self._preview_mode == "vton":
            vton_media = next(
                (item for item in self._media if item.media_role == MediaRole.STUDIO_VTON),
                None,
            )
            if vton_media is not None:
                self._selected_media = vton_media
                for row in range(self.filmstrip.count()):
                    item = self.filmstrip.item(row)
                    if (
                        item is not None
                        and item.data(Qt.ItemDataRole.UserRole) == vton_media.media_id
                    ):
                        self.filmstrip.setCurrentItem(item)
                        break
        self._show_current_image()
        self._render_media()

    def _set_shot_type(self, shot_type: ShotType) -> None:
        if self._selected_media is None or self._shot_type_command is None:
            return
        try:
            updated = self._shot_type_command(self._selected_media.media_id, shot_type)
            self._selected_media = updated
            self._media = self._repository.list_media(updated.sku_id)
            self._render_media()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _size_text_changed(self, value: str) -> None:
        if not self.size_input.set_selected(value):
            self.size_input.clear_selection()

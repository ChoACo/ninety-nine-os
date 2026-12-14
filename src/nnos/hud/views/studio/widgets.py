"""Reusable widgets and helper models for StudioWorkspace (PR-79)."""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock

from PyQt6.QtCore import (
    QSize,
    Qt,
    QThread,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import ShotType, SkuState
from nnos.hud.theme import (
    BASE,
    BORDER,
    ELEVATED,
    ERROR,
    FOREGROUND,
    MUTED,
    SUCCESS,
    SURFACE,
    WARNING,
    status_label,
)
from nnos.hud.widgets.design_system import (
    set_badge_tint,
)
from nnos.hud.widgets.image_canvas import AspectImageCanvas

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

_INVENTORY_CARD_QSS = f"""
QListWidget#inventoryList, QListWidget#filmstrip {{
    background-color: {BASE};
    border: 0;
}}
QListWidget#inventoryList::item, QListWidget#filmstrip::item {{
    background: transparent;
    border: 0;
    padding: 0;
}}
QLabel#inventoryThumbnail, QLabel#filmstripThumbnailImage,
QLabel#inventoryTitle, QLabel#inventoryPhotoCount, QLabel#inventoryPrice,
QLabel#inventoryProgressLabel, QWidget#inventoryProgress {{
    background: transparent;
    border: 0;
    padding: 0;
}}
QFrame#inventoryCard {{
    background-color: {SURFACE};
    border: 1px solid {BORDER};
    border-radius: 10px;
}}
QFrame#inventoryCard[selected="true"] {{
    background-color: {ELEVATED};
    border: 1px solid {SUCCESS};
}}
QLabel#inventoryTitle {{
    color: {FOREGROUND};
    font-size: 13px;
    font-weight: 600;
}}
QLabel#inventoryPhotoCount {{
    color: {FOREGROUND};
    font-size: 12px;
    font-weight: 700;
}}
QLabel#inventoryPrice {{
    color: {MUTED};
    font-size: 11px;
}}
QLabel#inventoryState {{
    color: {MUTED};
    background-color: {ELEVATED};
    border: 1px solid {BORDER};
    border-radius: 8px;
    padding: 1px 7px;
    font-size: 10px;
}}
QLabel#inventoryProgressLabel {{
    color: {MUTED};
    font-size: 10px;
}}
QProgressBar#inventoryProgressBar {{
    background-color: {ELEVATED};
    border: 0;
    border-radius: 3px;
    min-height: 6px;
    max-height: 6px;
}}
QProgressBar#inventoryProgressBar::chunk {{
    background-color: {SUCCESS};
    border-radius: 3px;
}}
QFrame#filmstripThumbnail {{
    background-color: {SURFACE};
    border: 2px solid {BORDER};
    border-radius: 9px;
}}
QFrame#filmstripThumbnail[selected="true"] {{
    background-color: {ELEVATED};
    border: 2px solid {SUCCESS};
}}
QLabel#filmstripNumber {{
    background-color: rgba(14, 16, 21, 225);
    color: {FOREGROUND};
    border: 1px solid rgba(255, 255, 255, 135);
    border-radius: 9px;
    font-size: 11px;
    font-weight: 700;
}}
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
        display_price_krw: int | None = None,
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
        display_price = (
            display_price_krw if display_price_krw is not None else sku.base_list_price_krw
        )
        self.price_label = QLabel(f"{display_price:,}원")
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
        set_badge_tint(self.state_label, tint)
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
            button.setProperty("role", "chip")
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



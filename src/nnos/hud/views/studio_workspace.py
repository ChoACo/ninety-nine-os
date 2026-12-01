"""Layer-5 product photo review, catalog editing, and analysis workspace."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from PyQt6.QtCore import Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtGui import QIcon, QKeyEvent
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import LiquidateTransitionCommand, Sku, SkuMedia
from nnos.domain.enums import GenderTarget, ShotType, SkuState
from nnos.domain.uid import compute_item_uid
from nnos.hud.widgets.image_canvas import AspectImageCanvas, load_image_pixmap
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

FolderImport = Callable[[Path], object]
AnalyzeCommand = Callable[[tuple[str, ...]], object]
StudioCommand = Callable[[str, str], object]
TryonCommand = Callable[[str], object]
SaveCommand = Callable[[str, int, dict[str, object]], Sku]
ShotTypeCommand = Callable[[str, ShotType], SkuMedia]
RegroupCommand = Callable[[str], tuple[str, ...]]
ChannelCommand = Callable[[str, str], object]
ProgressReporter = Callable[[int, int, str], None]
BackgroundOperation = Callable[[ProgressReporter], object]

PREMIUM_TRYON_CONFIRMATION_TEXT = (
    "선택한 상품 1벌에만 상업용 FASHN 모델 착샷을 생성합니다.\n"
    "예상 비용: 약 $0.075 (약 100원)\n\n"
    "진행하시겠습니까?"
)


class _BackgroundTask(QThread):
    """Run one long-running workspace command without blocking the HUD thread."""

    progress = pyqtSignal(int, int, str, arguments=())
    outcome = pyqtSignal(bool, object, arguments=())

    def __init__(self, operation: BackgroundOperation, parent: QWidget) -> None:
        super().__init__(parent)
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation(self.progress.emit)
        except Exception as exc:
            self.outcome.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.outcome.emit(True, result)


class _InventoryList(QListWidget):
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


_STATE_FILTERS = (
    ("활성 재고", "ACTIVE"),
    ("전체", ""),
    ("촬영", SkuState.PHOTOGRAPHED.value),
    ("분석", SkuState.ANALYZED.value),
    ("등록", SkuState.LISTED.value),
    ("순환", SkuState.ROTATING.value),
    ("판매", SkuState.SOLD.value),
    ("폐기", SkuState.LIQUIDATED.value),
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

    def __init__(
        self,
        db: object,
        parent: QWidget | None = None,
        *,
        folder_import: FolderImport | None = None,
        analyze_command: AnalyzeCommand | None = None,
        studio_command: StudioCommand | None = None,
        tryon_command: TryonCommand | None = None,
        save_command: SaveCommand | None = None,
        shot_type_command: ShotTypeCommand | None = None,
        regroup_command: RegroupCommand | None = None,
        channel_command: ChannelCommand | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self._repository = SkuRepository(db)  # type: ignore[arg-type]
        self._uow = LedgerUnitOfWork(db)  # type: ignore[arg-type]
        self._folder_import = folder_import
        self._analyze_command = analyze_command
        self._studio_command = studio_command
        self._tryon_command = tryon_command
        self._save_command = save_command
        self._shot_type_command = shot_type_command
        self._regroup_command = regroup_command
        self._channel_command = channel_command
        self._active_task: _BackgroundTask | None = None
        self._task_outcome: tuple[bool, object] | None = None
        self._task_success_handler: Callable[[object], None] | None = None
        self._skus: list[Sku] = []
        self._media: list[SkuMedia] = []
        self._current_sku: Sku | None = None
        self._selected_media: SkuMedia | None = None
        self._preview_mode = "original"

        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(10)
        self._job_buttons: list[QPushButton] = []
        root.addWidget(self._build_toolbar())
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_inventory_panel())
        splitter.addWidget(self._build_media_panel())
        splitter.addWidget(self._build_review_panel())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 6)
        splitter.setStretchFactor(2, 3)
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

    def _build_toolbar(self) -> QWidget:
        toolbar = QHBoxLayout()
        self.import_button = QPushButton("📁 촬영 폴더 불러오기")
        self.import_button.clicked.connect(self._choose_folder)
        self._job_buttons.append(self.import_button)
        toolbar.addWidget(self.import_button)
        self.analyze_selected_button = QPushButton("✨ 선택 AI 분석")
        self.analyze_selected_button.clicked.connect(self._analyze_selected)
        self._job_buttons.append(self.analyze_selected_button)
        toolbar.addWidget(self.analyze_selected_button)
        self.analyze_all_button = QPushButton("✨ 전체 AI 분석")
        self.analyze_all_button.clicked.connect(self._analyze_all)
        self._job_buttons.append(self.analyze_all_button)
        toolbar.addWidget(self.analyze_all_button)
        self.cutout_button = QPushButton("🎨 스튜디오 누끼")
        self.cutout_button.clicked.connect(lambda: self._run_studio("shadow"))
        self._job_buttons.append(self.cutout_button)
        toolbar.addWidget(self.cutout_button)
        self.vton_button = QPushButton("👗 프리미엄 착샷 (선택 1벌)")
        self.vton_button.clicked.connect(self._request_premium_tryon)
        self._job_buttons.append(self.vton_button)
        toolbar.addWidget(self.vton_button)
        toolbar.addStretch(1)
        self.state_filter = QComboBox()
        for label, state in _STATE_FILTERS:
            self.state_filter.addItem(label, state)
        self.state_filter.currentIndexChanged.connect(self.refresh)
        toolbar.addWidget(QLabel("상태"))
        toolbar.addWidget(self.state_filter)
        container = QWidget()
        container.setLayout(toolbar)
        return container

    def _build_inventory_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.addWidget(QLabel("재고 · 상품"))
        self.inventory_list = _InventoryList()
        self.inventory_list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.inventory_list.currentItemChanged.connect(self._select_sku)
        self.inventory_list.itemSelectionChanged.connect(self._update_restore_button)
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
        self.compare_button = QPushButton("원본 ↔ 스튜디오 ↔ 착샷")
        self.compare_button.clicked.connect(self._cycle_preview_mode)
        header.addWidget(self.compare_button)
        layout.addLayout(header)
        self.image_canvas = AspectImageCanvas()
        layout.addWidget(self.image_canvas, 1)
        self.filmstrip = QListWidget()
        self.filmstrip.setFlow(QListWidget.Flow.LeftToRight)
        self.filmstrip.setMaximumHeight(96)
        self.filmstrip.currentItemChanged.connect(self._select_media)
        layout.addWidget(self.filmstrip)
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
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(2, 2, 2, 2)

        price_row = QHBoxLayout()
        self.price_input = QSpinBox()
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        price_row.addWidget(self.price_input, 1)
        for amount, label in ((-5_000, "-5천"), (-1_000, "-1천"), (1_000, "+1천"), (5_000, "+5천")):
            button = QPushButton(label)
            button.clicked.connect(
                lambda _checked=False, delta=amount: self.price_input.setValue(
                    max(0, self.price_input.value() + delta)
                )
            )
            price_row.addWidget(button)
        form.addRow("가격", price_row)

        self.title_input = QLineEdit()
        self.brand_input = QLineEdit()
        self.category_input = QLineEdit()
        form.addRow("상품명", self.title_input)
        form.addRow("브랜드", self.brand_input)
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
        scroll.setWidget(form_widget)
        root.addWidget(scroll, 1)

        self.save_button = QPushButton("💾 수정 저장")
        self.save_button.clicked.connect(self.save_current)
        root.addWidget(self.save_button)
        channels = QVBoxLayout()
        for channel, label in (
            ("bunjang", "⚡ 번개 준비/등록"),
            ("fruits", "🍒 후루츠 준비/등록"),
            ("band", "📢 밴드 예약 추가"),
        ):
            button = QPushButton(label)
            button.clicked.connect(
                lambda _checked=False, code=channel: self._request_channel_action(code)
            )
            channels.addWidget(button)
        root.addLayout(channels)
        self.review_scroll = scroll
        return panel

    def refresh(self, *_args: object) -> None:
        current_id = self._current_sku.sku_id if self._current_sku else None
        state = str(self.state_filter.currentData() or "") if hasattr(self, "state_filter") else ""
        with self._repository.db.read_connection() as conn:
            if state == "ACTIVE":
                rows = conn.execute(
                    "SELECT * FROM skus WHERE state != ?;",
                    (SkuState.LIQUIDATED.value,),
                ).fetchall()
            elif state:
                rows = conn.execute(
                    "SELECT * FROM skus WHERE state = ?;", (state,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM skus;").fetchall()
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
        selected_item: QListWidgetItem | None = None
        for sku in self._skus:
            media = media_by_sku[sku.sku_id]
            identity = sku.title.strip() or " · ".join(
                part for part in (sku.brand.strip(), sku.size.strip()) if part
            ) or "상품명 미입력"
            item = QListWidgetItem(
                f"{identity}\n{sku.base_list_price_krw:,}원 · 사진 {len(media)}장 · "
                f"{_STATE_LABELS[sku.state]}"
            )
            item.setData(Qt.ItemDataRole.UserRole, sku.sku_id)
            primary = next((entry for entry in media if entry.is_primary), None)
            if primary is not None:
                thumbnail_path = self._media_preview_path(primary)
                thumbnail = load_image_pixmap(thumbnail_path)
                if not thumbnail.isNull():
                    item.setIcon(
                        QIcon(thumbnail.scaled(
                            54, 54, Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        ))
                    )
            self.inventory_list.addItem(item)
            if sku.sku_id == current_id:
                selected_item = item
        self.inventory_list.blockSignals(False)
        if selected_item is not None:
            self.inventory_list.setCurrentItem(selected_item)
        elif self.inventory_list.count():
            self.inventory_list.setCurrentRow(0)
        else:
            self._current_sku = None
            self._media = []
            self._render_media()
        self._update_restore_button()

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
            if filter_data not in ("", "ACTIVE", SkuState.PHOTOGRAPHED.value):
                photographed_index = self.state_filter.findData(
                    SkuState.PHOTOGRAPHED.value
                )
                if photographed_index >= 0:
                    self.state_filter.setCurrentIndex(photographed_index)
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
        eligible_filter = state_filter in {"", SkuState.LIQUIDATED.value}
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
        names = [
            sku.title or sku.sku_code
            for sku in self._skus
            if sku.sku_id in sku_ids
        ]
        answer = QMessageBox.question(
            self,
            "상품 폐기",
            f"{', '.join(names)} 상품을 폐기 처리할까요?\n"
            "연결된 활성 채널 등록도 내림 대기 처리됩니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            with self._uow.db.write_transaction():
                for sku_id in sku_ids:
                    sku = self._repository.get_sku(sku_id)
                    if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                        raise ValueError("판매/폐기된 상품은 다시 폐기할 수 없습니다.")
                    self._uow.liquidate_sku_and_delist_all(
                        LiquidateTransitionCommand(
                            sku_id=sku_id,
                            actor="studio_workspace",
                            reason="studio_delete",
                        )
                    )
            self.status_message.emit(f"상품 {len(sku_ids)}개를 폐기했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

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
            lambda progress: command(source.sku_id),
            self._finish_regroup,
        )

    def _finish_regroup(self, result: object) -> None:
        created_ids = tuple(str(sku_id) for sku_id in cast(Sequence[object], result))
        if not created_ids:
            self.status_message.emit("촬영 시각 기준으로 분할된 상품이 없습니다.")
            return
        photographed_index = self.state_filter.findData(SkuState.PHOTOGRAPHED.value)
        if photographed_index >= 0:
            self.state_filter.setCurrentIndex(photographed_index)
        self._current_sku = self._repository.get_sku(created_ids[0])
        self.refresh()
        self.status_message.emit(
            f"자동 재분할 완료 · {len(created_ids)}벌 생성, 기존 묶음 상품 폐기"
        )

    def _analyze_selected(self) -> None:
        self._run_analysis(self._selected_ids())

    def _analyze_all(self) -> None:
        self._run_analysis(tuple(sku.sku_id for sku in self._skus))

    def _run_analysis(self, sku_ids: tuple[str, ...]) -> None:
        if not sku_ids:
            self.status_message.emit("분석할 상품을 선택하세요.")
            return
        if self._analyze_command is None:
            self.status_message.emit("AI 분석 서비스가 연결되지 않았습니다.")
            return
        command = self._analyze_command

        def analyze(progress: ProgressReporter) -> tuple[str, ...]:
            results: list[str] = []
            for index, sku_id in enumerate(sku_ids, start=1):
                progress(
                    index - 1,
                    len(sku_ids),
                    f"AI 분석 중... ({index}/{len(sku_ids)})",
                )
                result = command((sku_id,))
                results.extend(str(item) for item in cast(Sequence[object], result))
                progress(
                    index,
                    len(sku_ids),
                    f"AI 분석 중... ({index}/{len(sku_ids)})",
                )
            return tuple(results)

        self._start_background_task(
            "AI 분석 준비 중...", analyze, self._finish_analysis
        )

    def _finish_analysis(self, result: object) -> None:
        self.status_message.emit(f"AI 분석 완료: {result}")
        self.refresh()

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
            operation,
            self._finish_studio,
        )

    def _run_studio(self, mode: str) -> None:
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
        self._start_background_task(
            title,
            lambda progress: command(sku_id, mode),
            self._finish_studio,
        )

    def _finish_studio(self, result: object) -> None:
        self.status_message.emit(f"스튜디오 처리 완료: {result}")
        self.refresh()
        if isinstance(result, (tuple, list)):
            result_paths = {str(Path(str(path)).resolve(strict=False)) for path in result}
            vton_media = next(
                (
                    item for item in self._media
                    if item.media_role.value == "STUDIO_VTON"
                    and str(Path(item.original_path).resolve(strict=False)) in result_paths
                ),
                None,
            )
        else:
            vton_media = None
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
        if self._current_sku is None:
            self.status_message.emit("먼저 상품을 선택하세요.")
            return
        sku_id = self._current_sku.sku_id
        if self._channel_command is None:
            self.channel_action_requested.emit(sku_id, channel)
            return
        command = self._channel_command
        self._start_background_task(
            f"{channel} 등록 준비 중...",
            lambda progress: command(sku_id, channel),
            lambda result: self.status_message.emit(str(result)),
        )

    def _start_background_task(
        self,
        label: str,
        operation: BackgroundOperation,
        success_handler: Callable[[object], None],
    ) -> None:
        if self._active_task is not None:
            return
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
        outcome = self._task_outcome
        task = self._active_task
        self._active_task = None
        if task is not None:
            task.deleteLater()
        self._task_outcome = None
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
            if message.startswith("ModelTemplateNotFoundError:"):
                guidance = (
                    "착샷 기준 모델 사진(mens_minimal_01.jpg, "
                    "womens_minimal_01.jpg, kids_minimal_01.jpg)을 "
                    "vton_templates 폴더에 넣어주세요"
                )
                self.refresh()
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

    def _select_sku(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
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
        self.price_input.setValue(sku.base_list_price_krw)
        self.title_input.setText(sku.title)
        self.brand_input.setText(sku.brand)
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
            }
            updated = self._save_command(
                sku.sku_id,
                sku.lock_version,
                fields,
            )
            self._current_sku = updated
            self.status_message.emit(f"{updated.sku_code} 수정 내용을 저장했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _render_media(self) -> None:
        self.filmstrip.blockSignals(True)
        self.filmstrip.clear()
        self.filmstrip.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        for media in self._media:
            thumb_path = self._media_preview_path(media)
            pixmap = load_image_pixmap(thumb_path)
            label = (
                "착샷"
                if media.media_role.value == "STUDIO_VTON"
                else _SHOT_LABELS.get(media.shot_type, media.shot_type.value)
            )
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, media.media_id)
            if not pixmap.isNull():
                item.setIcon(
                    QIcon(pixmap.scaled(
                        64, 64, Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    ))
                )
            self.filmstrip.addItem(item)
            if self._selected_media and media.media_id == self._selected_media.media_id:
                self.filmstrip.setCurrentItem(item)
        self.filmstrip.blockSignals(False)
        if self._media:
            if self.filmstrip.currentItem() is None:
                self.filmstrip.setCurrentRow(0)
                self._selected_media = self._media[0]
            self._show_current_image()
        else:
            self._selected_media = None
            self.image_canvas.clear()

    def _select_media(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None:
            return
        media_id = str(current.data(Qt.ItemDataRole.UserRole))
        self._selected_media = next(
            (media for media in self._media if media.media_id == media_id), None
        )
        self._show_current_image()

    def _show_current_image(self) -> None:
        media = self._selected_media
        if media is None:
            self.image_canvas.clear()
            return
        self.image_canvas.load_path(self._media_preview_path(media))

    def _media_preview_path(self, media: SkuMedia) -> str:
        if media.media_role.value == "STUDIO_VTON":
            return media.studio_path or media.original_path
        if self._preview_mode == "studio" and media.studio_path:
            return media.studio_path
        return media.original_path

    def _cycle_preview_mode(self, *_args: object) -> None:
        modes = ("original", "studio", "vton")
        current_index = modes.index(self._preview_mode)
        self._preview_mode = modes[(current_index + 1) % len(modes)]
        if self._preview_mode == "vton":
            vton_media = next(
                (item for item in self._media if item.media_role.value == "STUDIO_VTON"),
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

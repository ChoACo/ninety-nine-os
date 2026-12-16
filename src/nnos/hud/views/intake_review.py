"""Operator intake form; execution is delegated to the orchestrator command."""

from __future__ import annotations

from pathlib import Path

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    make_page_header,
)
from nnos.hud.widgets.timeline_cut_view import TimelineCutItem, TimelineCutView


class IntakeReviewView(QWidget):
    """Collect intake inputs and emit one structured pipeline command."""

    intake_requested = pyqtSignal(object, arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("상품 입고"))
        form = QFormLayout()
        folder_row = QHBoxLayout()
        self.folder_input = QLineEdit()
        self.folder_input.setPlaceholderText("촬영 폴더")
        browse = QPushButton("폴더 선택")
        browse.clicked.connect(self._choose_folder)
        folder_row.addWidget(self.folder_input, 1)
        folder_row.addWidget(browse)
        form.addRow("촬영 폴더", folder_row)
        self.cost_input = QSpinBox()
        self.cost_input.setRange(0, 2_147_483_647)
        self.cost_input.setSuffix(" KRW")
        form.addRow("사입 원가", self.cost_input)
        channels = QHBoxLayout()
        self.channel_checks: dict[str, QCheckBox] = {}
        for key, label in (("bunjang", "번개"), ("fruits", "후루츠"), ("band", "밴드")):
            checkbox = QCheckBox(label)
            checkbox.setChecked(True)
            self.channel_checks[key] = checkbox
            channels.addWidget(checkbox)
        form.addRow("대상 채널", channels)
        self.enable_vton = QCheckBox("☐ 선택형 CatVTON 모델 착샷 생성")
        self.enable_vton.setChecked(False)
        self.enable_vton.setVisible(False)
        form.addRow("선택 옵션", self.enable_vton)
        root.addLayout(form)
        self.timeline_cut_view = TimelineCutView(self)
        root.addWidget(self.timeline_cut_view)
        root.addStretch(1)
        self.run_button = QPushButton("사입 파이프라인 실행")
        self.run_button.clicked.connect(self._emit_intake)
        root.addWidget(self.run_button)
        self.status_label = QLabel("")
        root.addWidget(self.status_label)

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "촬영 폴더 선택")
        if folder:
            self.folder_input.setText(folder)

    def _emit_intake(self) -> None:
        channels = tuple(
            key for key, checkbox in self.channel_checks.items() if checkbox.isChecked()
        )
        payload: dict[str, object] = {
            "photo_directory": Path(self.folder_input.text()).expanduser(),
            "sourcing_cost_krw": self.cost_input.value(),
            "target_channels": channels,
            "enable_vton": self.enable_vton.isChecked(),
        }
        groups = self.timeline_cut_view.current_groups()
        if groups:
            payload["manual_photo_groups"] = groups
        self.intake_requested.emit(payload)

    def set_timeline_items(self, items: list[TimelineCutItem]) -> None:
        self.timeline_cut_view.set_items(items)

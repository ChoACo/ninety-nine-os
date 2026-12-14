"""PR-75: Manual sale confirmation dialog with platform selector & Bunjang auto-hide."""

from __future__ import annotations

from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

SALE_PLATFORM_OPTIONS: tuple[tuple[str, str], ...] = (
    ("🥕 당근마켓", "KARROT"),
    ("⚡ 번개장터", "BUNJANG"),
    ("🟢 네이버밴드", "BAND"),
    ("💬 직거래 · 기타", "DIRECT_CHAT"),
)


class ManualSaleConfirmDialog(QDialog):
    """Collect sold platform, final realized price, and Bunjang auto-hide flag."""

    def __init__(
        self,
        parent: QWidget | None = None,
        *,
        default_price_krw: int = 10_000,
        subtitle: str = "",
        default_channel: str = "KARROT",
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self.setWindowTitle("판매 확정 · 플랫폼 및 실거래가 기록")
        self.setMinimumWidth(360)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)

        if subtitle:
            note = QLabel(subtitle)
            note.setWordWrap(True)
            note.setStyleSheet("color: #cbd5e1; font-size: 12px;")
            layout.addWidget(note)

        form = QFormLayout()
        form.setSpacing(8)

        self.platform_combo = QComboBox()
        for label, code in SALE_PLATFORM_OPTIONS:
            self.platform_combo.addItem(label, code)
        idx = self.platform_combo.findData(str(default_channel or "KARROT").upper())
        self.platform_combo.setCurrentIndex(max(0, idx))
        form.addRow("판매 플랫폼", self.platform_combo)

        self.price_spin = QSpinBox()
        self.price_spin.setRange(1, 100_000_000)
        self.price_spin.setSingleStep(1_000)
        self.price_spin.setSuffix("원")
        self.price_spin.setValue(max(1, int(default_price_krw)))
        form.addRow("최종 실거래가", self.price_spin)

        layout.addLayout(form)

        self.hide_bunjang_checkbox = QCheckBox("번개장터 상품 자동 숨김 처리 (이중판매 방지)")
        self.hide_bunjang_checkbox.setChecked(self.selected_channel != "BUNJANG")
        self.platform_combo.currentIndexChanged.connect(self._on_platform_changed)
        layout.addWidget(self.hide_bunjang_checkbox)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_platform_changed(self) -> None:
        self.hide_bunjang_checkbox.setChecked(self.selected_channel != "BUNJANG")

    @property
    def selected_channel(self) -> str:
        return str(self.platform_combo.currentData() or "KARROT")

    @property
    def selected_price_krw(self) -> int:
        return int(self.price_spin.value())

    @property
    def should_hide_bunjang(self) -> bool:
        return bool(self.hide_bunjang_checkbox.isChecked())


__all__ = ["ManualSaleConfirmDialog", "SALE_PLATFORM_OPTIONS"]

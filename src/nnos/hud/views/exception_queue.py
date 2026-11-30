"""Exception-only queue with explicit, command-routed recovery actions."""

from __future__ import annotations

from PyQt6.QtCore import pyqtSignal
from PyQt6.QtWidgets import (
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.viewmodels.mission_control_vm import ExceptionItem


class ExceptionQueueView(QWidget):
    """Present reconciliation evidence and emit explicit operator commands."""

    action_requested = pyqtSignal(str, str, object, arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QHBoxLayout(self)
        root.setContentsMargins(24, 22, 24, 22)
        self.list_widget = QListWidget()
        self.list_widget.setMinimumWidth(340)
        root.addWidget(self.list_widget, 1)
        detail = QVBoxLayout()
        self.detail_title = QLabel("예외 항목 선택")
        self.detail_title.setStyleSheet("font-size: 17px; font-weight: 600;")
        detail.addWidget(self.detail_title)
        self.evidence = QPlainTextEdit()
        self.evidence.setReadOnly(True)
        detail.addWidget(self.evidence, 1)
        price_row = QHBoxLayout()
        price_row.addWidget(QLabel("확정가 (KRW)"))
        self.price_input = QSpinBox()
        self.price_input.setRange(0, 2_147_483_647)
        price_row.addWidget(self.price_input)
        detail.addLayout(price_row)
        actions = QHBoxLayout()
        self.mark_sold_button = QPushButton("수동 품절 확정")
        self.confirm_bid_button = QPushButton("낙찰가 직접 확정(KRW)")
        self.retry_button = QPushButton("재시도 큐 복구")
        actions.addWidget(self.mark_sold_button)
        actions.addWidget(self.confirm_bid_button)
        actions.addWidget(self.retry_button)
        detail.addLayout(actions)
        root.addLayout(detail, 2)

        self._entries: dict[str, ExceptionItem] = {}
        self.list_widget.currentItemChanged.connect(self._selection_changed)
        self.mark_sold_button.clicked.connect(
            lambda: self._emit_action("confirm_sold", self._selected_id(), None)
        )
        self.confirm_bid_button.clicked.connect(
            lambda: self._emit_action(
                "confirm_bid", self._selected_id(), self.price_input.value()
            )
        )
        self.retry_button.clicked.connect(
            lambda: self._emit_action("requeue", self._selected_id(), None)
        )
        self._set_actions_enabled(False)

    def bind(self, entries: tuple[ExceptionItem, ...]) -> None:
        """Replace the visible exception set without retaining stale selection."""
        self._entries = {entry.item_id: entry for entry in entries}
        self.list_widget.clear()
        for entry in entries:
            item = QListWidgetItem(entry.title)
            item.setData(256, entry.item_id)
            self.list_widget.addItem(item)
        if not entries:
            self.detail_title.setText("0 exceptions")
            self.evidence.clear()
            self._set_actions_enabled(False)

    def _selected_id(self) -> str:
        item = self.list_widget.currentItem()
        return str(item.data(256)) if item is not None else ""

    def _selection_changed(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        del previous
        if current is None:
            return
        entry = self._entries.get(str(current.data(256)))
        if entry is None:
            return
        self.detail_title.setText(entry.title)
        parts = [entry.evidence]
        if entry.error_reason:
            parts.append(f"ERROR\n{entry.error_reason}")
        if entry.listing_id:
            parts.append(f"LISTING\n{entry.listing_id}")
        if entry.job_id:
            parts.append(f"OUTBOX\n{entry.job_id}")
        self.evidence.setPlainText("\n\n".join(part for part in parts if part))
        self.price_input.setValue(entry.price_krw or 0)
        self._set_actions_enabled(True)
        self.retry_button.setEnabled(entry.job_id is not None)
        self.confirm_bid_button.setEnabled(entry.channel_code == "band")

    def _set_actions_enabled(self, enabled: bool) -> None:
        self.mark_sold_button.setEnabled(enabled)
        self.confirm_bid_button.setEnabled(enabled)
        self.retry_button.setEnabled(enabled)

    def _emit_action(self, action: str, item_id: str, payload: object) -> None:
        if item_id:
            self.action_requested.emit(item_id, action, payload)

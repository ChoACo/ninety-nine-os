"""Exception-only queue with explicit, command-routed recovery actions."""

from __future__ import annotations

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.viewmodels.mission_control_vm import ExceptionItem
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    make_page_header,
    style_metric_value,
)


class ExceptionQueueView(QWidget):
    """Present reconciliation evidence and emit explicit operator commands."""

    action_requested = pyqtSignal(str, str, object, arguments=())

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        root.addWidget(make_page_header("예외 승인함"))
        self.list_panel = QWidget()
        list_panel_layout = QHBoxLayout(self.list_panel)
        list_panel_layout.setContentsMargins(0, 0, 0, 0)
        self.list_widget = QListWidget()
        self.list_widget.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection
        )
        self.list_widget.setMinimumWidth(340)
        list_panel_layout.addWidget(self.list_widget, 1)
        list_actions = QVBoxLayout()
        list_actions.addWidget(QLabel("일괄 정리"))
        self.release_all_button = QPushButton("전체 보류 해제")
        self.release_all_button.setToolTip(
            "예외 승인함의 미등록 확인필요 상품과 PUBLISH 보류를 작업 대기로 되돌립니다."
        )
        self.release_all_button.clicked.connect(self._confirm_release_all)
        self.release_all_button.setEnabled(False)
        list_actions.addWidget(self.release_all_button)
        list_actions.addStretch(1)
        list_actions_widget = QWidget()
        list_actions_widget.setLayout(list_actions)
        list_panel_layout.addWidget(list_actions_widget)
        self.detail_panel = QWidget()
        detail = QVBoxLayout(self.detail_panel)
        self.detail_title = style_metric_value(QLabel("예외 항목 선택"))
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
        self.release_unlisted_button = QPushButton("↩ 미등록 확인 · 출고 보류 해제")
        self.release_unlisted_button.setVisible(False)
        actions.addWidget(self.mark_sold_button)
        actions.addWidget(self.confirm_bid_button)
        actions.addWidget(self.retry_button)
        actions.addWidget(self.release_unlisted_button)
        detail.addLayout(actions)
        self.empty_state = QLabel(
            "✓ 현재 처리할 예외 항목이 없습니다\n모든 채널 동기화가 정상입니다"
        )
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_state.setWordWrap(True)
        self.empty_state.setProperty("role", "emptyState")
        self.empty_state.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.content_panel = QWidget()
        content_layout = QHBoxLayout(self.content_panel)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.addWidget(self.list_panel, 1)
        content_layout.addWidget(self.detail_panel, 2)
        self.pages = QStackedWidget()
        self.pages.addWidget(self.content_panel)
        self.pages.addWidget(self.empty_state)
        root.addWidget(self.pages, 1)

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
        self.release_unlisted_button.clicked.connect(self._confirm_release_unlisted)
        self._set_actions_enabled(False)

    def bind(self, entries: tuple[ExceptionItem, ...]) -> None:
        """Replace the visible exception set without retaining stale selection."""
        self._entries = {entry.item_id: entry for entry in entries}
        self._set_actions_enabled(False)
        self.release_unlisted_button.setVisible(False)
        self.list_widget.clear()
        has_entries = bool(entries)
        self.pages.setCurrentWidget(self.content_panel if has_entries else self.empty_state)
        for entry in entries:
            item = QListWidgetItem(entry.title)
            item.setData(256, entry.item_id)
            self.list_widget.addItem(item)
        if not entries:
            self.detail_title.setText("예외 항목 선택")
            self.evidence.clear()
            self._set_actions_enabled(False)
        self.release_all_button.setEnabled(
            any(
                entry.reconcile_required and entry.kind in {"listing", "outbox"}
                for entry in entries
            )
        )

    def _selected_id(self) -> str:
        item = self.list_widget.currentItem()
        return str(item.data(256)) if item is not None else ""

    def _selection_changed(
        self, current: QListWidgetItem | None, previous: QListWidgetItem | None
    ) -> None:
        del previous
        if current is None:
            self._set_actions_enabled(False)
            self.release_unlisted_button.setVisible(False)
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
        self.retry_button.setEnabled(
            entry.job_id is not None and not entry.reconcile_required
        )
        self.confirm_bid_button.setEnabled(entry.channel_code == "band")
        self.release_unlisted_button.setVisible(
            entry.reconcile_required
            and entry.channel_code is not None
        )
        self.release_unlisted_button.setEnabled(
            entry.reconcile_required
            and entry.channel_code is not None
        )

    def _set_actions_enabled(self, enabled: bool) -> None:
        self.mark_sold_button.setEnabled(enabled)
        self.confirm_bid_button.setEnabled(enabled)
        self.retry_button.setEnabled(enabled)
        self.release_unlisted_button.setEnabled(enabled)

    def _confirm_release_unlisted(self) -> None:
        item_id = self._selected_id()
        entry = self._entries.get(item_id)
        if entry is None or not entry.reconcile_required or not entry.channel_code:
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
        if answer == QMessageBox.StandardButton.Yes:
            self._emit_action("release_unlisted", item_id, None)

    def _confirm_release_all(self) -> None:
        count = sum(
            entry.reconcile_required and entry.kind in {"listing", "outbox"}
            for entry in self._entries.values()
        )
        if not count:
            return
        answer = QMessageBox.question(
            self,
            "전체 보류 해제",
            (
                f"미등록 확인필요 상품/PUBLISH 보류 {count}건을 모두 "
                "작업 대기로 되돌립니다. 진행하시겠습니까?"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self.action_requested.emit("__all_publish_holds__", "release_all_unlisted", None)

    def _emit_action(self, action: str, item_id: str, payload: object) -> None:
        if item_id:
            self.action_requested.emit(item_id, action, payload)

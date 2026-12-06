"""Operator-approved pricing and search-exposure optimization workspace."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import cast

from PyQt6.QtCore import Qt, QThread, pyqtSignal, pyqtSlot
from PyQt6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository
from nnos.ledger.optimization_repo import (
    OptimizationProposal,
    OptimizationProposalRepository,
)
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository

Operation = Callable[[], object]
ResultHandler = Callable[[object], None]

_STATUS_FILTERS: tuple[tuple[str, str | None], ...] = (
    ("대기중", "PENDING"),
    ("승인됨", "APPROVED"),
    ("반영완료", "APPLIED"),
    ("반려됨", "REJECTED"),
    ("전체", None),
)
_DIAGNOSIS_LABELS = {
    "PRICE_RESISTANCE": "가격 저항선",
    "LOW_EXPOSURE": "노출 부족",
    "LOW_CONVERSION": "매력도 보강",
    "SEASON_READY": "제철 가격 관리",
}
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}
_SEASON_LABELS = {
    "PEAK": "제철",
    "SHOULDER": "환절기",
    "OFF_SEASON": "역시즌",
}
_STATUS_LABELS = {
    "PENDING": "대기중",
    "APPROVED": "승인됨",
    "APPLIED": "반영완료",
    "REJECTED": "반려됨",
}


class _OptimizationTask(QThread):
    completed = pyqtSignal(bool, object, arguments=())

    def __init__(self, operation: Operation, parent: QWidget) -> None:
        super().__init__(parent)
        self._operation = operation

    def run(self) -> None:
        try:
            result = self._operation()
        except Exception as exc:
            self.completed.emit(False, f"{type(exc).__name__}: {exc}")
        else:
            self.completed.emit(True, result)


class OptimizationCenter(QWidget):
    """Review, edit, approve, reject, and verify optimized Bunjang proposals."""

    status_message = pyqtSignal(str, arguments=())
    pending_count_changed = pyqtSignal(int, arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        parent: QWidget | None = None,
        *,
        diagnose_command: Callable[[], object] | None = None,
        forced_diagnose_command: Callable[[], object] | None = None,
        approve_command: Callable[..., object] | None = None,
        reject_command: Callable[..., object] | None = None,
        apply_approved_command: Callable[..., object] | None = None,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self.setMinimumHeight(620)
        self._proposals = OptimizationProposalRepository(db)
        self._sale_outcomes = SaleOutcomeRepository(db)
        self._historical_sales = HistoricalSaleRepository(db)
        self._skus = SkuRepository(db)
        self._diagnose_command = diagnose_command
        self._forced_diagnose_command = forced_diagnose_command
        self._approve_command = approve_command
        self._reject_command = reject_command
        self._apply_approved_command = apply_approved_command
        self._entries: dict[str, OptimizationProposal] = {}
        self._active_task: _OptimizationTask | None = None
        self._task_handler: ResultHandler | None = None
        self._price_evidence_dialog: PriceEvidenceDialog | None = None

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        self.learning_summary_label = QLabel()
        self.learning_summary_label.setObjectName("salesLearningSummary")
        self.learning_summary_label.setWordWrap(True)
        self.learning_summary_label.setStyleSheet(
            "QLabel#salesLearningSummary { color: #9a9aa2; font-size: 11px; "
            "padding-left: 2px; }"
        )
        root.addWidget(self.learning_summary_label)
        toolbar = QHBoxLayout()
        self.diagnose_button = QPushButton("🔍 전체 상품 진단 실행")
        self.diagnose_button.clicked.connect(self.run_diagnosis)
        toolbar.addWidget(self.diagnose_button)
        self.force_diagnose_button = QPushButton("⚡ 강제 진단 (수정일 무시)")
        self.force_diagnose_button.clicked.connect(self.run_forced_diagnosis)
        toolbar.addWidget(self.force_diagnose_button)
        toolbar.addWidget(QLabel("상태"))
        self.status_filter = QComboBox()
        for label, status in _STATUS_FILTERS:
            self.status_filter.addItem(label, status)
        self.status_filter.currentIndexChanged.connect(self.refresh)
        toolbar.addWidget(self.status_filter)
        self.apply_approved_button = QPushButton("🚀 승인 건 번개 일괄 반영")
        self.apply_approved_button.clicked.connect(self.apply_approved)
        toolbar.addWidget(self.apply_approved_button)
        toolbar.addStretch(1)
        root.addLayout(toolbar)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        self.proposal_list = QListWidget()
        self.proposal_list.setMinimumWidth(360)
        self.proposal_list.currentItemChanged.connect(self._select_proposal)
        splitter.addWidget(self.proposal_list)

        panel = QFrame()
        panel.setObjectName("card")
        detail = QVBoxLayout(panel)
        detail.setContentsMargins(14, 12, 14, 12)
        self.detail_title = QLabel("제안을 선택하세요")
        self.detail_title.setStyleSheet("font-size: 16px; font-weight: 600;")
        detail.addWidget(self.detail_title)
        self.reason_label = QLabel("진단 사유가 여기에 표시됩니다.")
        self.reason_label.setWordWrap(True)
        self.reason_label.setStyleSheet("color: #b0b0b8; padding: 4px;")
        detail.addWidget(self.reason_label)
        self.metrics_label = QLabel("")
        self.metrics_label.setWordWrap(True)
        detail.addWidget(self.metrics_label)
        self.comparison_label = QLabel("")
        self.comparison_label.setWordWrap(True)
        self.comparison_label.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse
        )
        self.comparison_label.setStyleSheet(
            "background: #202024; border-radius: 6px; padding: 8px;"
        )
        detail.addWidget(self.comparison_label)
        self.price_evidence_button = QPushButton("📊 가격 산정 근거")
        self.price_evidence_button.setObjectName("priceEvidenceButton")
        self.price_evidence_button.clicked.connect(self.show_price_evidence)
        self.price_evidence_button.setEnabled(False)
        detail.addWidget(self.price_evidence_button)

        form = QFormLayout()
        self.price_input = QSpinBox()
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        form.addRow("제안 가격", self.price_input)
        self.title_input = QLineEdit()
        form.addRow("제목", self.title_input)
        self.tags_input = QLineEdit()
        self.tags_input.setPlaceholderText("검색 태그를 쉼표로 구분")
        form.addRow("태그", self.tags_input)
        self.description_input = QTextEdit()
        self.description_input.setMaximumHeight(150)
        form.addRow("본문", self.description_input)
        detail.addLayout(form, 1)

        actions = QHBoxLayout()
        self.approve_button = QPushButton("✅ 원클릭 승인")
        self.approve_button.clicked.connect(self.approve_selected)
        actions.addWidget(self.approve_button)
        self.apply_now_button = QPushButton("🚀 승인 후 즉시 번개 반영")
        self.apply_now_button.clicked.connect(self.apply_selected_now)
        actions.addWidget(self.apply_now_button)
        self.reject_button = QPushButton("❌ 반려")
        self.reject_button.clicked.connect(self.reject_selected)
        actions.addWidget(self.reject_button)
        detail.addLayout(actions)
        splitter.addWidget(panel)
        splitter.setStretchFactor(0, 4)
        splitter.setStretchFactor(1, 6)
        root.addWidget(splitter, 1)

        self.refresh()

    def refresh_pending_count(self) -> None:
        self.pending_count_changed.emit(self._proposals.pending_count())

    def _refresh_learning_summary(self) -> None:
        metrics = self._sale_outcomes.summary_metrics()
        historical_metrics = self._historical_sales.summary_metrics()
        os_count = int(metrics["total_count"])
        historical_count = int(historical_metrics["total_count"])
        total_count = os_count + historical_count
        if total_count <= 0:
            self.learning_summary_label.setText(
                "📊 판매 학습 누적 0건 (OS 0건 · 과거 이력 0건) · "
                "실거래가를 기록하면 자체학습이 시작됩니다."
            )
            return
        average_days = float(metrics["average_days_to_sell"])
        realization = float(metrics["average_realization_ratio"])
        details = f"OS {os_count}건 · 과거 이력 {historical_count}건"
        historical_average = float(historical_metrics["average_sold_price_krw"])
        historical_price = (
            f" · 과거 평균 실거래가 {historical_average:,.0f}원"
            if historical_count
            else ""
        )
        os_details = (
            f" · OS 평균 판매소요일 {average_days:.1f}일 · "
            f"OS 평균 실현율 {realization * 100:.0f}%"
            if os_count
            else ""
        )
        self.learning_summary_label.setText(
            f"📊 판매 학습 누적 {total_count}건 ({details})"
            f"{historical_price}{os_details}"
        )

    @property
    def optimization_pending_count(self) -> int:
        return self._proposals.pending_count()

    def refresh(self, *_args: object) -> None:
        self._refresh_learning_summary()
        status = self.status_filter.currentData()
        entries = self._proposals.list_proposals(
            cast(str | None, status)
        )
        self._entries = {entry.proposal_id: entry for entry in entries}
        self.proposal_list.clear()
        for entry in entries:
            current = entry.current_payload
            proposed = entry.proposed_payload
            metrics = current.get("metrics", {})
            metrics = metrics if isinstance(metrics, Mapping) else {}
            title = str(current.get("title") or entry.sku_id)
            days = metrics.get("age_days", "?")
            views = metrics.get("views", "?")
            likes = metrics.get("likes")
            likes_text = str(likes) if isinstance(likes, int) else "미제공"
            old_price = _non_negative_int(current.get("base_list_price_krw"))
            new_price = _non_negative_int(proposed.get("base_list_price_krw"))
            price_text = (
                f" · {old_price:,}원 → {new_price:,}원"
                if old_price is not None
                and new_price is not None
                and old_price != new_price
                else ""
            )
            label = _DIAGNOSIS_LABELS.get(entry.diagnosis_code, entry.diagnosis_code)
            item = QListWidgetItem(
                f"{title}\n{label} · {_STATUS_LABELS[entry.status]}\n"
                f"등록 {days}일 · 조회 {views} · 찜 {likes_text}{price_text}"
            )
            item.setData(Qt.ItemDataRole.UserRole, entry.proposal_id)
            self.proposal_list.addItem(item)
        if not entries:
            self._clear_detail()
        elif self.proposal_list.currentRow() < 0:
            self.proposal_list.setCurrentRow(0)
        self.refresh_pending_count()
        self._set_task_buttons(self._active_task is None)

    @pyqtSlot()
    def run_diagnosis(self) -> None:
        command = self._diagnose_command
        if command is None:
            self.status_message.emit("가격·노출 진단 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "전체 번개 상품 진단 중...",
            command,
            self._finish_diagnosis,
        )

    @pyqtSlot()
    def run_forced_diagnosis(self) -> None:
        command = self._forced_diagnose_command
        if command is None:
            self.status_message.emit("강제 가격·노출 진단 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "수정일 쿨다운을 무시하고 전체 번개 상품 강제 진단 중...",
            command,
            self._finish_forced_diagnosis,
        )

    def _finish_forced_diagnosis(self, result: object) -> None:
        count = len(result) if isinstance(result, (list, tuple)) else 0
        self.refresh()
        self.status_message.emit(f"강제 상품 진단 완료 · 신규/갱신 제안 {count}건")

    def _finish_diagnosis(self, result: object) -> None:
        count = len(result) if isinstance(result, (list, tuple)) else 0
        self.refresh()
        self.status_message.emit(f"상품 진단 완료 · 신규/갱신 제안 {count}건")

    def _select_proposal(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        if current is None:
            self._clear_detail()
            return
        proposal_id = str(current.data(Qt.ItemDataRole.UserRole))
        proposal = self._entries.get(proposal_id)
        if proposal is None:
            self._clear_detail()
            return
        sku = self._skus.get_sku(proposal.sku_id)
        sku_evidence = sku.attributes.get("bunjang_price_evidence") if sku else None
        self.price_evidence_button.setEnabled(isinstance(sku_evidence, Mapping))
        current_payload = proposal.current_payload
        proposed = proposal.proposed_payload
        metrics = current_payload.get("metrics", {})
        metrics = metrics if isinstance(metrics, Mapping) else {}
        title = str(current_payload.get("title") or proposal.sku_id)
        tier = _TIER_LABELS.get(
            str(metrics.get("market_tier") or ""), str(metrics.get("market_tier") or "미분류")
        )
        season = _SEASON_LABELS.get(
            str(metrics.get("season_status") or ""), str(metrics.get("season_status") or "미확인")
        )
        self.detail_title.setText(
            f"{title} · {_DIAGNOSIS_LABELS.get(proposal.diagnosis_code, proposal.diagnosis_code)}"
        )
        self.reason_label.setText(proposal.reason_text)
        likes = metrics.get("likes")
        likes_text = f"{likes}회" if isinstance(likes, int) else "미제공"
        self.metrics_label.setText(
            f"{tier} · {season} · 등록 {metrics.get('age_days', '?')}일 · "
            f"조회 {metrics.get('views', '?')}회 · 찜 {likes_text}"
        )
        current_price = current_payload.get("base_list_price_krw")
        proposed_price = proposed.get("base_list_price_krw", current_price)
        current_title = current_payload.get("title", "")
        proposed_title = proposed.get("title", current_title)
        current_description = current_payload.get("description", "")
        proposed_description = proposed.get("description", current_description)
        self.comparison_label.setText(
            "현재 → 제안\n"
            f"가격: {_money(current_price)} → {_money(proposed_price)}\n"
            f"제목: {current_title} → {proposed_title}\n"
            f"태그: {_format_tags(current_payload.get('hashtags'))} → "
            f"{_format_tags(proposed.get('hashtags', current_payload.get('hashtags')))}\n"
            f"본문: {str(current_description)[:100]} → {str(proposed_description)[:120]}"
        )
        self.price_input.setValue(
            _non_negative_int(
                proposed.get(
                    "base_list_price_krw", current_payload.get("base_list_price_krw")
                )
            )
            or 0
        )
        self.title_input.setText(
            str(proposed.get("title", current_payload.get("title", "")) or "")
        )
        self.tags_input.setText(
            _format_tags(proposed.get("hashtags", current_payload.get("hashtags")))
        )
        self.description_input.setPlainText(
            str(proposed.get("description", current_payload.get("description", "")) or "")
        )
        pending = proposal.status == "PENDING" and self._active_task is None
        self.approve_button.setEnabled(pending and self._approve_command is not None)
        self.apply_now_button.setEnabled(pending and self._approve_command is not None)
        self.reject_button.setEnabled(pending and self._reject_command is not None)
        for widget in (
            self.price_input,
            self.title_input,
            self.tags_input,
            self.description_input,
        ):
            widget.setEnabled(pending)

    def _clear_detail(self) -> None:
        self.detail_title.setText("제안을 선택하세요")
        self.reason_label.setText("진단 사유가 여기에 표시됩니다.")
        self.metrics_label.clear()
        self.comparison_label.clear()
        self.price_input.setValue(0)
        self.title_input.clear()
        self.tags_input.clear()
        self.description_input.clear()
        self.price_evidence_button.setEnabled(False)
        for button in (self.approve_button, self.apply_now_button, self.reject_button):
            button.setEnabled(False)

    def show_price_evidence(self) -> None:
        proposal_id = self._selected_proposal_id()
        proposal = self._entries.get(proposal_id)
        if proposal is None:
            return
        sku = self._skus.get_sku(proposal.sku_id)
        evidence = sku.attributes.get("bunjang_price_evidence") if sku else None
        if not isinstance(evidence, Mapping):
            return
        dialog = PriceEvidenceDialog(evidence, self)
        self._price_evidence_dialog = dialog
        dialog.exec()

    def _edited_payload(self) -> dict[str, object]:
        return {
            "base_list_price_krw": self.price_input.value(),
            "title": self.title_input.text().strip(),
            "hashtags": [
                tag.strip().removeprefix("#")
                for tag in self.tags_input.text().split(",")
                if tag.strip()
            ],
            "description": self.description_input.toPlainText(),
        }

    def _selected_proposal_id(self) -> str:
        item = self.proposal_list.currentItem()
        return str(item.data(Qt.ItemDataRole.UserRole)) if item is not None else ""

    def approve_selected(self) -> None:
        self._approve_selected(apply_immediately=False)

    def apply_selected_now(self) -> None:
        self._approve_selected(apply_immediately=True)

    def _approve_selected(self, *, apply_immediately: bool) -> None:
        command = self._approve_command
        proposal_id = self._selected_proposal_id()
        if command is None or not proposal_id:
            return
        payload = self._edited_payload()
        self._start_task(
            "제안 원장 저장 및 번개 반영 중..." if apply_immediately else "제안 승인 저장 중...",
            lambda: command(
                proposal_id,
                payload,
                apply_immediately=apply_immediately,
            ),
            lambda result: self._finish_approval(result, apply_immediately),
        )

    def _finish_approval(self, result: object, apply_immediately: bool) -> None:
        self.refresh()
        if apply_immediately and isinstance(result, Mapping) and result.get("applied") is True:
            self.status_message.emit("제안 승인 및 번개 반영을 완료했습니다.")
        elif apply_immediately:
            detail = result.get("apply_result") if isinstance(result, Mapping) else None
            self.status_message.emit(f"제안은 승인됐지만 번개 반영이 완료되지 않았습니다: {detail}")
        else:
            self.status_message.emit("제안을 승인하고 원장에 저장했습니다.")

    def reject_selected(self) -> None:
        command = self._reject_command
        proposal_id = self._selected_proposal_id()
        if command is None or not proposal_id:
            return
        try:
            command(proposal_id, "작업실에서 운영자 반려")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        self.refresh()
        self.status_message.emit(
            "제안을 반려했습니다 · 동일 진단은 14일간 재제안하지 않습니다."
        )

    def apply_approved(self) -> None:
        command = self._apply_approved_command
        if command is None:
            self.status_message.emit("번개 수정 반영 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "승인한 번개 수정 반영 중...",
            command,
            self._finish_batch_apply,
        )

    def _finish_batch_apply(self, result: object) -> None:
        self.refresh()
        if isinstance(result, Mapping):
            self.status_message.emit(
                "승인 제안 반영 완료 · "
                f"적용 {result.get('applied_count', 0)}건 · "
                f"확인 필요 {result.get('failed_count', 0)}건 · "
                f"건너뜀 {result.get('skipped_count', 0)}건"
            )

    def _start_task(
        self,
        label: str,
        operation: Operation,
        handler: ResultHandler,
    ) -> None:
        if self._active_task is not None:
            return
        self.status_message.emit(label)
        self._set_task_buttons(False)
        task = _OptimizationTask(operation, self)
        self._active_task = task
        self._task_handler = handler
        task.completed.connect(self._finish_task)
        task.finished.connect(task.deleteLater)
        task.start()

    @pyqtSlot(bool, object)
    def _finish_task(self, succeeded: bool, result: object) -> None:
        task = self._active_task
        self._active_task = None
        self._set_task_buttons(True)
        if task is not None:
            task.deleteLater()
        handler = self._task_handler
        self._task_handler = None
        if not succeeded:
            self.status_message.emit(str(result))
            return
        if handler is not None:
            try:
                handler(result)
            except Exception as exc:
                self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _set_task_buttons(self, enabled: bool) -> None:
        self.diagnose_button.setEnabled(enabled and self._diagnose_command is not None)
        self.force_diagnose_button.setEnabled(
            enabled and self._forced_diagnose_command is not None
        )
        self.apply_approved_button.setEnabled(
            enabled and self._apply_approved_command is not None
        )
        if not enabled:
            self.approve_button.setEnabled(False)
            self.apply_now_button.setEnabled(False)
            self.reject_button.setEnabled(False)


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _money(value: object) -> str:
    amount = _non_negative_int(value)
    return f"{amount:,}원" if amount is not None else "-"


def _format_tags(value: object) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item) for item in value)
    return ""


__all__ = ["OptimizationCenter"]

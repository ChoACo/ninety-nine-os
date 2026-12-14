"""Bunjang bulk-registration queue monitor and 2-day fast reconciliation view."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku
from nnos.domain.enums import SkuState
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    apply_unified_table_style,
    make_page_header,
    set_button_variant,
    style_caption,
    style_progress_bar,
    style_surface_card,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)


class _QueueTask(QThread):
    progress = pyqtSignal(int, int, str)
    completed = pyqtSignal(bool, object)

    def __init__(
        self,
        operation: Callable[[Callable[[int, int, str], None]], object],
        parent: QWidget,
        *,
        session_coordinator: ChannelSessionCoordinator | None = None,
        channel_scope: str | None = "bunjang",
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


class BunjangQueueView(QWidget):
    """Dedicated panel showing SKUs waiting in Bunjang's registration queue."""

    status_message = pyqtSignal(str, arguments=())
    skus_changed = pyqtSignal(object, arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: object | None = None,
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._runtime = runtime
        self._repo = SkuRepository(db)
        self._task: _QueueTask | None = None
        self._queued_skus: list[Sku] = []
        self._live_rows: list[dict[str, Any]] = []
        self._build_ui()
        if not defer_initial_load:
            self.refresh()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)

        header = make_page_header(
            "⏳ 번장 등록 대기열",
            "번개장터 프로상점 실제 등록 대기 목록 직접 연동 · 원장 자동 승계",
        )
        root.addWidget(header)

        toolbar_card = QFrame()
        toolbar_card.setObjectName("card")
        style_surface_card(toolbar_card, "toolbarCard")
        bar = QHBoxLayout(toolbar_card)
        bar.setContentsMargins(12, 8, 12, 8)
        bar.setSpacing(8)

        self.quota_label = QLabel("번장 실제 대기열: 동기화 전 (원장 연동 대기 0벌)")
        self.quota_label.setStyleSheet("font-weight: 600; font-size: 12px;")
        bar.addWidget(self.quota_label, 1)

        self.refresh_button = QPushButton("🔄 장부 새로고침")
        set_button_variant(self.refresh_button, "subtle")
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        bar.addWidget(self.refresh_button)

        self.sync_queue_button = QPushButton("🔍 번장 실제 대기열 동기화")
        self.sync_queue_button.setToolTip(
            "프로상점 등록 대기 목록을 먼저 확인하고, 즉시 등록된 상품은 "
            "최근 2일 기간 필터로 빠르게 대조해 판매중으로 전환합니다."
        )
        set_button_variant(self.sync_queue_button, "primary")
        self.sync_queue_button.clicked.connect(self._sync_queue)
        bar.addWidget(self.sync_queue_button)
        root.addWidget(toolbar_card)

        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(
            [
                "SKU 코드",
                "상품명",
                "브랜드 · 카테고리",
                "번장 가격",
                "원장 연동 상태",
                "등록 예정일",
            ]
        )
        apply_unified_table_style(self.table)
        h_header = self.table.horizontalHeader()
        if h_header is not None:
            h_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            h_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            h_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            h_header.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            h_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            h_header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        root.addWidget(self.table, 1)

        prog_row = QHBoxLayout()
        prog_row.setContentsMargins(0, 0, 0, 0)
        prog_row.setSpacing(10)
        self.progress_label = style_caption(QLabel("대기 중"))
        self.progress_label.setMinimumWidth(240)
        prog_row.addWidget(self.progress_label, 1)
        self.progress_bar = style_progress_bar(QProgressBar(), min_width=240)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        prog_row.addWidget(self.progress_bar)
        root.addLayout(prog_row)

    def refresh(self, *_args: object) -> None:
        """Reload locally queued Bunjang SKUs from the SQLite ledger."""
        queued: list[Sku] = []
        for state in SkuState:
            if state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            for sku in self._repo.list_by_state(state):
                status = str(sku.attributes.get("bunjang_queue_status") or "").upper()
                if status == "QUEUED":
                    queued.append(sku)
        queued.sort(
            key=lambda item: str(item.attributes.get("bunjang_queued_at") or ""),
            reverse=True,
        )
        self._queued_skus = queued
        if self._live_rows:
            self._render_live_rows(self._live_rows)
            return
        self.table.setRowCount(len(queued))
        for row, sku in enumerate(queued):
            queued_at = str(sku.attributes.get("bunjang_queued_at") or "-")[:19].replace("T", " ")
            cells = (
                sku.sku_code,
                sku.title or sku.sku_code,
                sku.brand or "-",
                f"{sku.base_list_price_krw:,}원",
                "✅ 원장 연동 · 등록 대기",
                queued_at,
            )
            for col, text in enumerate(cells):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if col == 3:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row, col, item)
        self.quota_label.setText(
            f"번장 실제 대기열: 동기화 전 (원장 연동 대기 {len(queued):,}벌)"
        )

    def _render_live_rows(self, rows: list[dict[str, Any]]) -> None:
        """Render live Bunjang Proshop queue rows directly with ledger link status."""
        self.table.setRowCount(len(rows))
        for row_idx, row in enumerate(rows):
            is_linked = str(row.get("match_status") or "").upper() == "LINKED"
            price_val = row.get("price_krw")
            price_text = f"{int(price_val):,}원" if price_val is not None else "-"
            status_text = (
                "✅ 원장 연동 · 등록 대기" if is_linked else "⚠️ 번장 단독 (미연동)"
            )
            cells = (
                str(row.get("sku_code") or "미연동"),
                str(row.get("title") or "-"),
                str(row.get("brand") or row.get("category") or "-"),
                price_text,
                status_text,
                str(row.get("scheduled_date") or "-"),
            )
            for col, cell_text in enumerate(cells):
                item = QTableWidgetItem(cell_text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if col == 3:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.table.setItem(row_idx, col, item)

    def _on_refresh_clicked(self, *_args: object) -> None:
        self.refresh()
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"목록 새로고침 완료 · 대기 {len(self._queued_skus):,}벌 ({ts})"
        self.progress_label.setText(msg)
        self.status_message.emit(msg)

    def _set_busy(self, busy: bool, title: str = "") -> None:
        for btn in (self.refresh_button, self.sync_queue_button):
            btn.setEnabled(not busy)
        self.progress_bar.setVisible(busy)
        if busy:
            apply_progress_state(
                self.progress_bar,
                0,
                0,
                title or "작업 진행 중",
                status_label=self.progress_label,
                indeterminate=True,
            )
        else:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)

    def _start_task(
        self,
        title: str,
        operation: Callable[[Callable[[int, int, str], None]], object],
    ) -> None:
        if self._task is not None:
            self.status_message.emit("이미 번장 대기열 작업이 진행 중입니다.")
            return
        self._set_busy(True, title)
        task = _QueueTask(
            operation,
            self,
            session_coordinator=getattr(self._runtime, "session_coordinator", None),
            channel_scope="bunjang",
        )
        task.progress.connect(self._on_progress)
        task.completed.connect(self._on_completed)
        task.finished.connect(self._on_finished)
        self._task = task
        task.start()

    def _on_progress(self, current: int, total: int, label: str) -> None:
        apply_progress_state(
            self.progress_bar,
            current,
            total,
            label,
            status_label=self.progress_label,
        )

    def _on_completed(self, succeeded: bool, result: object) -> None:
        if not succeeded:
            msg = f"작업 실패: {result}"
            self.progress_label.setText(msg)
            self.status_message.emit(msg)
            if self.isVisible():
                QMessageBox.warning(self, "번장 대기열 오류", msg)
            return
        self.refresh()
        if isinstance(result, Mapping):
            if "roles" in result:
                roles = result["roles"]
                summary = f"번장 역할별 멀티탭 예열 완료 · {len(roles)}개 탭 준비"
            else:
                promoted = int(result.get("promoted_count", 0) or 0)
                still_queued = int(result.get("still_queued_count", 0) or 0)
                raw_live = result.get("live_queue_rows")
                if isinstance(raw_live, list):
                    self._live_rows = [dict(r) for r in raw_live if isinstance(r, Mapping)]
                    self._render_live_rows(self._live_rows)
                live_count = int(
                    result.get("live_queue_count", len(self._live_rows)) or 0
                )
                snap: Mapping[str, Any] = (
                    result.get("queue_snapshot", {})
                    if isinstance(result.get("queue_snapshot"), Mapping)
                    else {}
                )
                total_sched = snap.get("total_scheduled")
                display_live = int(total_sched) if total_sched is not None else live_count
                today_done = snap.get("today_completed")
                today_lim = snap.get("today_limit")
                month_done = snap.get("month_completed")
                month_lim = snap.get("month_limit")
                quota_parts = [
                    f"번장 실제 대기열 {display_live:,}벌",
                    f"원장 연동 {still_queued:,}벌",
                    f"신규 노출 {promoted:,}벌",
                ]
                if today_done is not None and today_lim is not None:
                    quota_parts.append(f"오늘 {today_done}/{today_lim}")
                if month_done is not None and month_lim is not None:
                    quota_parts.append(f"이번달 {month_done}/{month_lim}")
                self.quota_label.setText(" · ".join(quota_parts))
                summary = "번장 실제 대기열 동기화 완료 · " + " · ".join(quota_parts)
                changed = tuple(
                    dict.fromkeys(
                        (
                            *tuple(result.get("promoted_sku_ids", ())),
                            *tuple(result.get("adopted_sku_ids", ())),
                        )
                    )
                )
                if changed:
                    self.skus_changed.emit(changed)
        else:
            summary = f"완료: {result}"
        self.progress_label.setText(summary)
        self.status_message.emit(summary)

    def _on_finished(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.deleteLater()
        self._set_busy(False)

    def _sync_queue(self) -> None:
        cmd = getattr(self._runtime, "sync_bunjang_registration_queue", None)
        if not callable(cmd):
            self.status_message.emit("번장 등록 대기열 대조 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번장 등록 대기열 · 최근 2일 대조 중…",
            lambda report: cmd(lookback_days=2, progress_callback=report),
        )

    def _warm_role_tabs(self) -> None:
        cmd = getattr(self._runtime, "warm_bunjang_role_tabs", None)
        if not callable(cmd):
            self.status_message.emit("번장 멀티탭 예열 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "번장 역할별 멀티탭 예열 중…",
            lambda report: {"roles": cmd(progress_callback=report)},
        )

    def has_running_task(self) -> bool:
        return self._task is not None


__all__ = ["BunjangQueueView"]

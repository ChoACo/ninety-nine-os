"""Naver Band reservation & rotation workflow mixin for CashflowLiquidationView."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import datetime

from PyQt6.QtCore import QSize, Qt, QTime
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTableWidgetItem,
    QWidget,
)

from nnos.hud.thumbnail_cache import thumbnail_icon_cache
from nnos.hud.widgets.design_system import (
    set_button_variant,
    style_caption,
    style_surface_card,
)
from nnos.services.cashflow_service import (
    CashflowCandidate,
    CashflowPolicy,
)

ProgressReport = Callable[[int, int, str], None]
ProgressOperation = Callable[[ProgressReport], object]
ResultHandler = Callable[[object], None]

_PRESETS: tuple[tuple[str, str], ...] = (
    ("ALL_EXISTING", "전체 기존재고"),
    ("TOP20", "상위 20"),
    ("WINTER", "겨울 · 패딩"),
    ("HIGH_MAIN", "고가 · 주류"),
    ("LOW_BUNDLE", "저가 묶음"),
)
_COL_CHECK = 0
_COL_SKU = 1
_COL_TITLE = 2
_COL_BRAND = 3
_COL_SIZE = 4
_COL_TIER = 5
_COL_COST = 6
_COL_WEIGHT_COST = 7
_COL_CURRENT = 8
_COL_BUNJANG = 9
_COL_FLOOR = 10
_COL_PROFIT = 11
_COL_LIQUIDITY = 12
_COL_RATIONALE = 13
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}


def _parse_krw(text: str) -> int | None:
    cleaned = text.replace(",", "").replace("원", "").replace("₩", "").strip()
    if not cleaned:
        return None
    try:
        return int(cleaned)
    except ValueError:
        return None


def _fmt_krw(value: int) -> str:
    return f"{int(value):,}"



class CashflowBandMixin:
    def take_band_reservation_tab(self) -> QWidget:
        """Move Band reservation and rotation controls to the Band workspace."""
        index = self.sub_tabs.indexOf(self.band_reservation_tab)
        if index < 0:
            raise RuntimeError("밴드 예약 탭이 이미 분리되었습니다.")
        self.sub_tabs.removeTab(index)
        self.band_reservation_tab.setParent(None)
        self.sub_tabs.tabBar().setVisible(self.sub_tabs.count() > 1)
        return self.band_reservation_tab


    def _build_band_kpi_row(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(9)
        self.band_kpi_pool, self.band_kpi_pool_value = self._kpi_card("밴드 대상 풀")
        self.band_kpi_batch, self.band_kpi_batch_value = self._kpi_card(
            "이번 회차 예약 예정"
        )
        self.band_kpi_total, self.band_kpi_total_value = self._kpi_card(
            "이번 회차 시작가 합계"
        )
        for card in (self.band_kpi_pool, self.band_kpi_batch, self.band_kpi_total):
            row.addWidget(card, 1)
        return row


    def _build_band_learning_row(self) -> QWidget:
        card = QFrame()
        card.setObjectName("card")
        style_surface_card(card, "toolbarCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(9, 6, 9, 6)
        row.setSpacing(8)
        self.band_match_button = QPushButton(
            "🔴 1순위: 2계정 30일 밴드 판매 감지 (이미지·연관어 매칭)"
        )
        self.band_reconcile_button = self.band_match_button
        self.band_match_button.setFixedHeight(36)
        set_button_variant(self.band_match_button, "danger")
        self.band_match_button.clicked.connect(self._run_band_match_scan)
        row.addWidget(self.band_match_button)
        self.band_learning_button = QPushButton(
            "🧠 밴드 2개월 전체 학습 (판매+미판매 시세 수집)"
        )
        self.band_learning_button.setFixedHeight(36)
        self.band_learning_button.clicked.connect(self._run_band_learning)
        row.addWidget(self.band_learning_button)
        self.band_daily_button = QPushButton(
            "🌙 밴드 판매완료 동기화(내 2계정→번개숨김) + 7일 학습"
        )
        self.band_daily_button.setFixedHeight(36)
        self.band_daily_button.setToolTip(
            "default·slot2 내 게시글만 읽고, OS 판매완료 후 번개장터는 숨김 처리합니다."
        )
        self.band_daily_button.clicked.connect(
            lambda: self.run_band_daily_sync_and_learn(manual=True)
        )
        row.addWidget(self.band_daily_button)
        self.band_daily_badge = style_caption(QLabel("최근 완료: 기록 없음"))
        row.addWidget(self.band_daily_badge)
        row.addStretch(1)
        self._refresh_band_daily_badge()
        for control in (
            self.band_match_button,
            self.band_learning_button,
            self.band_daily_button,
            self.band_daily_badge,
        ):
            control.setHidden(True)
        card.setHidden(True)
        return card


    def _refresh_band_daily_badge(self) -> None:
        value = self._repo.get_band_daily_last_succeeded_at()
        badge = f"최근 완료: {value[:16].replace('T', ' ')}" if value else "최근 완료: 기록 없음"
        self.band_daily_badge.setText(badge)


    def _snap_band_time(self, value: QTime) -> None:
        snapped = QTime(value.hour(), (value.minute() // 10) * 10)
        if snapped != value:
            self.band_time_edit.blockSignals(True)
            self.band_time_edit.setTime(snapped)
            self.band_time_edit.blockSignals(False)


    def _render_band_table(self) -> None:
        eligible = self._band_candidates
        updates_enabled = self.band_table.updatesEnabled()
        signals_blocked = self.band_table.signalsBlocked()
        sorting_enabled = self.band_table.isSortingEnabled()
        self.band_table.blockSignals(True)
        self.band_table.setUpdatesEnabled(False)
        self.band_table.setSortingEnabled(False)
        try:
            self.band_table.setRowCount(len(eligible))
            for row, candidate in enumerate(eligible):
                check = QTableWidgetItem()
                selectable = bool(candidate.band_selectable)
                if selectable:
                    check.setFlags(
                        Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
                    )
                else:
                    check.setFlags(Qt.ItemFlag.NoItemFlags)
                check.setCheckState(
                    Qt.CheckState.Checked
                    if selectable and candidate.sku_id in self._band_selected_ids
                    else Qt.CheckState.Unchecked
                )
                self.band_table.setItem(row, 0, check)
                _bunjang, _band = self._effective_prices(candidate)
                planned_account = candidate.band_planned_account or (
                    "-" if not selectable else "대기"
                )
                values = (
                    candidate.sku_id,
                    candidate.title,
                    candidate.brand,
                    candidate.size,
                    _TIER_LABELS.get(candidate.market_tier, candidate.market_tier),
                    _fmt_krw(candidate.current_price_krw),
                    _fmt_krw(candidate.recommended_band_price_krw or 0),
                    planned_account,
                    candidate.band_rationale or candidate.ai_price_rationale,
                    candidate.band_rotation_status,
                )
                for column, value in enumerate(values, start=1):
                    item = QTableWidgetItem(str(value))
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if column == 2 and candidate.thumbnail_path:
                        item.setIcon(
                            thumbnail_icon_cache().icon(
                                candidate.thumbnail_path, QSize(48, 48)
                            )
                        )
                    if column in {6, 7}:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    elif column == 8:
                        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    if not selectable:
                        item.setForeground(Qt.GlobalColor.gray)
                    self.band_table.setItem(row, column, item)
                self.band_table.setRowHeight(row, 56)
        finally:
            self.band_table.setSortingEnabled(sorting_enabled)
            self.band_table.blockSignals(signals_blocked)
            self.band_table.setUpdatesEnabled(updates_enabled)


    def _set_band_all_checked(self, checked: bool) -> None:
        self.band_table.blockSignals(True)
        try:
            for row in range(self.band_table.rowCount()):
                check = self.band_table.item(row, 0)
                sku = self.band_table.item(row, 1)
                candidate = (
                    self._band_candidate_by_id.get(sku.text())
                    if sku is not None
                    else None
                )
                if check is not None:
                    selected = (
                        checked
                        and candidate is not None
                        and bool(candidate.band_selectable)
                    )
                    check.setCheckState(
                        Qt.CheckState.Checked
                        if selected
                        else Qt.CheckState.Unchecked
                    )
        finally:
            self.band_table.blockSignals(False)
        self._sync_band_selection()


    def _sync_band_selection(self) -> None:
        selected: set[str] = set()
        self.band_table.blockSignals(True)
        try:
            for row in range(self.band_table.rowCount()):
                check = self.band_table.item(row, 0)
                sku = self.band_table.item(row, 1)
                if check is None or sku is None:
                    continue
                candidate = self._band_candidate_by_id.get(sku.text())
                if candidate is None:
                    continue
                if not candidate.band_selectable:
                    check.setCheckState(Qt.CheckState.Unchecked)
                elif check.checkState() == Qt.CheckState.Checked:
                    selected.add(sku.text())
        finally:
            self.band_table.blockSignals(False)
        self._band_selected_ids = selected
        self._update_kpis()


    def _on_band_cell_changed(self, row: int, column: int) -> None:
        if column == 0 and not self._updating_table:
            self._sync_band_selection()


    def selected_band_candidates(self) -> list[CashflowCandidate]:
        result: list[CashflowCandidate] = []
        for candidate in self._band_candidates:
            if (
                candidate.sku_id in self._band_selected_ids
                and candidate.band_eligible
                and candidate.band_selectable
            ):
                bunjang, band = self._effective_prices(candidate)
                result.append(
                    replace(
                        candidate,
                        recommended_bunjang_price_krw=bunjang,
                        recommended_band_price_krw=band,
                    )
                )
        return result


    def _auto_plan_band_batch(self) -> None:
        """One-click autonomous 60-item planner (30 default + 30 slot2)."""
        self._band_auto_plan_requested = True
        if hasattr(self, "band_today_only_checkbox"):
            self.band_today_only_checkbox.blockSignals(True)
            self.band_today_only_checkbox.setChecked(True)
            self.band_today_only_checkbox.blockSignals(False)
        self._refresh_band_candidates()


    def _refresh_band_candidates(self) -> None:
        if self.has_running_task():
            self._band_refresh_after_task = True
            return
        if self._band_load_worker is not None and self._band_load_worker.isRunning():
            self._band_pending_refresh = True
            return
        self.band_refresh_button.setEnabled(False)
        if hasattr(self, "band_auto_plan_button"):
            self.band_auto_plan_button.setEnabled(False)
        if hasattr(self, "band_action_label"):
            self.band_action_label.setText(
                "오늘 60벌 자동 편성 중..."
                if self._band_auto_plan_requested
                else "밴드 대상 갱신 중..."
            )
        self._band_load_generation += 1
        generation = self._band_load_generation
        policy = self.current_policy()
        from nnos.hud.views.cashflow_liquidation_view import _CashflowLoadWorker

        worker = _CashflowLoadWorker(
            generation,
            lambda: self._fetch_band_rotation_pool(policy),
            self,
        )
        worker.completed.connect(self._on_band_pool_loaded)
        worker.finished.connect(worker.deleteLater)
        self._band_load_worker = worker
        worker.start()


    def _fetch_band_rotation_pool(
        self, policy: CashflowPolicy
    ) -> Sequence[CashflowCandidate]:
        lister = getattr(self._runtime, "list_band_rotation_pool", None)
        if callable(lister):
            return lister(policy)
        return self._service.list_band_rotation_pool(policy)


    def _on_subtab_changed(self, index: int) -> None:
        if (
            self.sub_tabs.widget(index) is self.band_reservation_tab
            and not self._band_candidates
        ):
            self._refresh_band_candidates()


    def _on_band_pool_loaded(
        self, generation: int, succeeded: bool, result: object
    ) -> None:
        if generation != self._band_load_generation:
            return
        self._band_load_worker = None
        self.band_refresh_button.setEnabled(True)
        if hasattr(self, "band_auto_plan_button"):
            self.band_auto_plan_button.setEnabled(True)
        was_auto_plan = self._band_auto_plan_requested
        self._band_auto_plan_requested = False
        ts = datetime.now().strftime("%H:%M:%S")
        if succeeded:
            self._set_band_candidates(result)
            selected = self.selected_band_candidates()[:60]
            acc1 = sum(1 for item in selected if item.band_planned_account == "계정1")
            acc2 = sum(1 for item in selected if item.band_planned_account == "계정2")
            if acc1 == 0 and acc2 == 0:
                acc1 = min(30, len(selected))
                acc2 = max(0, len(selected) - 30)
            selectable_total = sum(
                1 for item in self._all_band_candidates if item.band_selectable
            )
            prefix = "오늘 60벌 자동 편성 완료" if was_auto_plan else "밴드 대상 갱신 완료"
            msg = (
                f"{prefix} · 전체 {len(self._all_band_candidates):,}건 · "
                f"예약가능 {selectable_total:,}건 · 오늘 편성 {len(selected):,}건 "
                f"(계정1 {acc1} + 계정2 {acc2}) ({ts})"
            )
            if hasattr(self, "band_action_label"):
                self.band_action_label.setText(msg)
            self.status_message.emit(msg)
        else:
            msg = f"밴드 대상 갱신 실패: {result}"
            if hasattr(self, "band_action_label"):
                self.band_action_label.setText(msg)
            self.status_message.emit(msg)
            self._set_band_candidates([])
        if self._band_pending_refresh:
            self._band_pending_refresh = False
            self._refresh_band_candidates()


    def _set_band_candidates(self, candidates: object) -> None:
        if not isinstance(candidates, Sequence):
            candidates = []
        self._all_band_candidates = [
            item
            for item in candidates
            if isinstance(item, CashflowCandidate) and item.band_eligible
        ]
        self._apply_band_candidate_filter()


    def _apply_band_candidate_filter(self, *_args: object) -> None:
        include_unlisted = (
            self.band_include_unlisted.isChecked()
            if hasattr(self, "band_include_unlisted")
            else True
        )
        today_only = (
            self.band_today_only_checkbox.isChecked()
            if hasattr(self, "band_today_only_checkbox")
            else False
        )
        filtered = [
            item
            for item in self._all_band_candidates
            if include_unlisted or "bunjang" in item.active_channels
        ]
        available = [item for item in filtered if item.band_selectable]
        planned_batch = available[:60]
        self._band_candidates = planned_batch if today_only else filtered
        self._band_candidate_by_id = {
            item.sku_id: item for item in self._band_candidates
        }
        self._band_selected_ids = {item.sku_id for item in planned_batch}
        self._render_band_table()
        self._update_kpis()


    def _band_mode(self) -> str:
        return "SHELL"


    def _band_confirm_summary(
        self, items: Sequence[CashflowCandidate]
    ) -> str:
        batch = list(items[:60])
        band_batch_total = sum(
            int(
                item.recommended_auction_start_krw
                or item.recommended_band_price_krw
                or 0
            )
            for item in batch
        )
        acc1 = sum(1 for item in batch if getattr(item, "band_planned_account", "") == "계정1")
        acc2 = sum(1 for item in batch if getattr(item, "band_planned_account", "") == "계정2")
        if acc1 == 0 and acc2 == 0:
            acc1 = min(30, len(batch))
            acc2 = max(0, len(batch) - 30)
        qtime = self.band_time_edit.time()
        scheduled = qtime.toString("HH:mm")
        from nnos.domain.entities import kst_now
        from nnos.services.cashflow_models import _earliest_band_schedule

        now_kst = kst_now()
        resolved_dt = _earliest_band_schedule(
            now_kst, hour=qtime.hour(), minute=qtime.minute()
        )
        day_tag = (
            "오늘"
            if resolved_dt.date() == now_kst.date()
            else "내일 · 40분 여유 미만 자동 이월"
        )
        scheduled_display = (
            f"{resolved_dt.strftime('%Y-%m-%d')} ({day_tag}) KST "
            f"{resolved_dt.strftime('%H:%M')}"
        )
        return (
            f"선택 {len(items)}건 중 이번 회차 상위 {len(batch)}건을 "
            "네이버밴드에 예약합니다.\n"
            f"계정 배분: 계정1(default) {acc1}건 + "
            f"계정2(slot2) {acc2}건\n"
            f"예약 시각: {scheduled_display} (입력 {scheduled})\n"
            f"이번 회차 밴드 시작가 합계: ₩{band_batch_total:,}\n\n"
            "계속하시겠습니까?"
        )


    def _run_band_only(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        items = self.selected_band_candidates()
        if not items:
            self.status_message.emit("밴드 예약할 상품을 선택해 주세요.")
            return
        batch = items[:60]
        if not self._confirm("밴드 예약 등록", self._band_confirm_summary(items)):
            return
        policy = self.current_policy()
        command = getattr(runtime, "enqueue_band_channeling_reservations", None)
        if not callable(command):
            self.status_message.emit("밴드 예약 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 예약 등록 중...",
            lambda report: command(
                batch,
                mode=self._band_mode(),
                allow_below_floor=policy.allow_below_floor,
                policy=policy,
                progress_callback=report,
            ),
            self._finish_band,
            progress_label="밴드 예약 등록 중...",
            session_context=("band", "default"),
        )


    def _run_band_solo(self) -> None:
        runtime = self._require_runtime()
        if runtime is None:
            return
        selected = self.selected_band_candidates()[:60]
        if not selected:
            self.status_message.emit("밴드 단독 예약할 상품을 선택해 주세요.")
            return
        if not self._confirm(
            "밴드 단독 예약",
            f"번개장터 등록 없이 선택 상품 {len(selected):,}건을 밴드 예약합니다.\n계속할까요?",
        ):
            return
        command = getattr(runtime, "enqueue_band_solo_reservations", None)
        if not callable(command):
            self.status_message.emit("밴드 단독 예약 서비스가 연결되지 않았습니다.")
            return
        ids = [item.sku_id for item in selected]
        self._start_task(
            "밴드 단독 예약 중...",
            lambda report: command(ids, progress_callback=report),
            self._finish_band,
            progress_label="번장 미등록 포함 · 밴드 단독 직행 예약 중...",
            session_context=("band", "default"),
        )


    def _run_band_reconcile(self) -> None:
        # Compatibility slot for older callers; always routes through human review.
        self._run_band_match_scan()


    def _run_band_match_scan(self) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "find_band_sold_match_candidates", None)
        if not callable(command):
            self.status_message.emit("밴드 이미지·연관어 매칭 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 2계정 판매 후보 확인 중...",
            lambda report: command(progress_callback=report),
            self._finish_band_match_scan,
            progress_label="2계정 30일 밴드 판매 감지 · 후보는 확인 후 처리",
        )


    def _run_band_learning(self) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "learn_band_market_history", None)
        if not callable(command):
            self.status_message.emit("밴드 시세 학습 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 60일 판매·미판매 학습 중...",
            lambda report: command(progress_callback=report),
            self._finish_band_learning,
            progress_label="밴드 2개월 전체 학습 · 읽기 전용 수집",
        )


    def run_band_daily_sync_and_learn(self, *, manual: bool) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "run_band_daily_sync_and_learn", None)
        if not callable(command):
            self.status_message.emit("밴드 일일 동기화 서비스가 연결되지 않았습니다.")
            return
        self._start_task(
            "밴드 판매완료 동기화·7일 학습 중...",
            lambda report: command(manual=manual, progress_callback=report),
            self._finish_band_daily_sync,
            progress_label="내 2계정 판매완료 → 번개 숨김 → 최근 7일 학습",
        )


    def _finish_band_daily_sync(self, result: object) -> None:
        self._reload_after_task()
        self._refresh_band_daily_badge()
        if isinstance(result, dict) and result.get("skipped"):
            self.status_label.setText("밴드 회차 완료")
            self.status_message.emit(str(result.get("reason") or "해당 회차를 건너뛰었습니다."))
            return
        sync = result.get("sync", {}) if isinstance(result, dict) else {}
        posts = result.get("posts", []) if isinstance(result, dict) else []
        detected = int(sync.get("band_sold_detected", 0)) if isinstance(sync, dict) else 0
        marked = len(sync.get("os_marked_sold", ())) if isinstance(sync, dict) else 0
        hidden = len(sync.get("bunjang_hidden", ())) if isinstance(sync, dict) else 0
        pending = len(sync.get("pending_review", ())) if isinstance(sync, dict) else 0
        hide_failed = len(sync.get("bunjang_hide_failed", ())) if isinstance(sync, dict) else 0
        sold = sum(bool(getattr(post, "is_sold", False)) for post in posts)
        self.status_label.setText("밴드 일일 동기화 완료")
        self.status_message.emit(
            f"밴드 판매 감지 {detected}건 · OS SOLD {marked}건 · 번개 숨김 {hidden}건 · "
            f"7일 학습 {len(posts)}건(판매 {sold}/미판매 {len(posts) - sold})"
            + (f" · 수동 확인 {pending}건" if pending else "")
            + (f" · 숨김 실패 {hide_failed}건" if hide_failed else "")
        )


    def _finish_band_match_scan(self, result: object) -> None:
        candidates = list(result) if isinstance(result, (list, tuple)) else []
        if not candidates:
            self.status_label.setText("밴드 매칭 완료")
            self.status_message.emit("30일 밴드 게시글에서 매칭 후보를 찾지 못했습니다.")
            return
        self._pending_band_match_candidates = candidates


    def _show_band_match_dialog(self, candidates: Sequence[object]) -> None:
        from nnos.hud.widgets.band_sold_match_dialog import BandSoldMatchDialog

        dialog = BandSoldMatchDialog(
            candidates,
            parent=self,
            confirm_callback=self._confirm_band_sold_candidates,
        )
        dialog.exec()


    def _confirm_band_sold_candidates(self, candidates: Sequence[object]) -> None:
        runtime = self._require_runtime()
        command = getattr(runtime, "confirm_band_sold_match_candidates", None)
        if not callable(command):
            self.status_message.emit("확인된 판매 반영 서비스가 연결되지 않았습니다.")
            return
        selected = tuple(candidates)
        self._start_task(
            "사용자 확인 밴드 판매 반영 중...",
            lambda report: command(selected, progress_callback=report),
            self._finish_band_reconcile,
            progress_label="확인된 행만 OS 판매완료 → 연결 번개 숨김",
        )


    def _finish_band_learning(self, result: object) -> None:
        self._reload_after_task()
        posts = list(result) if isinstance(result, (list, tuple)) else []
        sold = sum(bool(getattr(post, "is_sold", False)) for post in posts)
        self.status_label.setText("밴드 학습 완료")
        self.status_message.emit(
            f"밴드 60일 학습 완료 · 수집 {len(posts):,}건 · "
            f"판매 {sold:,}건 · 미판매 {len(posts) - sold:,}건"
        )


    def _copy_band_copy(self) -> None:
        items = self.selected_band_candidates()
        if not items:
            self.status_message.emit("문구를 만들 상품을 선택해 주세요.")
            return
        mode = "URGENT_SALE" if self._band_mode() == "SHELL" else self._band_mode()
        builder = getattr(self._runtime, "build_band_urgent_copy", None)
        try:
            if callable(builder):
                text = builder(items, mode=mode)
            else:
                text = self._service.build_band_copy_text(items, mode=mode)
            QApplication.clipboard().setText(text)
        except Exception as exc:
            self.status_message.emit(f"밴드 문구 생성 실패: {exc}")
            return
        self.status_message.emit(
            f"밴드 문구 {len(items):,}건을 클립보드에 복사했습니다."
        )


    def _mark_session_verified(self, channel: str, account: str) -> None:
        marker = getattr(self._runtime, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker(channel, account)
            except Exception as exc:
                self.status_message.emit(f"로그인 확인 시각 저장 실패: {exc}")


    def _finish_band_reconcile(self, result: object) -> None:
        self._reload_after_task()
        if isinstance(result, dict):
            changed = [
                *[str(item) for item in result.get("os_marked_sold", ())],
                *[str(item) for item in result.get("bunjang_hidden", ())],
            ]
            if changed:
                self.skus_changed.emit(list(dict.fromkeys(changed)))
            self.status_label.setText("1순위 완료")
            self.status_message.emit(
                "1순위 완료 · 밴드 판매 감지 "
                f"{result.get('band_sold_detected', 0)}건 · "
                f"OS 완료 {len(result.get('os_marked_sold', ()))}건 · "
                f"번개 숨김 {len(result.get('bunjang_hidden', ()))}건 · "
                f"숨김 실패 {len(result.get('bunjang_hide_failed', ()))}건 · "
                f"미매칭 {len(result.get('unmatched_signals', ()))}건"
            )

"""Sold-status and Bunjang-hidden reconciliation tab for the inventory matrix."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.thumbnail_cache import thumbnail_icon_cache
from nnos.hud.widgets.design_system import apply_unified_table_style, style_caption


class SoldReconcileTabMixin:
    """Build and operate the sold/Bunjang reconciliation tab."""

    def _build_sold_reconcile_tab(self) -> QWidget:
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)

        self.sold_reconcile_summary_label = style_caption(
            QLabel("판매완료 0건 · 번장 숨김 0건")
        )
        self.sold_reconcile_summary_label.setWordWrap(True)
        layout.addWidget(self.sold_reconcile_summary_label)

        filter_bar = QHBoxLayout()
        self.sold_reconcile_filter_group = QButtonGroup(self)
        self.sold_reconcile_filter_group.setExclusive(True)
        self.sold_reconcile_filter_buttons: dict[str, QPushButton] = {}
        self._sold_reconcile_filter_values = (
            "SOLD",
            "BAND_SOLD_BJ_ACTIVE",
            "BJ_HIDDEN_UNSOLD",
            "DOUBLE_SALE_WARNING",
            "ALL",
        )
        filter_labels = {
            "SOLD": "전체 판매완료",
            "BAND_SOLD_BJ_ACTIVE": "⚠️ 타채널판매 · 번장 노출중",
            "BJ_HIDDEN_UNSOLD": "⚠️ 번장숨김 · 판매기록 없음",
            "DOUBLE_SALE_WARNING": "⚠️ 경고: 이중판매",
            "ALL": "전체 대조",
        }
        for button_id, filter_value in enumerate(self._sold_reconcile_filter_values):
            button = QPushButton(filter_labels[filter_value])
            button.setCheckable(True)
            self.sold_reconcile_filter_group.addButton(button, button_id)
            self.sold_reconcile_filter_buttons[filter_value] = button
            filter_bar.addWidget(button)
        self._sold_reconcile_filter_labels = filter_labels
        self.sold_reconcile_filter_group.idClicked.connect(
            self._on_sold_reconcile_filter_clicked
        )
        self.sold_reconcile_filter_buttons[self._sold_reconcile_status_filter].setChecked(
            True
        )

        self.sold_platform_combo = QComboBox()
        for label, value in (
            ("전체 플랫폼", "ALL"),
            ("네이버밴드", "band"),
            ("번개장터", "bunjang"),
            ("🥕 당근마켓", "karrot"),
            ("직거래·기타", "other"),
        ):
            self.sold_platform_combo.addItem(label, value)
        self.sold_platform_combo.currentIndexChanged.connect(
            self._apply_sold_reconcile_filters
        )
        filter_bar.addWidget(self.sold_platform_combo)

        self.sold_search_input = QLineEdit()
        self.sold_search_input.setPlaceholderText("상품명 · 브랜드 · 번장 PID 검색")
        self.sold_search_input.textChanged.connect(self._apply_sold_reconcile_filters)
        filter_bar.addWidget(self.sold_search_input, 1)
        self.sold_reconcile_select_all_checkbox = QCheckBox("전체 선택")
        self.sold_reconcile_select_all_checkbox.clicked.connect(
            self._toggle_sold_reconcile_select_all_visible
        )
        filter_bar.addWidget(self.sold_reconcile_select_all_checkbox)
        self.sold_reconcile_refresh_button = QPushButton("🔄 새로고침")
        self.sold_reconcile_refresh_button.clicked.connect(
            self._on_sold_reconcile_refresh_clicked
        )
        filter_bar.addWidget(self.sold_reconcile_refresh_button)
        layout.addLayout(filter_bar)

        self.sold_reconcile_table = QTableWidget(0, 9)
        self.sold_reconcile_table.setHorizontalHeaderLabels(
            (
                "선택",
                "상품명",
                "브랜드",
                "판매 플랫폼",
                "판매가",
                "판매일",
                "번장 PID",
                "번장 상태",
                "대조 결과",
            )
        )
        self.sold_reconcile_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.sold_reconcile_table.setAlternatingRowColors(True)
        self.sold_reconcile_table.setWordWrap(False)
        self.sold_reconcile_table.setShowGrid(False)
        self.sold_reconcile_table.setIconSize(QSize(48, 48))
        sold_vertical_header = self.sold_reconcile_table.verticalHeader()
        sold_horizontal_header = self.sold_reconcile_table.horizontalHeader()
        if sold_vertical_header is None or sold_horizontal_header is None:
            raise RuntimeError("판매완료 대조 테이블 헤더를 만들지 못했습니다.")
        sold_vertical_header.setVisible(False)
        sold_vertical_header.setDefaultSectionSize(30)
        sold_horizontal_header.setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        sold_horizontal_header.setStretchLastSection(True)
        sold_horizontal_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        sold_horizontal_header.setSectionResizeMode(8, QHeaderView.ResizeMode.Stretch)
        for column, width in {
            0: 46,
            1: 250,
            2: 120,
            3: 115,
            4: 100,
            5: 110,
            6: 100,
            7: 105,
            8: 210,
        }.items():
            self.sold_reconcile_table.setColumnWidth(column, width)
        self.sold_reconcile_table.setSortingEnabled(True)
        apply_unified_table_style(self.sold_reconcile_table, with_thumbnails=True)
        layout.addWidget(self.sold_reconcile_table, 1)

        action_bar = QHBoxLayout()
        self.sold_reconcile_hide_button = QPushButton("👁 선택 번장 숨김")
        self.sold_reconcile_hide_button.clicked.connect(
            lambda: self._run_hidden(self._selected_sold_reconcile_ids(), True)
        )
        action_bar.addWidget(self.sold_reconcile_hide_button)
        self.sold_reconcile_unhide_button = QPushButton("👁 선택 번장 숨김 해제")
        self.sold_reconcile_unhide_button.setToolTip(
            "선택한 항목의 번개장터 숨김을 해제합니다. "
            "판매완료 상품은 자동 보호되어 숨김·판매완료 상태가 유지됩니다."
        )
        self.sold_reconcile_unhide_button.clicked.connect(
            lambda: self._run_hidden(self._selected_sold_reconcile_ids(), False)
        )
        action_bar.addWidget(self.sold_reconcile_unhide_button)
        self.sold_reconcile_safe_unhide_all_button = QPushButton(
            "🔓 미판매 숨김 일괄 해제 (판매완료 보호)"
        )
        self.sold_reconcile_safe_unhide_all_button.setToolTip(
            "번장·밴드·OS 판매완료 상품은 숨김·판매완료 상태를 100% 유지한 채, "
            "판매기록이 없는 숨김 상품만 번개장터에 일괄 재노출합니다."
        )
        self.sold_reconcile_safe_unhide_all_button.clicked.connect(
            self._run_safe_unhide_unsold_hidden
        )
        action_bar.addWidget(self.sold_reconcile_safe_unhide_all_button)
        self.sold_reconcile_import_bj_sold_button = QPushButton(
            "📥 번장 판매완료 불러오기"
        )
        self.sold_reconcile_import_bj_sold_button.setToolTip(
            "번개장터 최근 90일 판매완료 주문을 원장에 먼저 반영합니다."
        )
        self.sold_reconcile_import_bj_sold_button.clicked.connect(
            self._run_bunjang_import_sold
        )
        action_bar.addWidget(self.sold_reconcile_import_bj_sold_button)
        self.sold_reconcile_sale_button = QPushButton("💰 선택 판매 확정")
        self.sold_reconcile_sale_button.clicked.connect(
            lambda: self._run_sale(self._selected_sold_reconcile_ids())
        )
        action_bar.addWidget(self.sold_reconcile_sale_button)
        self.sold_reconcile_cross_channel_button = QPushButton(
            "번장 판매 → 밴드 교차 정리"
        )
        self.sold_reconcile_cross_channel_button.clicked.connect(
            self._run_bunjang_sold_band_reconcile
        )
        action_bar.addWidget(self.sold_reconcile_cross_channel_button)
        self.sold_reconcile_recover_button = QPushButton("↩ 노쇼 · 반품 원장 복구")
        self.sold_reconcile_recover_button.clicked.connect(
            self._run_sale_recovery
        )
        action_bar.addWidget(self.sold_reconcile_recover_button)
        action_bar.addStretch(1)
        layout.addLayout(action_bar)
        return tab

    def _query_sold_reconcile_rows(self) -> list[dict[str, Any]]:
        """Return the deduplicated union of terminal SKUs and Bunjang-hidden SKUs."""
        return self._repo.list_sold_reconcile_rows()

    def _on_sold_reconcile_refresh_clicked(self, *_args: object) -> None:
        self._reload_sold_reconcile_tab()
        ts = datetime.now().strftime("%H:%M:%S")
        count = len(getattr(self, "_sold_reconcile_all_rows", ()))
        self.status_message.emit(f"판매완료·숨김 대조 새로고침 완료 · {count:,}건 ({ts})")

    def _reload_sold_reconcile_tab(self, *_args: object) -> None:
        try:
            self._sold_reconcile_all_rows = self._query_sold_reconcile_rows()
            self._update_sold_reconcile_summary()
            self._update_sold_reconcile_filter_counts()
            self._apply_sold_reconcile_filters()
        except Exception as exc:
            self._sold_reconcile_all_rows = []
            self._update_sold_reconcile_summary()
            self._update_sold_reconcile_filter_counts()
            self._apply_sold_reconcile_filters()
            self.status_message.emit(f"판매완료·숨김 대조 조회 실패: {exc}")

    def _update_sold_reconcile_summary(self) -> None:
        rows = self._sold_reconcile_all_rows
        sold_rows = [row for row in rows if row["is_sold"]]
        bj_sold = sum(row["sold_channel"] == "bunjang" for row in sold_rows)
        band_sold = sum(row["sold_channel"] == "band" for row in sold_rows)
        karrot_sold = sum(row["sold_channel"] == "karrot" for row in sold_rows)
        other_sold = len(sold_rows) - bj_sold - band_sold - karrot_sold
        total_revenue = sum(
            int(row["final_sold_price"] or 0) for row in sold_rows
        )
        bj_hidden_total = sum(bool(row["bunjang_hidden"]) for row in rows)
        need_hide = sum(
            row["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE" for row in rows
        )
        hidden_unsold = sum(
            row["reconcile_code"] == "BJ_HIDDEN_UNSOLD" for row in rows
        )
        self.sold_reconcile_summary_label.setText(
            f"판매완료 {len(sold_rows):,}건 "
            f"(번개장터 {bj_sold:,} · 네이버밴드 {band_sold:,} · "
            f"당근 {karrot_sold:,} · 기타 {other_sold:,}) "
            f"· 총 매출 ₩{total_revenue:,} | 번장 숨김 {bj_hidden_total:,}건 · "
            f"불일치: 번장숨김필요 {need_hide:,}건 · "
            f"판매기록없는숨김 {hidden_unsold:,}건"
        )

    def _update_sold_reconcile_filter_counts(self) -> None:
        counts = {
            "SOLD": sum(row["is_sold"] for row in self._sold_reconcile_all_rows),
            "BAND_SOLD_BJ_ACTIVE": sum(
                row["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE"
                for row in self._sold_reconcile_all_rows
            ),
            "BJ_HIDDEN_UNSOLD": sum(
                row["reconcile_code"] == "BJ_HIDDEN_UNSOLD"
                for row in self._sold_reconcile_all_rows
            ),
            "DOUBLE_SALE_WARNING": sum(
                row["reconcile_code"] == "DOUBLE_SALE_WARNING"
                for row in self._sold_reconcile_all_rows
            ),
            "ALL": len(self._sold_reconcile_all_rows),
        }
        for filter_value, button in self.sold_reconcile_filter_buttons.items():
            button.setText(
                f"{self._sold_reconcile_filter_labels[filter_value]} "
                f"({counts[filter_value]:,})"
            )

    def _on_sold_reconcile_filter_clicked(self, button_id: int) -> None:
        if 0 <= button_id < len(self._sold_reconcile_filter_values):
            self._sold_reconcile_status_filter = self._sold_reconcile_filter_values[
                button_id
            ]
            self._apply_sold_reconcile_filters()

    def _apply_sold_reconcile_filters(self, *_args: object) -> None:
        rows = self._sold_reconcile_all_rows
        if self._sold_reconcile_status_filter == "SOLD":
            rows = [row for row in rows if row["is_sold"]]
        elif self._sold_reconcile_status_filter in {
            "BAND_SOLD_BJ_ACTIVE",
            "BJ_HIDDEN_UNSOLD",
            "DOUBLE_SALE_WARNING",
        }:
            rows = [
                row
                for row in rows
                if row["reconcile_code"] == self._sold_reconcile_status_filter
            ]

        platform = str(self.sold_platform_combo.currentData() or "ALL")
        if platform != "ALL":
            rows = [row for row in rows if row["sales_platform_key"] == platform]
        search = self.sold_search_input.text().strip().casefold()
        if search:
            rows = [
                row
                for row in rows
                if search
                in " ".join(
                    (
                        str(row["title"]),
                        str(row["brand"]),
                        str(row["bunjang_pid"]),
                    )
                ).casefold()
            ]
        self._render_sold_reconcile_rows(rows)

    def _render_sold_reconcile_rows(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        priority = {
            "DOUBLE_SALE_WARNING": 0,
            "BAND_SOLD_BJ_ACTIVE": 1,
            "BJ_HIDDEN_UNSOLD": 2,
        }
        ordered = sorted(rows, key=lambda row: str(row.get("sold_at") or ""), reverse=True)
        ordered.sort(
            key=lambda row: priority.get(str(row.get("reconcile_code") or ""), 2)
        )
        was_sorting = self.sold_reconcile_table.isSortingEnabled()
        self.sold_reconcile_table.setSortingEnabled(False)
        self.sold_reconcile_table.blockSignals(True)
        try:
            self.sold_reconcile_table.setRowCount(len(ordered))
            for row_index, row in enumerate(ordered):
                sold_price = row.get("final_sold_price")
                values = (
                    "",
                    str(row.get("title") or "—"),
                    str(row.get("brand") or "—"),
                    str(row.get("sales_platform") or "기타·미판매"),
                    f"₩{int(sold_price):,}" if sold_price is not None else "—",
                    str(row.get("sold_at") or "")[:10] or "—",
                    str(row.get("bunjang_pid") or "—"),
                    str(row.get("bunjang_status") or "미등록"),
                    str(row.get("reconcile_label") or ""),
                )
                code = str(row.get("reconcile_code") or "")
                background = {
                    "BAND_SOLD_BJ_ACTIVE": QColor(127, 29, 29, 48),
                    "BJ_HIDDEN_UNSOLD": QColor(180, 83, 9, 52),
                    "DOUBLE_SALE_WARNING": QColor(153, 27, 27, 90),
                }.get(code)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if background is not None:
                        item.setBackground(background)
                    if column == 1 and row.get("thumbnail_path"):
                        item.setIcon(
                            thumbnail_icon_cache().icon(
                                str(row.get("thumbnail_path") or ""), QSize(48, 48)
                            )
                        )
                    if column == 0:
                        item.setFlags(
                            Qt.ItemFlag.ItemIsEnabled
                            | Qt.ItemFlag.ItemIsUserCheckable
                        )
                        item.setCheckState(Qt.CheckState.Unchecked)
                        item.setData(Qt.ItemDataRole.UserRole, str(row["sku_id"]))
                        item.setData(
                            Qt.ItemDataRole.UserRole + 1,
                            str(row.get("post_url") or ""),
                        )
                    if column == 4:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    self.sold_reconcile_table.setItem(row_index, column, item)
                self.sold_reconcile_table.setRowHeight(row_index, 56)
        finally:
            self.sold_reconcile_table.blockSignals(False)
            self.sold_reconcile_table.setSortingEnabled(was_sorting)

    def _selected_sold_reconcile_ids(self) -> tuple[str, ...]:
        selected = []
        for row in range(self.sold_reconcile_table.rowCount()):
            checkbox = self.sold_reconcile_table.item(row, 0)
            if checkbox is not None and checkbox.checkState() == Qt.CheckState.Checked:
                sku_id = str(checkbox.data(Qt.ItemDataRole.UserRole) or "")
                if sku_id:
                    selected.append(sku_id)
        return tuple(dict.fromkeys(selected))

    def _toggle_sold_reconcile_select_all_visible(self, checked: bool) -> None:
        for row in range(self.sold_reconcile_table.rowCount()):
            checkbox = self.sold_reconcile_table.item(row, 0)
            if checkbox is None:
                continue
            flags = checkbox.flags()
            if not flags & Qt.ItemFlag.ItemIsEnabled or not flags & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            checkbox.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )

    def _run_safe_unhide_unsold_hidden(self) -> None:
        unsold_hidden_ids = tuple(
            dict.fromkeys(
                str(row["sku_id"])
                for row in self._sold_reconcile_all_rows
                if row.get("reconcile_code") == "BJ_HIDDEN_UNSOLD"
                and not row.get("is_sold")
                and str(row.get("sku_id") or "").strip()
            )
        )
        protected_sold_count = sum(
            1 for row in self._sold_reconcile_all_rows if row.get("is_sold")
        )
        if not unsold_hidden_ids:
            QMessageBox.information(
                self,
                "미판매 숨김 없음",
                "해제할 '판매기록 없는 숨김' 상품이 없습니다.\n"
                f"(판매완료 보호 중: {protected_sold_count:,}건)",
            )
            return
        answer = QMessageBox.question(
            self,
            "미판매 숨김 일괄 해제 (판매완료 보호)",
            f"판매완료 상품 {protected_sold_count:,}건은 숨김·판매완료 상태를 그대로 유지하고,\n"
            f"판매기록이 없는 숨김 상품 {len(unsold_hidden_ids):,}건만 "
            "번개장터 숨김 해제할까요?\n\n"
            "(실행 직전 OS·번장·밴드 판매기록을 한 번 더 대조해 판매완료 상품은 자동 제외합니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._run_hidden(unsold_hidden_ids, False)

    def _run_bunjang_sold_band_reconcile(self) -> None:
        selected = self._selected_sold_reconcile_ids()
        sku_ids = selected or tuple(
            str(row["sku_id"])
            for row in self._sold_reconcile_all_rows
            if row.get("is_sold")
            and str(row.get("sold_channel") or "").casefold() == "bunjang"
            and row.get("sku_id")
        )
        if not sku_ids:
            self.status_message.emit("대조할 번개장터 판매완료 상품이 없습니다.")
            return
        command = self._command("reconcile_bunjang_sold_against_band")
        if command is None:
            self.status_message.emit("교차 대조 서비스가 연결되지 않았습니다.")
            return

        def operation(_report: Any) -> dict[str, Any]:
            summary = command(sku_ids)
            as_result = getattr(summary, "as_result_dict", None)
            result = as_result() if callable(as_result) else summary
            if not isinstance(result, dict):
                raise TypeError("교차 대조 서비스가 요약 결과를 반환하지 않았습니다.")
            result["cross_channel_reconcile"] = True
            return result

        self._launch("번장 판매·밴드 노출 교차 대조 중…", operation)

    def _run_sale_recovery(self) -> None:
        from PyQt6.QtWidgets import (
            QComboBox,
            QDialog,
            QDialogButtonBox,
            QFormLayout,
            QLineEdit,
            QVBoxLayout,
        )

        selected = self._selected_sold_reconcile_ids()
        sold_ids = {
            str(row.get("sku_id"))
            for row in self._sold_reconcile_all_rows
            if row.get("is_sold")
        }
        sku_ids = tuple(sku_id for sku_id in selected if sku_id in sold_ids)
        if not sku_ids:
            self.status_message.emit("복구할 판매완료 상품을 선택해 주세요.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("노쇼 · 반품 판매 원장 복구")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        reason = QComboBox()
        reason.addItem("미입금(노쇼)", "NO_SHOW")
        reason.addItem("단순변심 반품", "RETURN")
        form.addRow("복구 사유", reason)
        note = QLineEdit()
        note.setPlaceholderText("선택 사항")
        form.addRow("메모", note)
        layout.addLayout(form)
        unhide = QCheckBox("번개장터 자동 재노출")
        unhide.setChecked(True)
        layout.addWidget(unhide)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        command = self._command("recover_no_show_or_return")
        if command is None:
            self.status_message.emit("판매 복구 서비스가 연결되지 않았습니다.")
            return
        selected_reason = str(reason.currentData())
        selected_note = note.text().strip()
        should_unhide = unhide.isChecked()

        def operation(report: Any) -> dict[str, Any]:
            summary = command(
                sku_ids,
                reason=selected_reason,
                note=selected_note,
                unhide_bunjang=should_unhide,
            )
            as_result = getattr(summary, "as_result_dict", None)
            result = as_result() if callable(as_result) else summary
            if not isinstance(result, dict):
                raise TypeError("판매 복구 서비스가 요약 결과를 반환하지 않았습니다.")
            result["sale_recovery"] = True
            for index, sku_id in enumerate(sku_ids, start=1):
                report(index, len(sku_ids), sku_id)
            return result

        self._launch("노쇼 · 반품 원장 복구 중…", operation)

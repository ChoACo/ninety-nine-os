"""Whole-inventory price verification and metadata/health audit dialog (PR-33.2)."""

from __future__ import annotations

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.inventory_auditor import InventoryAuditFinding, InventoryAuditReport
from nnos.hud.theme import ERROR, FOREGROUND, MUTED, PRIMARY, SUCCESS, WARNING
from nnos.ledger.connection import LedgerDatabase
from nnos.services.inventory_audit_service import (
    apply_suggested_audit_prices,
    audit_active_inventory,
    collect_suggested_price_map,
)

_CATEGORY_LABELS: dict[str, str] = {
    "ALL": "전체 이상",
    "PRICE_FIRE_SALE_SUSPECT": "급매·저가 의심",
    "PRICE_OVERPRICED_DRIFT": "과고가 괴리",
    "PRICE_INVALID": "가격 규격 오류",
    "METADATA_ANOMALY": "메타·AI 이상",
    "STORE_BRAND_LEAK": "스토어 브랜드 혼입",
    "MEDIA_MISSING": "사진 누락",
}


class InventoryAuditDialog(QDialog):
    """Interactive whole-inventory price, metadata, and store-isolation audit dialog."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        store_profile_id: str = "ninety_nine",
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._store_profile_id = store_profile_id
        self._report: InventoryAuditReport | None = None
        self._active_category = "ALL"
        self._filter_buttons: dict[str, QPushButton] = {}
        self.applied_price_count = 0
        self.selected_for_reanalysis: tuple[str, ...] = ()

        store_label = "다미네옷가게" if store_profile_id == "damine" else "나인티나인"
        self.setWindowTitle(f"전체 가격 · 메타 · 건강성 정밀 검증 ({store_label})")
        self.resize(1120, 680)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(10)

        # Summary KPI strip
        summary_card = QFrame()
        summary_card.setProperty("role", "card")
        summary_layout = QVBoxLayout(summary_card)
        summary_layout.setContentsMargins(12, 10, 12, 10)
        summary_layout.setSpacing(4)
        self.summary_title_label = QLabel("전체 재고 검증 준비 중...")
        self.summary_title_label.setStyleSheet(
            f"font-size: 14px; font-weight: 700; color: {FOREGROUND};"
        )
        self.summary_detail_label = QLabel("")
        self.summary_detail_label.setStyleSheet(f"font-size: 12px; color: {MUTED};")
        self.summary_detail_label.setWordWrap(True)
        summary_layout.addWidget(self.summary_title_label)
        summary_layout.addWidget(self.summary_detail_label)
        root.addWidget(summary_card)

        # Category filter chip bar
        chip_bar = QHBoxLayout()
        chip_bar.setSpacing(6)
        for code, label in _CATEGORY_LABELS.items():
            btn = QPushButton(label)
            btn.setCheckable(True)
            btn.setChecked(code == "ALL")
            btn.setProperty("variant", "primary" if code == "ALL" else "subtle")
            btn.clicked.connect(
                lambda _checked=False, target=code: self._set_category_filter(target)
            )
            self._filter_buttons[code] = btn
            chip_bar.addWidget(btn)
        chip_bar.addStretch(1)
        self.select_all_checkbox = QCheckBox("현재 목록 전체 선택")
        self.select_all_checkbox.clicked.connect(self._toggle_select_all)
        chip_bar.addWidget(self.select_all_checkbox)
        root.addLayout(chip_bar)

        # Findings table
        self.table = QTableWidget(0, 8)
        self.table.setHorizontalHeaderLabels(
            [
                "선택",
                "심각도",
                "유형",
                "PID / 코드",
                "상품명",
                "현재가",
                "AI 추천 / 제안가",
                "검증 사유",
            ]
        )
        self.table.setAlternatingRowColors(True)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        header = self.table.horizontalHeader()
        if header is not None:
            header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
            header.setStretchLastSection(True)
            for col, width in {
                0: 48,
                1: 72,
                2: 120,
                3: 105,
                4: 260,
                5: 92,
                6: 120,
            }.items():
                header.resizeSection(col, width)
        vheader = self.table.verticalHeader()
        if vheader is not None:
            vheader.setVisible(False)
            vheader.setDefaultSectionSize(34)
        root.addWidget(self.table, 1)

        # Action footer
        footer = QHBoxLayout()
        footer.setSpacing(8)
        self.apply_price_button = QPushButton("💰 선택 제안가 일괄 적용 (번장 수정대기)")
        self.apply_price_button.setProperty("variant", "primary")
        self.apply_price_button.clicked.connect(self._apply_selected_suggested_prices)
        self.select_reanalyze_button = QPushButton("✨ 선택 항목 통합재고에 지정 (AI 재분석용)")
        self.select_reanalyze_button.setProperty("variant", "subtle")
        self.select_reanalyze_button.clicked.connect(self._send_selected_for_reanalysis)
        self.refresh_button = QPushButton("🔄 다시 검사")
        self.refresh_button.clicked.connect(self.refresh)
        self.close_button = QPushButton("닫기")
        self.close_button.clicked.connect(self.accept)

        footer.addWidget(self.apply_price_button)
        footer.addWidget(self.select_reanalyze_button)
        footer.addWidget(self.refresh_button)
        footer.addStretch(1)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

        self.refresh()

    @property
    def report(self) -> InventoryAuditReport | None:
        return self._report

    def refresh(self) -> None:
        self._report = audit_active_inventory(
            self._db, store_profile_id=self._store_profile_id
        )
        rep = self._report
        if rep.flagged_sku_count == 0:
            self.summary_title_label.setText(
                f"✅ 전체 활성 재고 {rep.total_scanned:,}벌 정상 (이상 항목 0건)"
            )
            self.summary_title_label.setStyleSheet(
                f"font-size: 14px; font-weight: 700; color: {SUCCESS};"
            )
        else:
            self.summary_title_label.setText(
                f"🩺 전체 활성 재고 {rep.total_scanned:,}벌 검사 완료 · "
                f"정상 {rep.healthy_count:,}벌 · 이상 SKU {rep.flagged_sku_count:,}벌 "
                f"(치명 {rep.critical_count:,}건 / 경고 {rep.warning_count:,}건)"
            )
            color = ERROR if rep.critical_count > 0 else WARNING
            self.summary_title_label.setStyleSheet(
                f"font-size: 14px; font-weight: 700; color: {color};"
            )
        cat_counts = rep.counts_by_category
        self.summary_detail_label.setText(
            f"급매·저가 의심 {cat_counts.get('PRICE_FIRE_SALE_SUSPECT', 0)}건 · "
            f"과고가 괴리 {cat_counts.get('PRICE_OVERPRICED_DRIFT', 0)}건 · "
            f"가격 규격 오류 {cat_counts.get('PRICE_INVALID', 0)}건 · "
            f"메타·AI 이상 {cat_counts.get('METADATA_ANOMALY', 0)}건 · "
            f"브랜드 격리 {cat_counts.get('STORE_BRAND_LEAK', 0)}건 · "
            f"사진 누락 {cat_counts.get('MEDIA_MISSING', 0)}건"
        )
        for code, btn in self._filter_buttons.items():
            base = _CATEGORY_LABELS[code]
            count = len(rep.findings) if code == "ALL" else cat_counts.get(code, 0)
            btn.setText(f"{base} ({count})")
        self._render_table()

    def _set_category_filter(self, code: str) -> None:
        self._active_category = code
        for key, btn in self._filter_buttons.items():
            active = key == code
            btn.setChecked(active)
            btn.setProperty("variant", "primary" if active else "subtle")
            style = btn.style()
            if style is not None:
                style.unpolish(btn)
                style.polish(btn)
        self._render_table()

    def _visible_findings(self) -> list[InventoryAuditFinding]:
        if self._report is None:
            return []
        if self._active_category == "ALL":
            return list(self._report.findings)
        return [
            f
            for f in self._report.findings
            if f.category_code == self._active_category
        ]

    def _render_table(self) -> None:
        rows = self._visible_findings()
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.select_all_checkbox.setChecked(False)

        for idx, finding in enumerate(rows):
            self.table.insertRow(idx)

            chk_item = QTableWidgetItem("")
            chk_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | Qt.ItemFlag.ItemIsSelectable
                | Qt.ItemFlag.ItemIsUserCheckable
            )
            chk_item.setCheckState(Qt.CheckState.Unchecked)
            chk_item.setData(Qt.ItemDataRole.UserRole, finding.sku_id)
            self.table.setItem(idx, 0, chk_item)

            sev_label = "치명" if finding.severity == "CRITICAL" else "경고"
            sev_item = QTableWidgetItem(sev_label)
            sev_item.setForeground(
                QColor(ERROR if finding.severity == "CRITICAL" else WARNING)
            )
            sev_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.table.setItem(idx, 1, sev_item)

            cat_item = QTableWidgetItem(
                _CATEGORY_LABELS.get(finding.category_code, finding.category_code)
            )
            self.table.setItem(idx, 2, cat_item)

            id_text = finding.bunjang_pid or finding.sku_code
            self.table.setItem(idx, 3, QTableWidgetItem(id_text))
            self.table.setItem(idx, 4, QTableWidgetItem(finding.title))

            cur_item = QTableWidgetItem(f"{finding.current_price_krw:,}원")
            cur_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.table.setItem(idx, 5, cur_item)

            sug_text = (
                f"{finding.suggested_price_krw:,}원"
                if finding.suggested_price_krw is not None
                else (
                    f"{finding.ai_recommended_price_krw:,}원"
                    if finding.ai_recommended_price_krw is not None
                    else "—"
                )
            )
            sug_item = QTableWidgetItem(sug_text)
            if finding.suggested_price_krw is not None:
                sug_item.setForeground(QColor(PRIMARY))
            sug_item.setTextAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            self.table.setItem(idx, 6, sug_item)

            self.table.setItem(idx, 7, QTableWidgetItem(finding.message))

        self.table.setSortingEnabled(True)
        self._sync_apply_price_button()

    def _sync_apply_price_button(self) -> None:
        visible = self._visible_findings()
        applicable_visible = sum(
            1 for f in visible if f.suggested_price_krw is not None
        )
        self.apply_price_button.setText(
            f"💰 선택 제안가 일괄 적용 ({applicable_visible}건)"
        )
        self.apply_price_button.setEnabled(applicable_visible > 0)

    def _toggle_select_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None:
                item.setCheckState(state)

    def checked_sku_ids(self) -> list[str]:
        sku_ids: list[str] = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, 0)
            if item is not None and item.checkState() == Qt.CheckState.Checked:
                sku_id = str(item.data(Qt.ItemDataRole.UserRole) or "").strip()
                if sku_id:
                    sku_ids.append(sku_id)
        return list(dict.fromkeys(sku_ids))

    def _apply_selected_suggested_prices(self) -> None:
        if self._report is None:
            return
        sku_ids = self.checked_sku_ids()
        if not sku_ids:
            QMessageBox.information(
                self, "선택 필요", "제안가를 적용할 이상 항목을 먼저 체크하세요."
            )
            return
        price_map = collect_suggested_price_map(self._report, sku_ids)
        if not price_map:
            QMessageBox.information(
                self,
                "제안가 없음",
                "선택한 항목에 자동 제안가가 없습니다. AI 재분석 대상으로 지정해 보강하세요.",
            )
            return
        result = apply_suggested_audit_prices(
            self._db, price_map, mark_bunjang_dirty=True
        )
        self.applied_price_count += int(result.get("updated", 0))
        QMessageBox.information(
            self,
            "제안가 적용 완료",
            f"{result['updated']}건의 가격을 안전 제안가로 수정하고 "
            "번개장터 수정대기(미반영)로 표시했습니다.\n"
            "이전 가격은 원장 속성에 자동 백업되었습니다.",
        )
        self.refresh()

    def _send_selected_for_reanalysis(self) -> None:
        sku_ids = self.checked_sku_ids()
        if not sku_ids:
            QMessageBox.information(
                self, "선택 필요", "통합재고에서 선택할 항목을 먼저 체크하세요."
            )
            return
        self.selected_for_reanalysis = tuple(sku_ids)
        self.accept()

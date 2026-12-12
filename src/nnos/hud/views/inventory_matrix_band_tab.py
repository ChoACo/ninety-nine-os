"""BAND sales scanning, filtering, and confirmation tab for the inventory matrix."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from types import SimpleNamespace
from typing import Any

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtGui import QColor
from PyQt6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.normalization import normalize_exact_match_title
from nnos.hud.theme import MUTED
from nnos.hud.thumbnail_cache import thumbnail_icon_cache
from nnos.hud.views.inventory_matrix_models import _MatrixTask
from nnos.ledger.inventory_matrix_repo import (
    BandScanPost,
    BandScanSku,
    band_post_url_key,
)
from nnos.services.cashflow_reconcile import (
    normalized_brand_evidence,
    strict_brand_and_size_compatible,
)

_BAND_SOLD_HEADERS = (
    "선택",
    "계정",
    "판정 상태",
    "낙찰가",
    "게시물 제목",
    "댓글 수",
    "낙찰·최근 댓글",
    "매칭 OS 상품",
    "매칭 근거",
    "게시일",
)


_BAND_DAILY_HEADERS = (
    "날짜",
    "판매 건수",
    "낙찰 확정",
    "입찰 후보",
    "판매 금액 합계",
    "판매 상품 내역",
)


_BAND_STATUS_ORDER = {
    "낙찰 확정": 0,
    "입찰 후보": 1,
    "판매확정 완료": 2,
    "진행중": 3,
}


_BAND_STATUS_BACKGROUNDS = {
    "낙찰 확정": QColor(16, 185, 129, 52),
    "입찰 후보": QColor(245, 158, 11, 52),
    "판매확정 완료": QColor(71, 85, 105, 64),
}

class BandSessionTabMixin:
    """Build and operate the BAND sales session tab."""

    def _build_band_session_tab(self) -> QWidget:
        """Read-only BAND own-post review session backed by ``band_market_posts``."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        layout.setContentsMargins(4, 8, 4, 4)
        layout.setSpacing(8)

        controls = QHBoxLayout()
        damine_only = self.store_profile_id == "damine"
        self.band_comment_close_button = QPushButton("🔒 댓글 마감 (리더·공동리더)")
        self.band_comment_close_button.setToolTip(
            "다미네 계정 1의 밴드 댓글 쓰기 권한을 리더·공동리더로 전환합니다."
        )
        self.band_comment_close_button.clicked.connect(
            lambda: self._run_band_comment_permission("리더와 공동리더")
        )
        self.band_comment_open_button = QPushButton("🔓 댓글 열기 (모든 멤버)")
        self.band_comment_open_button.setToolTip(
            "다미네 계정 1의 밴드 댓글 쓰기 권한을 모든 멤버로 전환합니다."
        )
        self.band_comment_open_button.clicked.connect(
            lambda: self._run_band_comment_permission("모든 멤버")
        )
        self._damine_only_buttons = [
            self.band_comment_close_button,
            self.band_comment_open_button,
        ]
        for button in self._damine_only_buttons:
            button.setVisible(damine_only)
            button.setEnabled(damine_only)
            controls.addWidget(button)
        self.band_scan_button = QPushButton("🔍 밴드 판매완료 스캔 (계정1+2)")
        self.band_scan_button.clicked.connect(self._scan_band_sales)
        controls.addWidget(self.band_scan_button)
        self.band_confirm_sold_button = QPushButton(
            "✅ 선택 판매 확정 (OS SOLD + 번개 숨김)"
        )
        self.band_confirm_sold_button.clicked.connect(
            self._confirm_selected_band_sales
        )
        controls.addWidget(self.band_confirm_sold_button)
        self.band_settlement_button = QPushButton("📦 합배송 정산표")
        self.band_settlement_button.clicked.connect(self._show_band_settlement)
        controls.addWidget(self.band_settlement_button)
        self.band_refresh_button = QPushButton("🔄 새로고침")
        self.band_refresh_button.clicked.connect(self._refresh_band_sold_table)
        controls.addWidget(self.band_refresh_button)
        self.band_permission_status_label = QLabel("")
        self.band_permission_status_label.setStyleSheet(
            f"color: {MUTED}; font-size: 11px;"
        )
        self.band_permission_status_label.setVisible(damine_only)
        controls.addWidget(self.band_permission_status_label)
        controls.addStretch(1)
        layout.addLayout(controls)

        self.band_summary_label = QLabel(
            "낙찰 확정 0건 · 입찰 후보 0건 · 전체 내 게시물 0건"
        )
        self.band_summary_label.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        layout.addWidget(self.band_summary_label)

        daily_header = QHBoxLayout()
        daily_title = QLabel("📅 날짜별 밴드 판매 정산")
        daily_title.setStyleSheet("font-weight: 600;")
        daily_header.addWidget(daily_title)
        daily_header.addStretch(1)
        self.band_date_clear_button = QPushButton("전체 날짜 보기")
        self.band_date_clear_button.clicked.connect(self._clear_band_date_filter)
        daily_header.addWidget(self.band_date_clear_button)
        layout.addLayout(daily_header)

        self.band_sales_total_label = QLabel(
            "누적 판매 0건 (낙찰 확정 0건 · 입찰 후보 0건) "
            "· 누적 판매금액 ₩0"
        )
        self.band_sales_total_label.setStyleSheet(
            f"color: {MUTED}; font-size: 11px;"
        )
        layout.addWidget(self.band_sales_total_label)

        self.band_daily_table = QTableWidget(0, len(_BAND_DAILY_HEADERS))
        self.band_daily_table.setHorizontalHeaderLabels(_BAND_DAILY_HEADERS)
        self.band_daily_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.band_daily_table.setAlternatingRowColors(True)
        self.band_daily_table.setWordWrap(False)
        self.band_daily_table.setShowGrid(False)
        self.band_daily_table.setFixedHeight(168)
        daily_vertical_header = self.band_daily_table.verticalHeader()
        daily_horizontal_header = self.band_daily_table.horizontalHeader()
        if daily_vertical_header is None or daily_horizontal_header is None:
            raise RuntimeError("밴드 날짜별 정산 테이블 헤더를 만들지 못했습니다.")
        daily_vertical_header.setVisible(False)
        daily_vertical_header.setDefaultSectionSize(28)
        daily_horizontal_header.setSectionResizeMode(
            QHeaderView.ResizeMode.Interactive
        )
        daily_horizontal_header.setStretchLastSection(False)
        for column, width in {
            0: 100,
            1: 90,
            2: 90,
            3: 90,
            4: 140,
            5: 520,
        }.items():
            self.band_daily_table.setColumnWidth(column, width)
        self.band_daily_table.cellClicked.connect(
            self._on_band_daily_date_clicked
        )
        layout.addWidget(self.band_daily_table)

        band_filter_bar = QHBoxLayout()
        band_filter_bar.addWidget(QLabel("상태"))
        self.band_status_filter_group = QButtonGroup(self)
        self.band_status_filter_group.setExclusive(True)
        self.band_status_filter_buttons: dict[str, QPushButton] = {}
        self._band_status_filter_values = (
            "낙찰 확정",
            "입찰 후보",
            "판매확정 완료",
            "ALL",
        )
        self._band_status_filter_labels = {
            "낙찰 확정": "낙찰 확정(대기)",
            "입찰 후보": "입찰 후보",
            "판매확정 완료": "판매확정 완료",
            "ALL": "전체",
        }
        for button_id, status in enumerate(self._band_status_filter_values):
            button = QPushButton(self._band_status_filter_labels[status])
            button.setCheckable(True)
            button.setProperty("bandStatus", status)
            self.band_status_filter_group.addButton(button, button_id)
            self.band_status_filter_buttons[status] = button
            band_filter_bar.addWidget(button)
        self.band_status_filter_group.idClicked.connect(
            self._on_band_status_filter_clicked
        )
        self.band_status_filter_buttons[self._band_status_filter].setChecked(True)
        band_filter_bar.addSpacing(12)
        band_filter_bar.addWidget(QLabel("날짜"))
        self.band_date_combo = QComboBox()
        self.band_date_combo.addItem("전체 날짜", "")
        self.band_date_combo.currentIndexChanged.connect(
            self._on_band_date_combo_changed
        )
        band_filter_bar.addWidget(self.band_date_combo)
        band_filter_bar.addSpacing(12)
        band_filter_bar.addWidget(QLabel("연동 구분"))
        self.band_match_scope_combo = QComboBox()
        for label, value in (
            ("전체 연동", "ALL"),
            ("번장+밴드 동시 (매칭됨)", "MATCHED"),
            ("밴드 단독 (미매칭)", "BAND_ONLY"),
        ):
            self.band_match_scope_combo.addItem(label, value)
        self.band_match_scope_combo.currentIndexChanged.connect(
            self._on_band_match_scope_changed
        )
        band_filter_bar.addWidget(self.band_match_scope_combo)
        self.band_select_all_checkbox = QCheckBox("전체 선택")
        self.band_select_all_checkbox.clicked.connect(
            self._toggle_band_select_all_visible
        )
        band_filter_bar.addWidget(self.band_select_all_checkbox)
        band_filter_bar.addStretch(1)
        layout.addLayout(band_filter_bar)

        self.band_sold_table = QTableWidget(0, len(_BAND_SOLD_HEADERS))
        self.band_sold_table.setHorizontalHeaderLabels(_BAND_SOLD_HEADERS)
        self.band_sold_table.setEditTriggers(
            QTableWidget.EditTrigger.NoEditTriggers
        )
        self.band_sold_table.setAlternatingRowColors(True)
        self.band_sold_table.setWordWrap(False)
        self.band_sold_table.setShowGrid(False)
        self.band_sold_table.setIconSize(QSize(48, 48))
        vertical_header = self.band_sold_table.verticalHeader()
        horizontal_header = self.band_sold_table.horizontalHeader()
        if vertical_header is None or horizontal_header is None:
            raise RuntimeError("밴드 판매완료 테이블 헤더를 만들지 못했습니다.")
        vertical_header.setVisible(False)
        vertical_header.setDefaultSectionSize(30)
        horizontal_header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        horizontal_header.setStretchLastSection(False)
        for column, width in {
            0: 46,
            1: 78,
            2: 88,
            3: 86,
            4: 250,
            5: 60,
            6: 280,
            7: 145,
            8: 185,
            9: 110,
        }.items():
            self.band_sold_table.setColumnWidth(column, width)
        layout.addWidget(self.band_sold_table, 1)
        self._refresh_band_sold_table()
        return tab

    @staticmethod
    def _band_post_url_key(post_url: object) -> str:
        return band_post_url_key(post_url)

    def _load_confirmed_band_sales_by_url(self) -> dict[str, dict[str, Any]]:
        """Load permanent BAND sold-URL-to-SKU mappings from the SSOT ledger."""
        return self._repo.confirmed_band_sales_by_url()

    def confirmed_band_winner_rows(self) -> tuple[dict[str, Any], ...]:
        """Return all currently loaded, confirmed winner rows for safe preview."""
        confirmed: list[dict[str, Any]] = []
        for raw_row in self._band_all_rows:
            row = dict(raw_row)
            status = str(row.get("status_label") or "")
            if not (
                row.get("is_sold")
                or status in {"낙찰 확정", "판매확정 완료"}
            ):
                continue
            row["confirmed"] = True
            confirmed.append(row)
        return tuple(confirmed)

    def _apply_confirmed_band_sale(
        self,
        row: Mapping[str, Any],
        confirmed_sales: Mapping[str, Mapping[str, Any]],
    ) -> dict[str, Any]:
        normalized = dict(row)
        url_key = self._band_post_url_key(normalized.get("post_url"))
        confirmed = confirmed_sales.get(url_key)
        if confirmed is None:
            return normalized
        normalized["status_label"] = "판매확정 완료"
        normalized["matched_sku_id"] = str(confirmed.get("sku_id") or "")
        normalized["matched_sku_title"] = str(confirmed.get("title") or "")
        normalized["matched_sku_thumbnail"] = str(
            confirmed.get("thumbnail_path") or normalized.get("matched_sku_thumbnail") or ""
        )
        normalized["match_rationale"] = "판매확정 완료 (영구 매칭)"
        final_price = confirmed.get("final_sold_price")
        if final_price is not None:
            normalized["sold_price_krw"] = int(final_price)
        normalized["is_sold"] = True
        return normalized

    def _refresh_band_sold_table(self) -> None:
        """Reload persisted own posts; refresh always shows database truth."""
        from nnos.intelligence.band_market_learner import evaluate_band_sale_signal

        self._band_scan_rows = []
        posts: Sequence[BandScanPost] = ()
        sku_rows: Sequence[BandScanSku] = ()
        confirmed_sales = self._load_confirmed_band_sales_by_url()
        try:
            scan = self._repo.load_band_scan_rows()
        except Exception:
            pass
        else:
            posts = scan.posts
            sku_rows = scan.skus
        sku_index = [
            (
                row.sku_id,
                normalize_exact_match_title(row.title),
                normalize_exact_match_title(row.brand),
                normalize_exact_match_title(row.size),
            )
            for row in sku_rows
        ]
        sku_titles = {row.sku_id: row.title for row in sku_rows}
        sku_thumbnails = {row.sku_id: row.thumbnail_path for row in sku_rows}
        rows: list[dict[str, Any]] = []
        for post in posts:
            comment_count = post.comment_count
            signal = evaluate_band_sale_signal(
                post.comments_summary,
                comment_count=comment_count,
                list_price_krw=post.list_price_krw,
            )
            sold_price = signal.sold_price_krw
            if sold_price is None and post.sold_price_krw:
                sold_price = post.sold_price_krw
            body_text = post.body_text.strip()
            title = next(
                (line.strip() for line in body_text.splitlines() if line.strip()),
                "",
            )
            matched_sku_id, rationale = self._match_band_post(
                title,
                normalize_exact_match_title(post.brand),
                normalize_exact_match_title(post.size),
                sku_index,
            )
            band_only_confirmed = post.unsold_reason == "CONFIRMED_BAND_ONLY"
            status_label = "판매확정 완료" if band_only_confirmed else signal.status_label
            if band_only_confirmed:
                sold_price = int(
                    post.sold_price_krw or post.list_price_krw or 0
                ) or None
                matched_sku_id = ""
                rationale = "밴드 단독 판매확정"
            rows.append(
                {
                    "account_id": post.account_id or "default",
                    "status_label": status_label,
                    "sold_price_krw": sold_price,
                    "list_price_krw": post.list_price_krw,
                    "posted_at": post.posted_at,
                    "title": title,
                    "size": post.size,
                    "comment_count": comment_count,
                    "winning_or_last_comment": signal.winning_or_last_comment,
                    "comments_summary": post.comments_summary,
                    "post_uid": post.post_uid,
                    "post_url": post.post_url,
                    "matched_sku_id": matched_sku_id,
                    "matched_sku_title": sku_titles.get(matched_sku_id, ""),
                    "matched_sku_thumbnail": sku_thumbnails.get(matched_sku_id, ""),
                    "match_rationale": rationale,
                    "is_sold": bool(post.is_sold or band_only_confirmed),
                    "candidate": None,
                }
            )
        self._render_band_rows(rows, confirmed_sales=confirmed_sales)

    def _render_band_rows(
        self,
        rows: Sequence[Mapping[str, Any]],
        *,
        confirmed_sales: Mapping[str, Mapping[str, Any]] | None = None,
    ) -> None:
        """Apply permanent sold matches, refresh totals, and reapply active filters."""
        mappings = (
            confirmed_sales
            if confirmed_sales is not None
            else self._load_confirmed_band_sales_by_url()
        )
        self._band_all_rows = [
            self._apply_confirmed_band_sale(row, mappings) for row in rows
        ]
        self._refresh_band_daily_table(self._band_all_rows)
        self._refresh_band_date_combo(self._band_all_rows)
        self._apply_band_filters()

    def _render_band_sold_rows(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Render only the sold table (optionally filtered by date)."""
        ordered = sorted(
            rows,
            key=lambda row: (
                _BAND_STATUS_ORDER.get(
                    str(row.get("status_label") or "진행중"), 9
                ),
                str(row.get("account_id") or ""),
                str(row.get("post_url") or ""),
            ),
        )
        self.band_sold_table.blockSignals(True)
        try:
            self.band_sold_table.setRowCount(len(ordered))
            for row_index, row in enumerate(ordered):
                status = str(row.get("status_label") or "진행중")
                permanently_confirmed = status == "판매확정 완료"
                matched_sku_id = str(row.get("matched_sku_id") or "")
                matched_sku_title = str(row.get("matched_sku_title") or "")
                rationale = str(
                    row.get("match_rationale")
                    or ("미매칭" if not matched_sku_id else "")
                )
                sold_price = row.get("sold_price_krw")
                values = (
                    "",
                    str(row.get("account_id") or "default"),
                    status,
                    f"{int(sold_price):,}원" if sold_price is not None else "—",
                    str(row.get("title") or "—"),
                    f"{int(row.get('comment_count') or 0):,}",
                    str(row.get("winning_or_last_comment") or "—"),
                    matched_sku_title or matched_sku_id or "—",
                    rationale or "미매칭",
                    self._band_date_for_row(row),
                )
                background = _BAND_STATUS_BACKGROUNDS.get(status)
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if background is not None:
                        item.setBackground(background)
                    if column == 0:
                        item.setFlags(
                            Qt.ItemFlag.ItemIsUserCheckable
                            if permanently_confirmed
                            else Qt.ItemFlag.ItemIsEnabled
                            | Qt.ItemFlag.ItemIsUserCheckable
                        )
                        item.setCheckState(
                            Qt.CheckState.Checked
                            if status == "낙찰 확정" and matched_sku_id
                            else Qt.CheckState.Unchecked
                        )
                        item.setData(Qt.ItemDataRole.UserRole, matched_sku_id)
                        item.setData(
                            Qt.ItemDataRole.UserRole + 1,
                            str(row.get("post_url") or ""),
                        )
                        item.setData(
                            Qt.ItemDataRole.UserRole + 2,
                            str(row.get("account_id") or "default"),
                        )
                        item.setData(Qt.ItemDataRole.UserRole + 3, dict(row))
                    if column == 7 and matched_sku_id:
                        item.setIcon(
                            thumbnail_icon_cache().icon(
                                str(row.get("matched_sku_thumbnail") or "") or None,
                                QSize(48, 48),
                            )
                        )
                    if column in {3, 5}:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    if column in {4, 6, 8, 9}:
                        item.setToolTip(value)
                    self.band_sold_table.setItem(row_index, column, item)
                self.band_sold_table.setRowHeight(row_index, 56)
        finally:
            self.band_sold_table.blockSignals(False)

    def _refresh_band_date_combo(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        date_counts: dict[str, int] = {}
        for row in rows:
            date = self._band_date_for_row(row)
            if (
                len(date) == 10
                and date[4] == "-"
                and date[7] == "-"
                and date[:4].isdigit()
                and date[5:7].isdigit()
                and date[8:].isdigit()
            ):
                date_counts[date] = date_counts.get(date, 0) + 1
        selected_date = self._band_date_filter
        self.band_date_combo.blockSignals(True)
        try:
            self.band_date_combo.clear()
            self.band_date_combo.addItem("전체 날짜", "")
            for date in sorted(date_counts, reverse=True):
                self.band_date_combo.addItem(
                    f"{date} ({date_counts[date]:,}건)", date
                )
            selected_index = self.band_date_combo.findData(selected_date)
            if selected_date and selected_index < 0:
                self._band_date_filter = ""
                selected_index = 0
            self.band_date_combo.setCurrentIndex(max(0, selected_index))
        finally:
            self.band_date_combo.blockSignals(False)
        self._sync_band_daily_selection()

    def _update_band_status_counts(self) -> None:
        counts = {
            status: sum(
                1 for row in self._band_all_rows
                if str(row.get("status_label") or "진행중") == status
            )
            for status in ("낙찰 확정", "입찰 후보", "판매확정 완료")
        }
        counts["ALL"] = len(self._band_all_rows)
        for status, button in self.band_status_filter_buttons.items():
            button.setText(
                f"{self._band_status_filter_labels[status]} ({counts[status]:,})"
            )
        self.band_summary_label.setText(
            f"낙찰 확정(대기) {counts['낙찰 확정']:,}건 · "
            f"입찰 후보 {counts['입찰 후보']:,}건 · "
            f"판매확정 완료 {counts['판매확정 완료']:,}건 · "
            f"전체 {counts['ALL']:,}건"
        )

    def _on_band_status_filter_clicked(self, button_id: int) -> None:
        if 0 <= button_id < len(self._band_status_filter_values):
            self._band_status_filter = self._band_status_filter_values[button_id]
            self._apply_band_filters()

    def _on_band_date_combo_changed(self, _index: int) -> None:
        self._band_date_filter = str(self.band_date_combo.currentData() or "")
        self._sync_band_daily_selection()
        self._apply_band_filters()

    def _on_band_match_scope_changed(self, _index: int) -> None:
        self._band_match_scope = str(
            self.band_match_scope_combo.currentData() or "ALL"
        )
        self._apply_band_filters()

    def _sync_band_daily_selection(self) -> None:
        self.band_daily_table.clearSelection()
        if not self._band_date_filter:
            return
        for row_index in range(self.band_daily_table.rowCount()):
            date_item = self.band_daily_table.item(row_index, 0)
            if date_item is None:
                continue
            date = str(date_item.data(Qt.ItemDataRole.UserRole) or date_item.text())
            if date == self._band_date_filter:
                self.band_daily_table.selectRow(row_index)
                self.band_daily_table.setCurrentCell(row_index, 0)
                return

    def _apply_band_filters(self) -> None:
        self._update_band_status_counts()
        filtered = self._band_all_rows
        if self._band_status_filter != "ALL":
            filtered = [
                row
                for row in filtered
                if str(row.get("status_label") or "진행중")
                == self._band_status_filter
            ]
        if self._band_date_filter:
            filtered = [
                row
                for row in filtered
                if self._band_date_for_row(row) == self._band_date_filter
            ]
        if self._band_match_scope == "MATCHED":
            filtered = [row for row in filtered if row.get("matched_sku_id")]
        elif self._band_match_scope == "BAND_ONLY":
            filtered = [row for row in filtered if not row.get("matched_sku_id")]
        self._render_band_sold_rows(filtered)

    def _toggle_band_select_all_visible(self, checked: bool) -> None:
        for row in range(self.band_sold_table.rowCount()):
            checkbox = self.band_sold_table.item(row, 0)
            if checkbox is None:
                continue
            flags = checkbox.flags()
            if not flags & Qt.ItemFlag.ItemIsEnabled or not flags & Qt.ItemFlag.ItemIsUserCheckable:
                continue
            checkbox.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )

    def _refresh_band_daily_table(
        self, rows: Sequence[Mapping[str, Any]]
    ) -> None:
        """Rebuild the date settlement table and cumulative total label."""
        from nnos.services.cashflow_service import summarize_band_sales_by_date

        summary = summarize_band_sales_by_date(rows)
        self.band_sales_total_label.setText(
            f"누적 판매 {summary['total_sold_count']:,}건 "
            f"(낙찰 확정 {summary['total_confirmed_count']:,}건 · "
            f"입찰 후보 {summary['total_bid_candidate_count']:,}건) · "
            f"누적 판매금액 ₩{summary['total_amount_krw']:,}"
        )
        groups = summary["dates"]
        self.band_daily_table.blockSignals(True)
        try:
            self.band_daily_table.setRowCount(len(groups))
            for row_index, group in enumerate(groups):
                values = (
                    str(group["date"]),
                    f"{int(group['sold_count']):,}",
                    f"{int(group['confirmed_count']):,}",
                    f"{int(group['bid_candidate_count']):,}",
                    f"₩{int(group['total_amount_krw']):,}",
                    str(group["items_summary"]),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    if column == 0:
                        item.setData(
                            Qt.ItemDataRole.UserRole, str(group["date"])
                        )
                    if column in {1, 2, 3, 4}:
                        item.setTextAlignment(
                            Qt.AlignmentFlag.AlignRight
                            | Qt.AlignmentFlag.AlignVCenter
                        )
                    if column in {4, 5}:
                        item.setToolTip(value)
                    self.band_daily_table.setItem(row_index, column, item)
                self.band_daily_table.setRowHeight(row_index, 28)
        finally:
            self.band_daily_table.blockSignals(False)

    @staticmethod
    def _band_date_for_row(row: Mapping[str, Any]) -> str:
        posted_at = str(row.get("posted_at") or "").strip()
        return posted_at[:10] if posted_at else "날짜 미상"

    def _on_band_daily_date_clicked(self, row: int, _column: int) -> None:
        date_item = self.band_daily_table.item(row, 0)
        if date_item is None:
            return
        selected_date = str(
            date_item.data(Qt.ItemDataRole.UserRole) or date_item.text()
        )
        combo_index = self.band_date_combo.findData(selected_date)
        if combo_index < 0:
            return
        self.band_date_combo.setCurrentIndex(combo_index)
        self._apply_band_filters()

    def _clear_band_date_filter(self) -> None:
        self.band_daily_table.clearSelection()
        if self.band_date_combo.currentIndex() != 0:
            self.band_date_combo.setCurrentIndex(0)
        else:
            self._band_date_filter = ""
            self._apply_band_filters()

    def _show_band_settlement(self) -> None:
        """Show and copy settlements for confirmed rows currently on screen."""
        from PyQt6.QtWidgets import QApplication

        from nnos.services.band_settlement_service import (
            build_buyer_settlement_groups,
            build_settlement_summary_text,
        )

        visible_rows: list[dict[str, Any]] = []
        for index in range(self.band_sold_table.rowCount()):
            item = self.band_sold_table.item(index, 0)
            row_data = item.data(Qt.ItemDataRole.UserRole + 3) if item else None
            if not isinstance(row_data, Mapping):
                continue
            row = dict(row_data)
            status = str(row.get("status_label") or "")
            # A displayed auction winner is confirmed for settlement, even when
            # it has not yet been persisted as is_sold in the ledger.
            row["confirmed"] = bool(
                row.get("is_sold") or status in {"낙찰 확정", "판매확정 완료"}
            )
            visible_rows.append(row)

        profile_name = "다미네옷가게" if self.store_profile_id == "damine" else "나인티나인"
        groups = build_buyer_settlement_groups(
            visible_rows,
            store_name=profile_name,
        )
        if not groups:
            QMessageBox.information(self, "합배송 정산표", "현재 표시된 확정 판매가 없습니다.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle("밴드 낙찰자별 합배송 정산표")
        dialog.resize(760, 620)
        layout = QVBoxLayout(dialog)
        scroll = QScrollArea(dialog)
        scroll.setWidgetResizable(True)
        content = QWidget(scroll)
        content_layout = QVBoxLayout(content)
        for group in groups:
            box = QGroupBox(f"@{group.buyer_nickname} · {group.item_count}건", content)
            box_layout = QVBoxLayout(box)
            totals = QLabel(
                f"상품 합계 ₩{group.subtotal_krw:,} · "
                f"배송비 ₩{group.shipping_fee_krw:,} · "
                f"총 입금액 ₩{group.total_krw:,}"
            )
            box_layout.addWidget(totals)
            table = QTableWidget(len(group.items), 3, box)
            table.setHorizontalHeaderLabels(("상품", "단가", "게시일"))
            table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
            table.setMaximumHeight(min(150, 34 + 30 * len(group.items)))
            for row_index, item in enumerate(group.items):
                table.setItem(row_index, 0, QTableWidgetItem(item.title))
                table.setItem(row_index, 1, QTableWidgetItem(f"₩{item.sold_price_krw:,}"))
                table.setItem(row_index, 2, QTableWidgetItem(item.posted_date or "—"))
            table.horizontalHeader().setStretchLastSection(True)
            box_layout.addWidget(table)
            copy_button = QPushButton("안내문 복사", box)
            copy_status = QLabel("")
            copy_row = QHBoxLayout()
            copy_row.addWidget(copy_button)
            copy_row.addWidget(copy_status)
            copy_row.addStretch(1)
            box_layout.addLayout(copy_row)

            def copy_notice(
                notice: str = group.notice_text,
                status_label: QLabel = copy_status,
            ) -> None:
                QApplication.clipboard().setText(notice)
                status_label.setText("복사 완료")

            copy_button.clicked.connect(copy_notice)
            content_layout.addWidget(box)
        content_layout.addStretch(1)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        footer = QHBoxLayout()
        copy_all = QPushButton("전체 정산표 복사", dialog)
        summary_status = QLabel("")

        def copy_summary() -> None:
            QApplication.clipboard().setText(build_settlement_summary_text(groups))
            summary_status.setText("복사 완료")

        copy_all.clicked.connect(copy_summary)
        footer.addWidget(copy_all)
        footer.addWidget(summary_status)
        footer.addStretch(1)
        close_button = QPushButton("닫기", dialog)
        close_button.clicked.connect(dialog.accept)
        footer.addWidget(close_button)
        layout.addLayout(footer)
        dialog.exec()

    def _apply_band_scan_result(self, result: object) -> None:
        raw_rows: object = None
        if isinstance(result, Mapping):
            raw_rows = result.get("rows")
        elif isinstance(result, (list, tuple)):
            raw_rows = result
        rows = (
            [dict(row) for row in raw_rows if isinstance(row, Mapping)]
            if isinstance(raw_rows, (list, tuple))
            else []
        )
        if (
            self.session_tabs.indexOf(self.band_session_tab) >= 0
            and self.session_tabs.currentWidget() is not self.band_session_tab
        ):
            self.session_tabs.setCurrentIndex(2)
        self._band_scan_rows = rows
        self._render_band_rows(rows)

    @staticmethod
    def _match_band_post(
        title: str,
        brand: str,
        size: str,
        skus: Sequence[tuple[str, str, str, str]],
    ) -> tuple[str, str]:
        normalized_title = normalize_exact_match_title(title)
        if not normalized_title and not brand:
            return "", "미매칭"
        fallback: tuple[str, str] | None = None
        for sku_id, sku_title, sku_brand, sku_size in skus:
            if not strict_brand_and_size_compatible(
                brand, title, size, sku_brand, sku_title, sku_size
            ):
                continue
            if normalized_title and normalized_title == sku_title:
                return sku_id, "게시물 제목 완전 일치"
            post_brands = normalized_brand_evidence(brand, title)
            sku_brands = normalized_brand_evidence(sku_brand, sku_title)
            same_brand = bool(post_brands.intersection(sku_brands)) or bool(
                brand and sku_brand and brand == sku_brand
            )
            if same_brand:
                if size and size == sku_size:
                    fallback = fallback or (sku_id, "브랜드·사이즈 일치")
                elif normalized_title and sku_title and (
                    normalized_title in sku_title or sku_title in normalized_title
                ):
                    fallback = fallback or (sku_id, "브랜드·제목 포함 일치")
        return fallback or ("", "미매칭")

    def _scan_band_sales(self) -> None:
        if self._task is not None:
            QMessageBox.information(
                self,
                "작업 진행 중",
                "현재 작업이 끝난 뒤 다시 시도해 주세요.",
            )
            return
        command = self._command("scan_band_own_posts_with_matches")
        if command is None:
            command = self._command("find_band_sold_match_candidates")
            if command is None:
                QMessageBox.warning(
                    self,
                    "서비스 미연결",
                    "밴드 판매완료 스캔 서비스가 연결되지 않았습니다.",
                )
                return
            self._launch(
                "밴드 판매완료 스캔 중…",
                lambda report: command(
                    progress_callback=report,
                    background=bool(
                        getattr(self._runtime, "chrome_background_mode", False)
                    ),
                ),
                session_context=("band", "default"),
            )
            return
        background = bool(getattr(self._runtime, "chrome_background_mode", False))
        title = (
            "밴드 판매완료 스캔 중… (숨김)"
            if background
            else "밴드 판매완료 스캔 중… (크롬 표시)"
        )
        self.progress.setFormat(title)
        self.task_progress.emit(0, 0, title)
        self._start_task(
            _MatrixTask(
                lambda report: command(
                    days=30, background=background, progress_callback=report
                ),
                self,
            ),
            "band_scan",
            session_context=("band", "default"),
        )

    def _run_band_comment_permission(self, target_label: str) -> None:
        """Immediately switch the Damine Band comment permission."""
        if self.store_profile_id != "damine":
            return
        if self._task is not None:
            QMessageBox.information(
                self, "작업 진행 중", "현재 작업이 끝난 뒤 다시 시도해 주세요."
            )
            return
        command = self._command("set_band_comment_permission")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "밴드 댓글 권한 서비스가 연결되지 않았습니다."
            )
            return
        background = bool(getattr(self._runtime, "chrome_background_mode", False))
        mode = "블라인드" if background else "크롬 표시"
        title = f"밴드 댓글 권한 변경 중… ({target_label} · {mode})"
        self.band_permission_status_label.setText(title)
        self.progress.setFormat(title)
        self.task_progress.emit(0, 0, title)
        self._start_task(
            _MatrixTask(
                lambda _report: command(target_label, background=background),
                self,
            ),
            "band_permission",
            session_context=("band", "default"),
        )

    def _confirm_selected_band_sales(self) -> None:
        matched: list[SimpleNamespace] = []
        band_only: list[tuple[str, int]] = []
        for row in range(self.band_sold_table.rowCount()):
            check = self.band_sold_table.item(row, 0)
            if check is None or check.checkState() != Qt.CheckState.Checked:
                continue
            sku_id = str(check.data(Qt.ItemDataRole.UserRole) or "")
            row_data = check.data(Qt.ItemDataRole.UserRole + 3)
            if not isinstance(row_data, Mapping):
                continue
            post_url = str(check.data(Qt.ItemDataRole.UserRole + 1) or "")
            if not post_url:
                continue
            sold_price = int(row_data.get("sold_price_krw") or 0)
            if sku_id:
                matched.append(
                    SimpleNamespace(
                        sku_id=sku_id,
                        account_id=str(
                            check.data(Qt.ItemDataRole.UserRole + 2) or "default"
                        ),
                        post_url=post_url,
                        sold_price_krw=sold_price,
                    )
                )
            else:
                band_only.append(
                    (post_url, sold_price or int(row_data.get("list_price_krw") or 0))
                )
        if not matched and not band_only:
            QMessageBox.information(
                self,
                "판매 확정",
                "먼저 판매 확정할 밴드 행을 선택해 주세요.",
            )
            return
        answer = QMessageBox.question(
            self,
            "밴드 판매 확정",
            f"매칭된 {len(matched)}건은 OS SOLD(band) 처리 후 번개장터 상품을 숨기고, "
            f"밴드 단독 {len(band_only)}건은 밴드 판매 기록으로 저장합니다.\n"
            "밴드 게시글은 수정·삭제하지 않습니다.\n\n계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        command = self._command("confirm_band_sold_match_candidates")
        if matched and command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "밴드 판매 확정 서비스가 연결되지 않았습니다.",
            )
            return
        self._band_scan_rows = []

        def confirm_sales(report: Callable[[int, int, str], None]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            if matched and command is not None:
                result["matched"] = command(matched, progress_callback=report)
            if band_only:
                result["band_only_confirmed"] = self._repo.confirm_band_solo_sales(
                    band_only
                )
            return result

        self._launch(
            "선택 판매 확정 처리 중…",
            confirm_sales,
        )

"""Bunjang cashflow table rendering, KPI, and inline price/cost edit mixin."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace

from PyQt6.QtCore import QSize, Qt
from PyQt6.QtWidgets import (
    QTableWidgetItem,
)

from nnos.hud.thumbnail_cache import thumbnail_icon_cache
from nnos.hud.widgets.design_system import (
    set_label_tone,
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



class CashflowTableMixin:
    def _render_table(self) -> None:
        policy = self.current_policy()
        self._updating_table = True
        updates_enabled = self.table.updatesEnabled()
        signals_blocked = self.table.signalsBlocked()
        sorting_enabled = self.table.isSortingEnabled()
        try:
            self.table.setUpdatesEnabled(False)
            self.table.blockSignals(True)
            self.table.setSortingEnabled(False)
            self.table.setRowCount(0)
            self.table.setRowCount(len(self._candidates))
            for row, candidate in enumerate(self._candidates):
                self._render_row(row, candidate, policy=policy)
        finally:
            self.table.setSortingEnabled(sorting_enabled)
            self.table.blockSignals(signals_blocked)
            self.table.setUpdatesEnabled(updates_enabled)
            self._updating_table = False


    def _render_row(
        self, row: int, candidate: CashflowCandidate, *, policy: CashflowPolicy
    ) -> None:
        check = QTableWidgetItem()
        check.setFlags(
            Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable
        )
        check.setCheckState(
            Qt.CheckState.Checked
            if candidate.sku_id in self._selected_ids
            else Qt.CheckState.Unchecked
        )
        self.table.setItem(row, _COL_CHECK, check)

        bunjang, _band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        values: tuple[tuple[int, str], ...] = (
            (_COL_SKU, candidate.sku_id),
            (_COL_TITLE, candidate.title),
            (_COL_BRAND, candidate.brand),
            (_COL_SIZE, candidate.size),
            (_COL_TIER, _TIER_LABELS.get(candidate.market_tier, candidate.market_tier)),
            (_COL_COST, _fmt_krw(candidate.sourcing_cost_krw)),
            (
                _COL_WEIGHT_COST,
                (
                    f"{candidate.estimated_weight_kg:g}kg · "
                    f"{_fmt_krw(candidate.effective_cost_krw)}원"
                ),
            ),
            (_COL_CURRENT, _fmt_krw(candidate.current_price_krw)),
            (_COL_BUNJANG, _fmt_krw(bunjang) if candidate.bunjang_eligible and bunjang else "-"),
            (_COL_FLOOR, _fmt_krw(candidate.bunjang_floor_krw)),
            (_COL_PROFIT, self._profit_text(candidate, bunjang)),
            (_COL_LIQUIDITY, str(candidate.liquidity_score)),
            (_COL_RATIONALE, candidate.ai_price_rationale),
        )
        for column, text in values:
            item = QTableWidgetItem(text)
            if column == _COL_TITLE and candidate.thumbnail_path:
                item.setIcon(
                    thumbnail_icon_cache().icon(candidate.thumbnail_path, QSize(48, 48))
                )
            if column not in {
                _COL_COST,
                _COL_BUNJANG,
            }:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
            if column in {_COL_COST, _COL_BUNJANG}:
                item.setTextAlignment(
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                )
            if column == _COL_BUNJANG and not candidate.bunjang_eligible:
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                item.setForeground(Qt.GlobalColor.gray)
            if column == _COL_WEIGHT_COST:
                item.setToolTip(
                    "실사입가가 없으면 추정무게 × "
                    f"{policy.cost_per_kg_krw:,}원/kg으로 자동 산출합니다."
                )
            if column == _COL_FLOOR:
                item.setToolTip(
                    "번개페이 수수료 6% + 최소마진 + kg 원가를 전액 방어하는 하한입니다."
                )
            if column in {_COL_BUNJANG, _COL_RATIONALE}:
                item.setToolTip(candidate.ai_price_rationale)
            self.table.setItem(row, column, item)

        self._paint_price_guards(row, candidate, bunjang)
        self.table.setRowHeight(row, 56)


    @staticmethod
    def _profit_text(
        candidate: CashflowCandidate,
        bunjang: int | None,
    ) -> str:
        if not candidate.bunjang_eligible or bunjang is None:
            return "-"
        if not candidate.cost_known and candidate.effective_cost_krw <= 0:
            return "사입가 미입력"
        net = int(round(bunjang * (1 - 0.06)))
        return _fmt_krw(net - candidate.effective_cost_krw)


    def _paint_price_guards(
        self,
        row: int,
        candidate: CashflowCandidate,
        bunjang: int | None,
    ) -> None:
        item = self.table.item(row, _COL_BUNJANG)
        if item is None:
            return
        if not candidate.bunjang_eligible:
            item.setForeground(Qt.GlobalColor.gray)
            return
        if bunjang is not None and bunjang < candidate.bunjang_floor_krw:
            item.setForeground(Qt.GlobalColor.red)
            item.setToolTip(
                f"최저 방어가 {candidate.bunjang_floor_krw:,}원 미만입니다. "
                "손실 가드를 해제해야 반영됩니다."
            )
        else:
            item.setForeground(Qt.GlobalColor.white)
            item.setToolTip(f"최저 방어가 {candidate.bunjang_floor_krw:,}원")


    def _update_kpis(self) -> None:
        candidates = [item for item in self._candidates if item.bunjang_eligible]
        prices = [self._effective_prices(item)[0] for item in candidates]
        cash = sum(int(price or 0) for price in prices)
        profits = [
            int(round(price * 0.94)) - item.effective_cost_krw
            for item, price in zip(candidates, prices, strict=False)
            if price is not None
        ]
        liquidity = (
            sum(item.liquidity_score for item in candidates) / len(candidates)
            if candidates
            else 0.0
        )
        self.kpi_target_value.setText(f"{len(candidates):,}건")
        self.kpi_cash_value.setText(f"₩{cash:,}")
        self.kpi_profit_value.setText(f"₩{sum(profits):,}" if profits else "-")
        set_label_tone(
            self.kpi_profit_value,
            "positive" if sum(profits) >= 0 else "negative",
        )
        self.kpi_liquidity_value.setText(f"{liquidity:.1f}")
        set_label_tone(
            self.kpi_cash_value, "positive" if cash else "warning"
        )
        band_items = self.selected_band_candidates()
        batch = band_items[:60]
        band_total = sum(
            int(
                item.recommended_auction_start_krw
                or item.recommended_band_price_krw
                or 0
            )
            for item in batch
        )
        self.band_kpi_pool_value.setText(f"{len(self._band_candidates):,}건")
        self.band_kpi_batch_value.setText(f"{len(batch):,}건")
        self.band_kpi_total_value.setText(f"₩{band_total:,}")


    def _effective_prices(
        self, candidate: CashflowCandidate
    ) -> tuple[int | None, int | None]:
        bunjang, band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        return bunjang, band


    def _set_all_checked(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self._updating_table = True
        try:
            for row in range(self.table.rowCount()):
                item = self.table.item(row, _COL_CHECK)
                if item is not None:
                    item.setCheckState(state)
        finally:
            self._updating_table = False
        self._sync_selection()


    def _sync_selection(self) -> None:
        selected: set[str] = set()
        for row in range(self.table.rowCount()):
            check = self.table.item(row, _COL_CHECK)
            sku_id_item = self.table.item(row, _COL_SKU)
            if (
                check is not None
                and sku_id_item is not None
                and check.checkState() == Qt.CheckState.Checked
            ):
                selected.add(sku_id_item.text())
        self._selected_ids = selected
        self._update_kpis()


    def _on_cell_changed(self, row: int, column: int) -> None:
        if self._updating_table:
            return
        sku_item = self.table.item(row, _COL_SKU)
        if sku_item is None:
            return
        sku_id = sku_item.text()
        candidate = self._candidate_by_id.get(sku_id)
        if column == _COL_CHECK:
            self._sync_selection()
            return
        if candidate is None:
            return
        if column == _COL_COST:
            self._edit_cost(row, candidate)
            return
        if column == _COL_BUNJANG:
            if not candidate.bunjang_eligible:
                self._render_table()
                return
            self._edit_price(row, candidate, column)


    def _edit_cost(self, row: int, candidate: CashflowCandidate) -> None:
        item = self.table.item(row, _COL_COST)
        value = _parse_krw(item.text()) if item is not None else None
        if value is None or value < 0:
            self.status_message.emit("사입가는 0원 이상의 정수 KRW여야 합니다.")
            self._render_table()
            return
        if value == candidate.sourcing_cost_krw:
            return
        updater = getattr(
            self._runtime, "update_cashflow_sourcing_cost", None
        )
        try:
            if callable(updater):
                updater(candidate.sku_id, value)
            else:
                self._service.update_sourcing_cost(candidate.sku_id, value)
        except Exception as exc:
            self.status_message.emit(f"사입가 저장 실패: {exc}")
            self._render_table()
            return
        self._price_overrides.pop(candidate.sku_id, None)
        self.reload()
        self.status_message.emit(f"사입가 저장 완료 · {candidate.sku_id} · {value:,}원")


    def _edit_price(
        self, row: int, candidate: CashflowCandidate, column: int
    ) -> None:
        item = self.table.item(row, column)
        value = _parse_krw(item.text()) if item is not None else None
        if value is None or value <= 0:
            self.status_message.emit("급매가는 양의 정수 KRW여야 합니다.")
            self._render_table()
            return
        floor = candidate.bunjang_floor_krw
        if self.floor_guard.isChecked() and value < floor:
            self.status_message.emit(
                f"손해 방지 가드: {floor:,}원 미만 급매가는 적용할 수 없습니다."
            )
            self._render_table()
            return
        current_bunjang, current_band = self._price_overrides.get(
            candidate.sku_id,
            (
                candidate.recommended_bunjang_price_krw,
                candidate.recommended_band_price_krw,
            ),
        )
        bunjang = value if column == _COL_BUNJANG else current_bunjang
        band = current_band
        self._price_overrides[candidate.sku_id] = (bunjang, band)
        self._updating_table = True
        try:
            self.table.item(row, _COL_BUNJANG).setText(_fmt_krw(bunjang or 0))
            profit = self.table.item(row, _COL_PROFIT)
            if profit is not None:
                profit.setText(self._profit_text(candidate, bunjang))
            self._paint_price_guards(row, candidate, bunjang)
        finally:
            self._updating_table = False
        self._render_band_table()
        self._update_kpis()


    def selected_candidates(self) -> list[CashflowCandidate]:
        result: list[CashflowCandidate] = []
        for candidate in self._candidates:
            if candidate.sku_id not in self._selected_ids:
                continue
            bunjang, band = self._price_overrides.get(
                candidate.sku_id,
                (
                    candidate.recommended_bunjang_price_krw,
                    candidate.recommended_band_price_krw,
                ),
            )
            result.append(
                replace(
                    candidate,
                    recommended_bunjang_price_krw=bunjang,
                    recommended_band_price_krw=band,
                )
            )
        return result

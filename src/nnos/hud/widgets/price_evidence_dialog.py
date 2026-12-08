"""Detailed, read-only explanation of a saved product price recommendation."""

from __future__ import annotations

from collections.abc import Mapping

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QDialogButtonBox,
    QHeaderView,
    QLabel,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import status_label

_PLATFORM_LABELS = {
    "bunjang": "번개장터",
    "karrot": "당근",
    "joongna": "중고나라",
    "fruitsfamily": "후루츠패밀리",
}
_TIER_LABELS = {
    "NON_MAINSTREAM": "비주류",
    "MAINSTREAM": "주류",
    "HIGH_END": "고가",
}
_SEASON_LABELS = {"PEAK": "제철", "SHOULDER": "환절기", "OFF_SEASON": "역시즌"}


def _money(value: object) -> str:
    if isinstance(value, int | float) and not isinstance(value, bool) and value > 0:
        return f"{round(value):,}원"
    return "-"


def _number(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else 0


def _similarity(value: object) -> float | None:
    if isinstance(value, int | float) and not isinstance(value, bool):
        return min(1.0, max(0.0, float(value)))
    return None


def _platform(value: object) -> str:
    text = str(value or "")
    return _PLATFORM_LABELS.get(text, text or "미확인")


class PriceEvidenceDialog(QDialog):
    """Render stored market evidence and the exact pricing-engine stages."""

    def __init__(self, evidence: Mapping[str, object], parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("priceEvidenceDialog")
        self.setWindowTitle("가격 산정 근거 상세")
        self.resize(1_020, 760)
        self.setStyleSheet(
            "QDialog#priceEvidenceDialog { background: #171719; color: #ededf0; }"
            "QLabel { color: #dedee2; }"
            "QLabel#evidenceSection { color: #ffffff; font-size: 14px; font-weight: 600; "
            "padding-top: 4px; }"
            "QLabel#evidenceSummary { background: #222226; border: 1px solid #35353b; "
            "border-radius: 7px; padding: 10px; color: #d0d0d6; }"
            "QTableWidget { background: #1e1e22; alternate-background-color: #242429; "
            "color: #e5e5e9; gridline-color: #38383e; border: 1px solid #38383e; }"
            "QHeaderView::section { background: #29292f; color: #c9c9d0; padding: 6px; "
            "border: 0; border-right: 1px solid #3a3a40; }"
            "QDialogButtonBox QPushButton { min-width: 88px; padding: 6px 12px; }"
        )
        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 14)
        root.setSpacing(8)

        summary_title = QLabel("핵심 요약")
        summary_title.setObjectName("evidenceSection")
        root.addWidget(summary_title)
        self.summary_label = QLabel(self._summary_text(evidence))
        self.summary_label.setObjectName("evidenceSummary")
        self.summary_label.setWordWrap(True)
        root.addWidget(self.summary_label)

        steps_title = QLabel("단계별 산출 공식")
        steps_title.setObjectName("evidenceSection")
        root.addWidget(steps_title)
        self.steps_table = QTableWidget(0, 3)
        self.steps_table.setObjectName("pricingStepsTable")
        self.steps_table.setHorizontalHeaderLabels(["단계", "적용 근거", "산출 금액"])
        steps_vertical_header = self.steps_table.verticalHeader()
        if steps_vertical_header is not None:
            steps_vertical_header.setVisible(False)
        self.steps_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.steps_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.steps_table.setAlternatingRowColors(True)
        steps_header = self.steps_table.horizontalHeader()
        if steps_header is not None:
            steps_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            steps_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
            steps_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._fill_steps(evidence)
        root.addWidget(self.steps_table, 2)

        comparables_title = QLabel("실제 참고된 시세 매물")
        comparables_title.setObjectName("evidenceSection")
        root.addWidget(comparables_title)
        self.comparables_table = QTableWidget(0, 6)
        self.comparables_table.setObjectName("priceComparablesTable")
        self.comparables_table.setHorizontalHeaderLabels(
            ["플랫폼", "상태", "가격", "상품명", "시각%", "의미%"]
        )
        comparables_vertical_header = self.comparables_table.verticalHeader()
        if comparables_vertical_header is not None:
            comparables_vertical_header.setVisible(False)
        self.comparables_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.comparables_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.comparables_table.setAlternatingRowColors(True)
        comparables_header = self.comparables_table.horizontalHeader()
        if comparables_header is not None:
            comparables_header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            comparables_header.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            comparables_header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            comparables_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            comparables_header.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            comparables_header.setSectionResizeMode(5, QHeaderView.ResizeMode.ResizeToContents)
        self._fill_comparables(evidence)
        self.comparables_table.itemDoubleClicked.connect(self._open_comparable)
        root.addWidget(self.comparables_table, 3)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(self.accept)
        root.addWidget(buttons)

    @staticmethod
    def _summary_text(evidence: Mapping[str, object]) -> str:
        platforms_value = evidence.get("platforms_used")
        platforms = (
            [_platform(value) for value in platforms_value]
            if isinstance(platforms_value, list | tuple)
            else []
        )
        signals_value = evidence.get("condition_signals")
        signals = (
            [str(value) for value in signals_value if str(value).strip()]
            if isinstance(signals_value, list | tuple)
            else []
        )
        tier = _TIER_LABELS.get(str(evidence.get("market_tier") or ""), "미분류")
        season = _SEASON_LABELS.get(str(evidence.get("season_status") or ""), "미확인")
        source = str(evidence.get("source") or "")
        source_label = "글로벌 AI" if source == "global_ai_fallback" else " · ".join(platforms)
        if not source_label:
            source_label = "미확인"
        sample_count = _number(evidence.get("sample_count"))
        sold_count = _number(evidence.get("sold_count"))
        judge_applied = evidence.get("ai_judge_applied") is True
        judge_candidates = _number(evidence.get("ai_judge_candidate_count"))
        judge_kept = _number(evidence.get("ai_judge_kept_count"))
        judge_rejected = _number(evidence.get("ai_judge_rejected_count"))
        raw_judge_status = str(evidence.get("ai_judge_status") or "")
        judge_status = status_label(raw_judge_status) if raw_judge_status else "검수 결과 없음"
        judge_summary = (
            f"AI 매물 검수: 후보 {judge_candidates}건 → 동급 {judge_kept}건 채택 "
            f"(오매칭 {judge_rejected}건 제거)"
            if judge_applied
            else f"AI 매물 검수: 미적용 ({judge_status}) · 프로그램 후보 유지 {judge_candidates}건"
        )
        web_anchor_invoked = evidence.get("web_anchor_invoked") is True
        web_anchor_value = evidence.get("web_anchor")
        web_anchor = web_anchor_value if isinstance(web_anchor_value, Mapping) else {}
        web_source_values = web_anchor.get("sources")
        web_source_names = (
            [
                str(item.get("title") or "").strip()
                for item in web_source_values
                if isinstance(item, Mapping) and str(item.get("title") or "").strip()
            ]
            if isinstance(web_source_values, list | tuple)
            else []
        )
        web_anchor_summary = (
            "웹검색 실측 앵커: "
            "정가 "
            f"{_money(web_anchor.get('retail_price_krw') or web_anchor.get('resale_new_krw'))} · "
            f"중고 실측 {_money(web_anchor.get('used_mid_krw'))} "
            f"({', '.join(web_source_names) if web_source_names else '확인된 출처 없음'})"
            if web_anchor_invoked
            else ""
        )
        recent_count = _number(evidence.get("recent_sold_count"))
        warehouse_count = _number(evidence.get("warehouse_sample_count"))
        warehouse_sold_count = _number(evidence.get("warehouse_sold_count"))
        visual_reranked = evidence.get("visual_reranked") is True
        visual_matches = _number(evidence.get("visual_matched_count"))
        avg_similarity = evidence.get("avg_visual_similarity")
        visual_summary = (
            "시각 유사도 리랭킹 적용 "
            f"(매칭 {visual_matches}건 · 평균 유사도 "
            f"{float(avg_similarity) * 100:.0f}%)"
            if visual_reranked
            and isinstance(avg_similarity, int | float)
            and not isinstance(avg_similarity, bool)
            else "시각 유사도 리랭킹 미적용"
        )
        semantic_applied = evidence.get("semantic_reranked") is True
        semantic_count = _number(evidence.get("semantic_matched_count"))
        semantic_average = _similarity(evidence.get("avg_semantic_similarity"))
        semantic_summary = (
            "로컬 AI 의미 리랭킹: 적용 "
            f"(매칭 {semantic_count}건 · 평균 의미일치도 {semantic_average * 100:.0f}%)"
            if semantic_applied and semantic_average is not None
            else "로컬 AI 의미 리랭킹: 미적용"
        )
        raw_ask_ratio = evidence.get("ask_to_sold_ratio")
        ask_ratio_text = (
            f"{float(raw_ask_ratio) * 100:.1f}%"
            if isinstance(raw_ask_ratio, int | float) and not isinstance(raw_ask_ratio, bool)
            else "표본 부족"
        )
        distribution = " · ".join(
            _money(evidence.get(key))
            for key in ("min_krw", "p25_krw", "p50_krw", "p75_krw", "max_krw")
        )
        condition = str(evidence.get("condition_grade") or "미확인")
        visual_grade = str(evidence.get("visual_condition_grade") or "미확인")
        signal_text = " · ".join(signals) if signals else "기록 없음"
        query = str(evidence.get("query") or "검색어 없음")
        return "\n".join(
            (
                f"최종 추천가: {_money(evidence.get('recommended_krw'))}  ·  검색 쿼리: {query}",
                f"사용 플랫폼: {source_label}  ·  표본 {sample_count}건 / "
                f"판매완료 {sold_count}건 / 최근 90일 {recent_count}건",
                judge_summary,
                *([web_anchor_summary] if web_anchor_summary else []),
                f"로컬 웨어하우스 축적 표본 {warehouse_count}건 · 판매완료 "
                f"{warehouse_sold_count}건 · 호가대비 실거래율 {ask_ratio_text}",
                visual_summary,
                semantic_summary,
                f"시세 분포 (최저 · P25 · P50 · P75 · 최고): {distribution}",
                f"등급: {tier}  ·  상태: {condition}  ·  시각 상태: {visual_grade} "
                f"({signal_text})  ·  시즌: {season}",
                f"글로벌 AI 추정가: {_money(evidence.get('global_ai_estimated_price_krw'))}  ·  "
                f"신품 참고가: {_money(evidence.get('retail_price_krw'))}",
            )
        )

    def _fill_steps(self, evidence: Mapping[str, object]) -> None:
        raw_steps = evidence.get("pricing_steps")
        steps = (
            [step for step in raw_steps if isinstance(step, Mapping)]
            if isinstance(raw_steps, list | tuple)
            else []
        )
        if not steps:
            self.steps_table.setRowCount(1)
            self.steps_table.setSpan(0, 0, 1, 3)
            item = QTableWidgetItem("단계별 산출 공식은 해당 상품 재분석 후 표시됩니다")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.steps_table.setItem(0, 0, item)
            return
        self.steps_table.setRowCount(len(steps))
        for row, step in enumerate(steps):
            values = (
                str(step.get("stage") or ""),
                str(step.get("basis") or ""),
                _money(step.get("amount_krw")),
            )
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if column == 2:
                    item.setTextAlignment(
                        Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
                    )
                self.steps_table.setItem(row, column, item)

    def _fill_comparables(self, evidence: Mapping[str, object]) -> None:
        raw_comparables = evidence.get("comparables")
        comparables = (
            [item for item in raw_comparables if isinstance(item, Mapping)]
            if isinstance(raw_comparables, list | tuple)
            else []
        )
        comparables.sort(
            key=lambda comparable: (
                _similarity(comparable.get("visual_similarity")) is None,
                -(_similarity(comparable.get("visual_similarity")) or 0.0),
                str(comparable.get("status") or "").casefold() != "sold",
            )
        )
        if not comparables:
            self.comparables_table.setRowCount(1)
            self.comparables_table.setSpan(0, 0, 1, 6)
            item = QTableWidgetItem("상세 매물 목록은 해당 상품 재분석 후 표시됩니다")
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.comparables_table.setItem(0, 0, item)
            return
        self.comparables_table.setRowCount(len(comparables))
        for row, comparable in enumerate(comparables):
            status_raw = str(comparable.get("status") or "")
            status = (
                "판매완료"
                if status_raw.casefold() == "sold"
                else "판매중"
                if status_raw.casefold() in {"available", "selling"}
                else status_label(status_raw) if status_raw else "미확인"
            )
            raw_similarity = _similarity(comparable.get("visual_similarity"))
            similarity = (
                f"{min(100, max(0, round(float(raw_similarity) * 100)))}%"
                if raw_similarity is not None
                else "-"
            )
            raw_semantic = _similarity(comparable.get("semantic_score"))
            semantic = f"{round(float(raw_semantic) * 100)}%" if raw_semantic is not None else "-"
            values = (
                _platform(comparable.get("platform")),
                status,
                _money(comparable.get("price_krw")),
                str(comparable.get("title") or "제목 없음"),
                similarity,
                semantic,
            )
            url = str(comparable.get("url") or "")
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                if url.startswith(("https://", "http://")):
                    item.setData(Qt.ItemDataRole.UserRole, url)
                self.comparables_table.setItem(row, column, item)

    def _open_comparable(self, item: QTableWidgetItem) -> None:
        url = str(item.data(Qt.ItemDataRole.UserRole) or "")
        if url.startswith(("https://", "http://")):
            QDesktopServices.openUrl(QUrl(url))


def show_price_evidence_dialog(
    evidence: Mapping[str, object], parent: QWidget | None = None
) -> PriceEvidenceDialog:
    """Execute the evidence dialog and return it for inspection by callers/tests."""
    dialog = PriceEvidenceDialog(evidence, parent)
    dialog.exec()
    return dialog


__all__ = ["PriceEvidenceDialog", "show_price_evidence_dialog"]

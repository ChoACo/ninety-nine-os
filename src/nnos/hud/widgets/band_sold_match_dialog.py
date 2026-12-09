"""Human-confirmed visual review for BAND sold-match candidates."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

from PyQt6.QtCore import Qt
from PyQt6.QtGui import QPixmap
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from nnos.hud.theme import DARK_MONOCHROME_QSS, ERROR, MUTED, WARNING
from nnos.intelligence.band_sold_matcher import BandSoldMatchCandidate


def _image_label(path: str, alt_text: str) -> QLabel:
    label = QLabel(alt_text)
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setFixedSize(150, 150)
    label.setStyleSheet("border: 1px solid #3A3D44; border-radius: 6px; color: #8A8D95;")
    file_path = Path(path) if path else None
    if file_path is not None and file_path.is_file():
        pixmap = QPixmap(str(file_path))
        if not pixmap.isNull():
            label.setPixmap(
                pixmap.scaled(
                    146,
                    146,
                    Qt.AspectRatioMode.KeepAspectRatio,
                    Qt.TransformationMode.SmoothTransformation,
                )
            )
            label.setToolTip(str(file_path))
    return label


class BandSoldMatchDialog(QDialog):
    """Show side-by-side evidence; only explicitly checked rows are returned."""

    def __init__(
        self,
        candidates: Sequence[BandSoldMatchCandidate],
        *,
        parent: QWidget | None = None,
        confirm_callback: Callable[[Sequence[BandSoldMatchCandidate]], object] | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("밴드 판매 후보 비교 · 확인 후 처리")
        self.resize(960, 680)
        self.setStyleSheet(DARK_MONOCHROME_QSS)
        self._candidates = list(candidates)
        self._confirm_callback = confirm_callback
        self._checkboxes: dict[str, QCheckBox] = {}
        self._build_ui()

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        title = QLabel("밴드 판매 감지 후보 — 확인한 항목만 OS 판매완료 및 번개 숨김")
        title.setStyleSheet(f"font-size: 16px; font-weight: 800; color: {ERROR};")
        root.addWidget(title)
        note = QLabel(
            "HIGH는 기본 선택, MEDIUM은 기본 해제입니다. 체크된 행만 처리하며 "
            "밴드 게시물은 읽기 전용이고 번개 상품은 삭제하지 않고 숨깁니다."
        )
        note.setStyleSheet(f"color: {MUTED};")
        root.addWidget(note)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        content = QWidget()
        rows = QVBoxLayout(content)
        rows.setContentsMargins(4, 4, 4, 4)
        rows.setSpacing(8)
        for candidate in self._candidates:
            rows.addWidget(self._build_candidate_row(candidate))
        rows.addStretch(1)
        scroll.setWidget(content)
        root.addWidget(scroll, 1)

        footer = QHBoxLayout()
        select_high = QPushButton("HIGH만 선택")
        select_high.clicked.connect(self._select_high_only)
        footer.addWidget(select_high)
        select_none = QPushButton("전체 해제")
        select_none.clicked.connect(lambda: self._set_all(False))
        footer.addWidget(select_none)
        footer.addStretch(1)
        self.execute_button = QPushButton("선택 항목 OS 판매완료 + 번개장터 숨김 처리")
        self.execute_button.setStyleSheet(
            f"background-color: {ERROR}; color: white; font-weight: 800; padding: 8px 14px;"
        )
        self.execute_button.clicked.connect(self._execute_checked)
        footer.addWidget(self.execute_button)
        cancel = QPushButton("취소")
        cancel.clicked.connect(self.reject)
        footer.addWidget(cancel)
        root.addLayout(footer)

    def _build_candidate_row(self, candidate: BandSoldMatchCandidate) -> QWidget:
        card = QWidget()
        card.setStyleSheet("background: #202329; border: 1px solid #373A41; border-radius: 8px;")
        row = QHBoxLayout(card)
        row.setContentsMargins(9, 8, 9, 8)
        check = QCheckBox()
        check.setChecked(candidate.tier == "HIGH")
        self._checkboxes[candidate.sku_id] = check
        row.addWidget(check)
        row.addWidget(_image_label(candidate.sku_image_path, "OS 상품 이미지"))
        row.addWidget(_image_label(candidate.thumbnail_path, "밴드 게시물 이미지"))
        details = QVBoxLayout()
        heading = QLabel(f"{candidate.brand} {candidate.sku_title} · {candidate.size}")
        heading.setStyleSheet("font-weight: 800; font-size: 14px; color: #F4F5F7;")
        details.addWidget(heading)
        tier_color = ERROR if candidate.tier == "HIGH" else WARNING
        tier = QLabel(
            f"{candidate.tier} · 이미지 {candidate.visual_similarity:.1%} · "
            f"연관어 {candidate.text_similarity:.1%} · 종합 {candidate.combined_similarity:.1%}"
        )
        tier.setStyleSheet(f"font-weight: 700; color: {tier_color};")
        details.addWidget(tier)
        details.addWidget(QLabel(candidate.post_text[:400] or "(게시글 본문 없음)"))
        details.addWidget(QLabel(candidate.rationale))
        open_post = QPushButton("게시글 열기")
        open_post.clicked.connect(
            lambda _checked=False, url=candidate.post_url: self._open_url(url)
        )
        details.addWidget(open_post)
        row.addLayout(details, 1)
        return card

    @staticmethod
    def _open_url(url: str) -> None:
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        QDesktopServices.openUrl(QUrl(url))

    def _set_all(self, checked: bool) -> None:
        for checkbox in self._checkboxes.values():
            checkbox.setChecked(checked)

    def _select_high_only(self) -> None:
        for candidate in self._candidates:
            self._checkboxes[candidate.sku_id].setChecked(candidate.tier == "HIGH")

    def selected_candidates(self) -> list[BandSoldMatchCandidate]:
        return [
            candidate
            for candidate in self._candidates
            if self._checkboxes[candidate.sku_id].isChecked()
        ]

    def _execute_checked(self) -> None:
        selected = self.selected_candidates()
        if not selected:
            QMessageBox.information(self, "선택 없음", "처리할 후보를 체크해 주세요.")
            return
        answer = QMessageBox.question(
            self,
            "판매 완료 처리 확인",
            f"선택한 {len(selected)}건을 OS 판매완료 처리하고 연결된 번개 상품을 숨김 처리합니다.\n"
            "밴드 게시물은 변경하지 않습니다. 진행할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        if self._confirm_callback is not None:
            self._confirm_callback(selected)
        self.accept()


__all__ = ["BandSoldMatchDialog"]

"""Individual Naver Band product management & 1:1 cross-channel link dialog."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PyQt6.QtCore import Qt, QUrl
from PyQt6.QtGui import QDesktopServices, QPixmap
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.metadata_repair import infer_sku_metadata
from nnos.hud.widgets.design_system import style_caption, style_section_title
from nnos.ledger.band_ledger_repo import (
    BandLedgerPost,
    BandLedgerRepository,
    format_short_band_pid,
)

logger = logging.getLogger(__name__)

_GENDER_OPTIONS = (
    ("남성", "MEN"),
    ("여성", "WOMEN"),
    ("공용", "UNISEX"),
    ("아동/키즈", "KIDS"),
)

_STATUS_OPTIONS = (
    ("게시중", "ACTIVE"),
    ("입찰 후보", "BID_CANDIDATE"),
    ("판매확정", "SOLD"),
)


class BandProductDialog(QDialog):
    """Manage a single standalone Naver Band ledger post and its 1:1 OS/Bunjang link."""

    def __init__(
        self,
        db: Any,
        band_pid: str,
        *,
        runtime: Any | None = None,
        on_changed: Callable[[], None] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._repo = BandLedgerRepository(db)
        self._runtime = runtime
        self._on_changed = on_changed
        self._band_pid = str(band_pid or "").strip()
        self._post: BandLedgerPost | None = self._repo.get_post(self._band_pid)
        self._modified = False

        self.setWindowTitle("네이버밴드 상품 개별 관리")
        self.resize(1020, 720)
        self._build_ui()
        if self._post is not None:
            self._populate(self._post)
            self._refresh_sku_picker(self._post.brand or self._post.title[:12])

    @property
    def modified(self) -> bool:
        return self._modified

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        body = QHBoxLayout()
        body.setSpacing(16)

        # Left pane: Band photo + original body + full comments
        left = QVBoxLayout()
        left.setSpacing(8)

        self.photo_label = QLabel("사진 없음")
        self.photo_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.photo_label.setFixedSize(340, 340)
        self.photo_label.setFrameShape(QFrame.Shape.StyledPanel)
        self.photo_label.setStyleSheet(
            "background-color: #161b22; border: 1px solid #30363d; "
            "border-radius: 8px; color: #8b949e;"
        )
        left.addWidget(self.photo_label)

        body_title = QLabel("밴드 원문 내용")
        style_section_title(body_title)
        left.addWidget(body_title)

        self.body_text_edit = QPlainTextEdit()
        self.body_text_edit.setReadOnly(True)
        self.body_text_edit.setMaximumHeight(140)
        left.addWidget(self.body_text_edit)

        comments_title = QLabel("댓글 · 낙찰 내역")
        style_section_title(comments_title)
        left.addWidget(comments_title)

        self.comments_edit = QPlainTextEdit()
        self.comments_edit.setReadOnly(True)
        self.comments_edit.setMaximumHeight(120)
        left.addWidget(self.comments_edit)
        left.addStretch(1)
        body.addLayout(left, 0)

        # Right pane: Metadata editor + 1:1 cross-channel link manager
        right = QVBoxLayout()
        right.setSpacing(10)

        self.header_label = style_caption(QLabel("밴드 원장 정보"))
        right.addWidget(self.header_label)

        meta_box = QGroupBox("상품 메타데이터")
        form = QFormLayout(meta_box)
        form.setSpacing(8)

        self.title_edit = QLineEdit()
        form.addRow("게시물 제목", self.title_edit)

        self.brand_edit = QLineEdit()
        form.addRow("브랜드", self.brand_edit)

        self.category_edit = QLineEdit()
        form.addRow("카테고리", self.category_edit)

        self.gender_combo = QComboBox()
        for label, value in _GENDER_OPTIONS:
            self.gender_combo.addItem(label, value)
        form.addRow("성별", self.gender_combo)

        self.size_edit = QLineEdit()
        form.addRow("사이즈", self.size_edit)

        self.list_price_spin = QSpinBox()
        self.list_price_spin.setRange(0, 50_000_000)
        self.list_price_spin.setSingleStep(1_000)
        self.list_price_spin.setSuffix("원")
        form.addRow("게시 가격", self.list_price_spin)

        self.sold_price_spin = QSpinBox()
        self.sold_price_spin.setRange(0, 50_000_000)
        self.sold_price_spin.setSingleStep(1_000)
        self.sold_price_spin.setSuffix("원")
        form.addRow("판매 확정가", self.sold_price_spin)

        self.status_combo = QComboBox()
        for label, value in _STATUS_OPTIONS:
            self.status_combo.addItem(label, value)
        form.addRow("상태", self.status_combo)

        meta_actions = QHBoxLayout()
        self.ai_reanalyze_button = QPushButton("✨ AI 재분석 · 메타 보강")
        self.ai_reanalyze_button.clicked.connect(self._reanalyze_metadata)
        meta_actions.addWidget(self.ai_reanalyze_button)

        self.save_meta_button = QPushButton("💾 수정 저장")
        self.save_meta_button.clicked.connect(self._save_metadata)
        meta_actions.addWidget(self.save_meta_button)
        meta_actions.addStretch(1)
        form.addRow("", meta_actions)

        right.addWidget(meta_box)

        # 1:1 Cross-channel manual linker
        link_box = QGroupBox("번장 · OS 상품 1:1 수동 연결")
        link_layout = QVBoxLayout(link_box)
        link_layout.setSpacing(8)

        self.current_link_label = QLabel("현재 연결: 밴드 단독 (미연결)")
        self.current_link_label.setWordWrap(True)
        link_layout.addWidget(self.current_link_label)

        search_row = QHBoxLayout()
        self.sku_search_edit = QLineEdit()
        self.sku_search_edit.setPlaceholderText("번장 PID · 브랜드 · 상품명 · SKU 검색")
        self.sku_search_edit.returnPressed.connect(
            lambda: self._refresh_sku_picker(self.sku_search_edit.text())
        )
        search_row.addWidget(self.sku_search_edit, 1)

        self.sku_search_button = QPushButton("검색")
        self.sku_search_button.clicked.connect(
            lambda: self._refresh_sku_picker(self.sku_search_edit.text())
        )
        search_row.addWidget(self.sku_search_button)
        link_layout.addLayout(search_row)

        self.sku_picker_combo = QComboBox()
        self.sku_picker_combo.setMinimumWidth(420)
        link_layout.addWidget(self.sku_picker_combo)

        link_actions = QHBoxLayout()
        self.manual_link_button = QPushButton("🔗 선택 상품 1:1 수동 연결")
        self.manual_link_button.clicked.connect(self._apply_manual_link)
        link_actions.addWidget(self.manual_link_button)

        self.unlink_button = QPushButton("✂ 연결 해제 (밴드 단독)")
        self.unlink_button.clicked.connect(self._apply_unlink)
        link_actions.addWidget(self.unlink_button)
        link_actions.addStretch(1)
        link_layout.addLayout(link_actions)

        right.addWidget(link_box)

        self.feedback_label = style_caption(QLabel(""))
        right.addWidget(self.feedback_label)
        right.addStretch(1)
        body.addLayout(right, 1)
        root.addLayout(body, 1)

        # Bottom action bar
        footer = QHBoxLayout()
        self.confirm_sold_button = QPushButton(
            "💰 판매 확정 (OS SOLD + 연결 번장 숨김)"
        )
        self.confirm_sold_button.clicked.connect(self._confirm_sale)
        footer.addWidget(self.confirm_sold_button)

        self.open_url_button = QPushButton("🌐 밴드 원문 열기")
        self.open_url_button.clicked.connect(self._open_post_url)
        footer.addWidget(self.open_url_button)

        footer.addStretch(1)
        self.close_button = QPushButton("닫기")
        self.close_button.clicked.connect(self.accept)
        footer.addWidget(self.close_button)
        root.addLayout(footer)

    def _populate(self, post: BandLedgerPost) -> None:
        self._post = post
        short_id = format_short_band_pid(post.band_pid)
        posted = post.posted_at[:10] if post.posted_at else "날짜 미상"
        self.header_label.setText(
            f"게시글 ID: {short_id} · 계정: {post.account_id} · "
            f"게시일: {posted} · 댓글: {post.comment_count:,}건"
        )
        self.header_label.setToolTip(f"전체 밴드 PID: {post.band_pid}\nURL: {post.post_url}")

        # Photo preview
        photo_loaded = False
        for candidate in (post.thumbnail_path,):
            if candidate and Path(candidate).is_file():
                pix = QPixmap(candidate)
                if not pix.isNull():
                    self.photo_label.setPixmap(
                        pix.scaled(
                            self.photo_label.size(),
                            Qt.AspectRatioMode.KeepAspectRatio,
                            Qt.TransformationMode.SmoothTransformation,
                        )
                    )
                    photo_loaded = True
                    break
        if not photo_loaded:
            self.photo_label.setPixmap(QPixmap())
            self.photo_label.setText("로컬 밴드 사진 없음")

        self.body_text_edit.setPlainText(post.body_text or post.title or "원문 내용 없음")
        comments_lines = []
        if post.winning_comment:
            comments_lines.append(f"[최근/낙찰 댓글] {post.winning_comment}")
        if post.comments_summary and post.comments_summary != post.winning_comment:
            comments_lines.append(post.comments_summary)
        self.comments_edit.setPlainText("\n".join(comments_lines) or "댓글 없음")

        self.title_edit.setText(post.title)
        self.brand_edit.setText(post.brand)
        self.category_edit.setText(post.category)
        g_idx = self.gender_combo.findData(str(post.gender_target or "UNISEX").upper())
        self.gender_combo.setCurrentIndex(max(0, g_idx))
        self.size_edit.setText(post.size)
        self.list_price_spin.setValue(max(0, int(post.list_price_krw or 0)))
        self.sold_price_spin.setValue(max(0, int(post.sold_price_krw or 0)))
        s_idx = self.status_combo.findData(str(post.post_status or "ACTIVE").upper())
        self.status_combo.setCurrentIndex(max(0, s_idx))

        if post.linked_sku_id:
            bunjang_tag = f"[{post.linked_bunjang_pid}] " if post.linked_bunjang_pid else ""
            rationale = post.link_rationale or post.link_status or "1:1 연결"
            self.current_link_label.setText(
                f"현재 연결: {bunjang_tag}{post.linked_sku_title or post.linked_sku_id} "
                f"({rationale})"
            )
            self.unlink_button.setEnabled(True)
        else:
            self.current_link_label.setText("현재 연결: 밴드 단독 (미연결)")
            self.unlink_button.setEnabled(False)

        self.open_url_button.setEnabled(bool(post.post_url))
        linked_sku_unsold = False
        if post.linked_sku_id:
            from nnos.domain.enums import SkuState
            from nnos.ledger.sku_repo import SkuRepository

            linked_sku = SkuRepository(self._db).get_sku(post.linked_sku_id)
            linked_sku_unsold = (
                linked_sku is not None and linked_sku.state is not SkuState.SOLD
            )
        if post.post_status == "SOLD" and linked_sku_unsold:
            self.confirm_sold_button.setText("💰 연결 OS 판매확정 + 번장 숨김 (미반영)")
            self.confirm_sold_button.setEnabled(True)
        else:
            self.confirm_sold_button.setText("💰 판매 확정 (OS SOLD + 연결 번장 숨김)")
            self.confirm_sold_button.setEnabled(post.post_status != "SOLD")

    def _refresh_sku_picker(self, query: str) -> None:
        items = self._repo.search_linkable_skus(query, limit=40)
        self.sku_picker_combo.clear()
        for item in items:
            bunjang = f"[{item['bunjang_pid']}] " if item["bunjang_pid"] else ""
            price = f"₩{item['base_list_price_krw']:,}" if item["base_list_price_krw"] else ""
            brand_s = item["brand"] or "—"
            size_s = item["size"] or "Free"
            label = f"{bunjang}{item['title']} ({brand_s} · {size_s} · {price})"
            self.sku_picker_combo.addItem(label, item["sku_id"])
        self.manual_link_button.setEnabled(self.sku_picker_combo.count() > 0)

    def _reanalyze_metadata(self) -> None:
        if self._post is None:
            return
        inferred = infer_sku_metadata(
            title=self.title_edit.text().strip() or self._post.title,
            description=self._post.body_text,
            current_brand="",
            current_category="",
            current_gender=str(self.gender_combo.currentData() or "UNISEX"),
            current_size=self.size_edit.text().strip() or "Free",
            price_krw=self.sold_price_spin.value() or self.list_price_spin.value(),
        )
        if inferred.brand:
            self.brand_edit.setText(inferred.brand)
        if inferred.category:
            self.category_edit.setText(inferred.category)
        g_idx = self.gender_combo.findData(inferred.gender_target.value)
        if g_idx >= 0:
            self.gender_combo.setCurrentIndex(g_idx)
        if inferred.size:
            self.size_edit.setText(inferred.size)
        self.feedback_label.setText(
            f"메타 재분석 완료: {inferred.brand or '브랜드 미상'} · {inferred.category} · "
            f"{inferred.gender_target.value} · {inferred.size} (저장 버튼을 눌러 반영)"
        )

    def _save_metadata(self) -> None:
        if self._post is None:
            return
        sold_val = self.sold_price_spin.value()
        updated = self._repo.update_post_metadata(
            self._post.band_pid,
            title=self.title_edit.text().strip(),
            brand=self.brand_edit.text().strip(),
            category=self.category_edit.text().strip(),
            gender_target=str(self.gender_combo.currentData() or "UNISEX"),
            size=self.size_edit.text().strip(),
            list_price_krw=self.list_price_spin.value(),
            sold_price_krw=sold_val if sold_val > 0 else 0,
            post_status=str(self.status_combo.currentData() or "ACTIVE"),
        )
        if updated is not None:
            self._modified = True
            self._populate(updated)
            from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

            os_enriched = False
            try:
                os_enriched = CoreSyncOrchestrator(self._db).propagate_band_post_to_os(
                    self._post.band_pid, mark_bunjang_dirty=True
                )
            except Exception as exc:
                logger.warning("Band->OS propagation failed on save: %s", exc)
            self.feedback_label.setText(
                "밴드 원장 저장 완료 · 연결된 OS 원장 빈 메타도 자동 보강했습니다."
                if os_enriched
                else "밴드 원장 메타데이터가 저장되었습니다."
            )
            if self._on_changed is not None:
                self._on_changed()

    def _apply_manual_link(self) -> None:
        if self._post is None:
            return
        sku_id = str(self.sku_picker_combo.currentData() or "").strip()
        if not sku_id:
            return
        self._repo.set_manual_cross_link(self._post.band_pid, sku_id)
        refreshed = self._repo.get_post(self._post.band_pid)
        if refreshed is not None:
            self._modified = True
            self._populate(refreshed)
            from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

            os_enriched = False
            try:
                orchestrator = CoreSyncOrchestrator(self._db)
                os_enriched = orchestrator.propagate_band_post_to_os(
                    self._post.band_pid, mark_bunjang_dirty=True
                )
                orchestrator.propagate_os_sku_to_band(sku_id)
            except Exception as exc:
                logger.warning("3-core propagation failed on manual link: %s", exc)
            if refreshed.post_status == "SOLD":
                self.feedback_label.setText(
                    "수동 1:1 연결 저장 · 밴드 예약 목록에서 즉시 제외되었습니다. "
                    "하단 [연결 OS 판매확정 + 번장 숨김]으로 OS/번장도 반영하세요."
                )
            else:
                self.feedback_label.setText(
                    "수동 1:1 연결 저장 · OS↔밴드 양방향 메타를 동기화했습니다."
                    if os_enriched
                    else "번장/OS 상품과 수동 1:1 연결을 저장했습니다."
                )
            if self._on_changed is not None:
                self._on_changed()

    def _apply_unlink(self) -> None:
        if self._post is None:
            return
        self._repo.unlink_cross_link(self._post.band_pid)
        refreshed = self._repo.get_post(self._post.band_pid)
        if refreshed is not None:
            self._modified = True
            self._populate(refreshed)
            self.feedback_label.setText("1:1 연결을 해제했습니다 (밴드 단독 고정).")
            if self._on_changed is not None:
                self._on_changed()

    def _confirm_sale(self) -> None:
        if self._post is None:
            return
        price = (
            self.sold_price_spin.value()
            or self.list_price_spin.value()
            or int(self._post.sold_price_krw or self._post.list_price_krw or 0)
        )
        if self._post.linked_sku_id:
            confirm_fn = getattr(self._runtime, "confirm_band_sold_match_candidates", None)
            if callable(confirm_fn):
                candidate = SimpleNamespace(
                    sku_id=self._post.linked_sku_id,
                    account_id=self._post.account_id or "default",
                    post_url=self._post.post_url,
                    sold_price_krw=price,
                )
                confirm_fn([candidate])
            else:
                self._repo.mark_band_post_sold(
                    band_pid=self._post.band_pid,
                    post_url=self._post.post_url,
                    sold_price_krw=price if price > 0 else None,
                )
        else:
            self._repo.mark_band_post_sold(
                band_pid=self._post.band_pid,
                post_url=self._post.post_url,
                sold_price_krw=price if price > 0 else None,
            )
        refreshed = self._repo.get_post(self._post.band_pid)
        if refreshed is not None:
            self._modified = True
            self._populate(refreshed)
            self.feedback_label.setText("판매 확정 처리가 완료되었습니다 (연결 번장 숨김 포함).")
            if self._on_changed is not None:
                self._on_changed()

    def _open_post_url(self) -> None:
        if self._post is None or not self._post.post_url:
            return
        opened = QDesktopServices.openUrl(QUrl(self._post.post_url))
        if not opened:
            QMessageBox.information(self, "밴드 원문 URL", self._post.post_url)


__all__ = ["BandProductDialog"]

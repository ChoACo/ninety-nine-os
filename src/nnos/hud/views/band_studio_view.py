"""Naver Band-only product studio for pricing, copy, and solo publishing."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime
from typing import Any

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode
from nnos.hud.theme import MUTED, SUCCESS, WARNING
from nnos.hud.views.channel_studio_shared import (
    CHANNEL_CARD_QSS,
    ChannelSkuCard,
    ChannelSkuList,
    ChannelStudioTask,
    call_with_supported_kwargs,
    load_sku_thumbnail,
    progress_callback,
)
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    make_page_header,
    set_badge_tint,
    set_button_variant,
    style_caption,
    style_metric_value,
    style_progress_bar,
    style_surface_card,
)
from nnos.intelligence.band_channel_recommender import (
    BandChannelRecommender,
    ChannelRecommendation,
    ChannelRecommendationKind,
)
from nnos.intelligence.platform_copy_adapter import build_platform_copy
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository

BAND_PRICE_PRESETS = (
    ("5천", 5_000),
    ("1만", 10_000),
    ("1.5만", 15_000),
    ("2만", 20_000),
    ("3만", 30_000),
)


def _non_negative_int(value: object) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def _listed_days(sku: Sku) -> int | None:
    registered = (
        sku.attributes.get("bunjang_registered_at")
        or sku.first_listed_at
        or sku.attributes.get("first_listed_at")
    )
    if not isinstance(registered, str) or not registered.strip():
        return None
    try:
        parsed = datetime.fromisoformat(registered.replace("Z", "+00:00"))
    except ValueError:
        return None
    return max(0, (datetime.now(parsed.tzinfo).date() - parsed.date()).days)


def _recommended_price(sku: Sku) -> int | None:
    evidence = sku.attributes.get("band_price_evidence")
    recommended = _non_negative_int(sku.attributes.get("ai_recommended_price_krw"))
    if recommended is None:
        recommended = _non_negative_int(sku.attributes.get("ai_suggested_price_krw"))
    if recommended is None and isinstance(evidence, Mapping):
        recommended = _non_negative_int(evidence.get("recommended_krw"))
    return recommended


def _edited_fields(attributes: Mapping[str, Any]) -> set[str]:
    raw = attributes.get("user_edited_fields")
    if isinstance(raw, Mapping):
        return {str(key).casefold() for key, enabled in raw.items() if enabled}
    if isinstance(raw, str):
        return {raw.casefold()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(field).casefold() for field in raw}
    return set()


class BandStudioView(QWidget):
    """Band-only listing studio independent from the core ledger workspace."""

    status_message = pyqtSignal(str, arguments=())
    skus_changed = pyqtSignal(object, arguments=())

    def __init__(
        self,
        db: LedgerDatabase,
        runtime: object | None = None,
        store_profile_id: str = "ninety_nine",
        parent: QWidget | None = None,
        *,
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._runtime = runtime
        self.store_profile_id = store_profile_id
        self._plain_description = store_profile_id == "damine"
        self._sku_repository = SkuRepository(db)
        self._studio_repository = StudioWorkspaceRepository(db)
        self._channel_recommender = BandChannelRecommender()
        self._brand_sold_stats: dict[str, int] = {}
        self._brand_sold_stats_loaded = False
        self._skus: list[Sku] = []
        self._current_sku: Sku | None = None
        self._task: ChannelStudioTask | None = None
        self._task_sku_ids: tuple[str, ...] = ()
        self._action_buttons: list[QPushButton] = []
        self._initial_load_done = not defer_initial_load
        self._build_ui()
        if not defer_initial_load:
            self.refresh()

    # ------------------------------------------------------------------ UI
    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)

        header = make_page_header(
            "🎨 밴드 작업실", "네이버밴드 전용 시작가 · 간결 문구 · 단독 예약"
        )
        self.refresh_button = QPushButton("🔄 새로고침")
        set_button_variant(self.refresh_button, "subtle")
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        header.layout().addWidget(self.refresh_button)
        root.addWidget(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_inventory_panel())
        splitter.addWidget(self._build_editor_panel())
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 5)
        root.addWidget(splitter, 1)

        progress_row = QHBoxLayout()
        progress_row.setContentsMargins(0, 0, 0, 0)
        progress_row.setSpacing(10)
        self.progress_label = style_caption(QLabel("대기 중"))
        self.progress_label.setMinimumWidth(240)
        progress_row.addWidget(self.progress_label, 1)
        self.progress_bar = style_progress_bar(QProgressBar(), min_width=240)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        progress_row.addWidget(self.progress_bar)
        root.addLayout(progress_row)

    def _build_inventory_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        panel.setMinimumWidth(320)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.setSpacing(7)
        heading = QHBoxLayout()
        heading.addWidget(QLabel("🟢 밴드 발행 대기"))
        heading.addStretch(1)
        self.count_label = style_caption(QLabel("0벌"))
        heading.addWidget(self.count_label)
        layout.addLayout(heading)
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("상품명 · 브랜드 · SKU 검색")
        self.search_input.setClearButtonEnabled(True)
        self.search_input.textChanged.connect(self._on_search_changed)
        layout.addWidget(self.search_input)
        self.sku_list = ChannelSkuList()
        self.sku_list.setObjectName("channelSkuList")
        self.sku_list.setStyleSheet(CHANNEL_CARD_QSS)
        self.sku_list.setSpacing(4)
        self.sku_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.sku_list.currentItemChanged.connect(self._select_sku)
        layout.addWidget(self.sku_list, 1)
        return panel

    def _build_editor_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        outer = QVBoxLayout(panel)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(7)

        top_summary = QHBoxLayout()
        top_summary.setContentsMargins(0, 0, 0, 0)
        top_summary.setSpacing(10)
        self.preview_thumb_label = QLabel("사진 없음")
        self.preview_thumb_label.setFixedSize(88, 88)
        self.preview_thumb_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview_thumb_label.setStyleSheet(
            "background: #14171F; border: 1px solid #2A2F3A; border-radius: 8px; "
            "color: #7C8494; font-size: 11px;"
        )
        top_summary.addWidget(self.preview_thumb_label)
        meta_col = QVBoxLayout()
        meta_col.setContentsMargins(0, 0, 0, 0)
        meta_col.setSpacing(4)
        self.selection_label = style_metric_value(QLabel("상품을 선택하세요"))
        meta_col.addWidget(self.selection_label)
        self.meta_summary_label = style_caption(QLabel("카테고리 · 사이즈 · 상태"))
        meta_col.addWidget(self.meta_summary_label)
        self.recommendation_badge = QLabel("채널 추천 · 상품 선택 필요")
        self.recommendation_badge.setWordWrap(True)
        self.recommendation_badge.setProperty("role", "badge")
        meta_col.addWidget(self.recommendation_badge)
        top_summary.addLayout(meta_col, 1)
        outer.addLayout(top_summary)
        self.band_evidence_label = QLabel("실거래 기반 추천 · 상품 선택 필요")
        self.band_evidence_label.setWordWrap(True)
        set_badge_tint(self.band_evidence_label, SUCCESS)
        outer.addWidget(self.band_evidence_label)
        self.validation_badge = QLabel("밴드 규격: 상품 선택 필요")
        self.validation_badge.setWordWrap(True)
        self.validation_badge.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
        outer.addWidget(self.validation_badge)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        form = QVBoxLayout(content)
        form.setContentsMargins(2, 2, 2, 2)
        form.setSpacing(7)

        form.addWidget(QLabel("밴드 경매 시작가 · 판매가"))
        price_row = QHBoxLayout()
        self.band_price_input = QSpinBox()
        self.band_price_input.setObjectName("bandPriceInput")
        self.band_price_input.setRange(0, 100_000_000)
        self.band_price_input.setSingleStep(1_000)
        self.band_price_input.setSuffix("원")
        self.band_price_input.valueChanged.connect(self._on_price_changed)
        price_row.addWidget(self.band_price_input, 1)
        self.ai_price_button = QPushButton("AI 추천가 적용")
        self.ai_price_button.setProperty("variant", "ai")
        self.ai_price_button.clicked.connect(self._apply_ai_price)
        self.ai_price_button.setEnabled(False)
        price_row.addWidget(self.ai_price_button)
        form.addLayout(price_row)

        preset_row = QHBoxLayout()
        preset_row.setContentsMargins(0, 0, 0, 0)
        preset_row.setSpacing(4)
        self.band_price_preset_buttons: dict[str, QPushButton] = {}
        for label, amount in BAND_PRICE_PRESETS:
            button = QPushButton(label)
            button.setObjectName(f"bandPricePreset{amount // 1000}k")
            button.clicked.connect(
                lambda _checked=False, value=amount: self.band_price_input.setValue(
                    value
                )
            )
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            self.band_price_preset_buttons[label] = button
            preset_row.addWidget(button)
        form.addLayout(preset_row)

        form.addWidget(QLabel("밴드 전용 간결 제목"))
        self.band_title_input = QLineEdit()
        self.band_title_input.setPlaceholderText("밴드 게시물 제목")
        self.band_title_input.textChanged.connect(self._on_copy_changed)
        form.addWidget(self.band_title_input)

        form.addWidget(QLabel("밴드 전용 본문"))
        self.band_body_edit = QTextEdit()
        self.band_body_edit.setObjectName("bandCopyBody")
        self.band_body_edit.setMinimumHeight(140)
        self.band_body_edit.textChanged.connect(self._on_copy_changed)
        form.addWidget(self.band_body_edit)

        form.addWidget(QLabel("밴드 문구 미리보기"))
        self.band_copy_preview = QTextEdit()
        self.band_copy_preview.setObjectName("bandCopyPreview")
        self.band_copy_preview.setReadOnly(True)
        self.band_copy_preview.setMaximumHeight(140)
        self.band_copy_preview.setPlaceholderText(
            "상품을 선택하면 밴드 문구가 표시됩니다."
        )
        form.addWidget(self.band_copy_preview)

        self.band_only_checkbox = QCheckBox("밴드 단독 직행 (band_only)")
        self.band_only_checkbox.setToolTip(
            "번개장터 등록 없이 밴드 단독 상품으로 예약 발행합니다."
        )
        form.addWidget(self.band_only_checkbox)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        actions_widget = QWidget()
        actions = QGridLayout(actions_widget)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(6)
        actions.setVerticalSpacing(5)
        self.save_button = QPushButton("💾 밴드 세팅 저장")
        self.save_button.clicked.connect(self.save_settings)
        self._action_buttons.append(self.save_button)
        actions.addWidget(self.save_button, 0, 0)
        self.band_solo_publish_button = QPushButton("🟢 선택 상품 밴드 예약 발행")
        self.band_solo_publish_button.setProperty("variant", "primary")
        self.band_solo_publish_button.clicked.connect(self.publish_selected)
        self._action_buttons.append(self.band_solo_publish_button)
        actions.addWidget(self.band_solo_publish_button, 0, 1)
        self.copy_button = QPushButton("📋 밴드 문구 복사")
        self.copy_button.clicked.connect(self.copy_current_text)
        actions.addWidget(self.copy_button, 1, 0, 1, 2)
        outer.addWidget(actions_widget)

        self.band_save_button = self.save_button
        self.band_publish_button = self.band_solo_publish_button
        self.copy_band_text_button = self.copy_button
        self.title_input = self.band_title_input
        self.body_edit = self.band_body_edit
        self.copy_preview = self.band_copy_preview
        return panel

    # -------------------------------------------------------------- loading
    def _on_refresh_clicked(self, *_args: object) -> None:
        self._brand_sold_stats_loaded = False
        self.refresh()
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"밴드 작업실 새로고침 완료 · 대기 {len(self._skus):,}벌 ({ts})"
        self.progress_label.setText(msg)
        self.status_message.emit(msg)

    def refresh(self, *_args: object) -> None:
        """Reload unlisted drafts plus Bunjang-unlinked band-only SKUs."""
        self._initial_load_done = True
        if not self._brand_sold_stats_loaded:
            try:
                self._brand_sold_stats = InventoryMatrixRepository(
                    self._db
                ).load_band_sold_brand_counts()
            except Exception:
                self._brand_sold_stats = {}
            self._brand_sold_stats_loaded = True
        current_id = self._current_sku.sku_id if self._current_sku else None
        from nnos.services.cashflow_service import CashflowService

        try:
            unlisted = self._studio_repository.load_workspace("UNLISTED").skus
            active = self._studio_repository.load_workspace("ACTIVE").skus
            linked = self._studio_repository.list_linked_bunjang_sku_ids()
            sold_ids = CashflowService(self._db)._sold_or_unavailable_sku_ids()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        candidates = [sku for sku in unlisted if sku.sku_id not in sold_ids]
        seen = {sku.sku_id for sku in candidates}
        for sku in active:
            if sku.sku_id in seen or sku.sku_id in sold_ids:
                continue
            if sku.attributes.get("band_only") is True and sku.sku_id not in linked:
                candidates.append(sku)
                seen.add(sku.sku_id)
        self._skus = sorted(candidates, key=lambda sku: sku.sku_code)
        self._render_list(current_id)

    def _on_search_changed(self, *_args: object) -> None:
        self._render_list(
            self._current_sku.sku_id if self._current_sku is not None else None
        )

    def _visible_skus(self) -> list[Sku]:
        query = self.search_input.text().strip().casefold()
        if not query:
            return list(self._skus)
        return [
            sku
            for sku in self._skus
            if query
            in " ".join(
                (sku.title, sku.brand, sku.sku_code, sku.category)
            ).casefold()
        ]

    def _render_list(self, keep_id: str | None = None) -> None:
        visible = self._visible_skus()
        self.sku_list.blockSignals(True)
        self.sku_list.clear()
        selected_item = None
        viewport = self.sku_list.viewport()
        width = max(0, viewport.width() - 8) if viewport is not None else 0
        for sku in visible:
            recommendation = self._recommendation(sku)
            price = sku.band_list_price_krw or sku.base_list_price_krw
            card = ChannelSkuCard(
                sku,
                load_sku_thumbnail(self._sku_repository, sku.sku_id),
                f"시작가 {price:,}원" if price else "시작가 -",
                recommendation.badge_text,
                tooltip=recommendation.reason,
            )
            list_item = QListWidgetItem(sku.title or sku.sku_code)
            list_item.setData(Qt.ItemDataRole.UserRole, sku.sku_id)
            list_item.setSizeHint(QSize(width, 78))
            self.sku_list.addItem(list_item)
            self.sku_list.setItemWidget(list_item, card)
            if sku.sku_id == keep_id:
                selected_item = list_item
        self.sku_list.blockSignals(False)
        self.count_label.setText(f"{len(visible)} / {len(self._skus)}벌")
        if selected_item is not None:
            self.sku_list.setCurrentItem(selected_item)
        elif self.sku_list.count():
            self.sku_list.setCurrentRow(0)
        else:
            self._current_sku = None
            self._clear_editor()

    def _clear_editor(self) -> None:
        self.selection_label.setText("상품을 선택하세요")
        self.meta_summary_label.setText("카테고리 · 사이즈 · 상태")
        self.preview_thumb_label.clear()
        self.preview_thumb_label.setText("사진 없음")
        self.recommendation_badge.setText("채널 추천 · 상품 선택 필요")
        self.recommendation_badge.setToolTip("")
        self.band_evidence_label.setText("실거래 기반 추천 · 상품 선택 필요")
        self.band_price_input.setValue(0)
        self.band_title_input.clear()
        self.band_body_edit.clear()
        self.band_copy_preview.clear()
        self.band_only_checkbox.setChecked(False)
        self.ai_price_button.setEnabled(False)

    def _recommendation(self, sku: Sku) -> ChannelRecommendation:
        views_value = sku.attributes.get("bunjang_views")
        views = (
            views_value
            if isinstance(views_value, int) and not isinstance(views_value, bool)
            else None
        )
        return self._channel_recommender.recommend(
            sku,
            bunjang_listed_days=_listed_days(sku),
            bunjang_views=views,
            band_sold_brand_stats=self._brand_sold_stats,
        )

    def _brand_sold_count(self, sku: Sku) -> int:
        target = sku.brand.strip().casefold()
        if not target:
            return 0
        return max(
            (
                int(count)
                for brand, count in self._brand_sold_stats.items()
                if str(brand).strip().casefold() == target
            ),
            default=0,
        )

    def _suggested_band_price(self, sku: Sku) -> int:
        raw = (
            _recommended_price(sku)
            or sku.band_list_price_krw
            or sku.base_list_price_krw
            or 10_000
        )
        rounded = int(round(int(raw) / 1_000.0)) * 1_000
        return max(5_000, min(30_000, rounded))

    # ------------------------------------------------------------- binding
    def select_sku_by_id(self, sku_id: str) -> bool:
        target = str(sku_id or "").strip()
        if not target:
            return False
        if not self._initial_load_done or not self._skus:
            self.refresh()
        for row in range(self.sku_list.count()):
            item = self.sku_list.item(row)
            if item is not None and str(item.data(Qt.ItemDataRole.UserRole)) == target:
                self.sku_list.setCurrentRow(row)
                return True
        return False

    def _select_sku(
        self, current: QListWidgetItem | None, _previous: object = None
    ) -> None:
        if current is None:
            return
        sku_id = str(current.data(Qt.ItemDataRole.UserRole))
        sku = next((item for item in self._skus if item.sku_id == sku_id), None)
        if sku is None:
            return
        self._current_sku = sku
        self.selection_label.setText(
            f"{sku.sku_code} · {sku.brand} {sku.title}".strip()
        )
        meta_parts = [
            p for p in (sku.category, sku.size, sku.condition_grade) if str(p or "").strip()
        ]
        self.meta_summary_label.setText(
            " · ".join(meta_parts) if meta_parts else "카테고리 · 사이즈 미지정"
        )
        pixmap = load_sku_thumbnail(self._sku_repository, sku.sku_id, size=84)
        if pixmap is not None and not pixmap.isNull():
            self.preview_thumb_label.setText("")
            self.preview_thumb_label.setPixmap(pixmap)
        else:
            self.preview_thumb_label.clear()
            self.preview_thumb_label.setText("사진 없음")
        recommendation = self._recommendation(sku)
        self.recommendation_badge.setText(recommendation.badge_text)
        self.recommendation_badge.setToolTip(
            f"{recommendation.reason}\n신뢰도 {recommendation.confidence:.0%}"
        )
        tone = (
            SUCCESS
            if recommendation.kind == ChannelRecommendationKind.BAND_DIRECT
            else MUTED
        )
        set_badge_tint(self.recommendation_badge, tone)
        self.band_price_input.setValue(
            sku.band_list_price_krw or sku.base_list_price_krw
        )
        bundle = self._build_copy()
        self.band_title_input.setText(
            bundle.title if bundle is not None else sku.title
        )
        self.band_body_edit.setPlainText(bundle.body if bundle is not None else "")
        self.band_only_checkbox.setChecked(sku.attributes.get("band_only") is True)
        recommended = _recommended_price(sku)
        self.ai_price_button.setEnabled(recommended is not None)
        self._update_band_evidence()
        self._update_preview()
        self._sync_card_selection(sku.sku_id)

    def _update_band_evidence(self) -> None:
        sku = self._current_sku
        if sku is None:
            self.band_evidence_label.setText("실거래 기반 추천 · 상품 선택 필요")
            return
        count = self._brand_sold_count(sku)
        suggested = self._suggested_band_price(sku)
        if count:
            text = (
                f"실거래 기반 · {sku.brand} 밴드 낙찰 {count}건 · "
                f"추천 시작가 {suggested:,}원"
            )
        else:
            text = (
                "실거래 표본 부족 · "
                f"추천 시작가 {suggested:,}원 (원장가/프리셋 기준)"
            )
        self.band_evidence_label.setText(text)

    def _sync_card_selection(self, sku_id: str) -> None:
        for row in range(self.sku_list.count()):
            item = self.sku_list.item(row)
            if item is None:
                continue
            widget = self.sku_list.itemWidget(item)
            if isinstance(widget, ChannelSkuCard):
                widget.set_selected(
                    str(item.data(Qt.ItemDataRole.UserRole)) == sku_id
                )

    def select_sku(self, sku_id: str) -> bool:
        """Select a SKU by ledger identity, refreshing once if needed."""
        for attempt in range(2):
            for row in range(self.sku_list.count()):
                item = self.sku_list.item(row)
                if item is not None and (
                    str(item.data(Qt.ItemDataRole.UserRole)) == sku_id
                ):
                    self.sku_list.setCurrentRow(row)
                    self.sku_list.scrollToItem(item)
                    return True
            if attempt == 0:
                self.search_input.clear()
                self.refresh()
        return False

    def _selected_sku_ids(self) -> list[str]:
        selected = [
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.sku_list.selectedItems()
        ]
        if not selected and self._current_sku is not None:
            selected = [self._current_sku.sku_id]
        return list(dict.fromkeys(selected))

    # ---------------------------------------------------------------- copy
    def _build_copy(self):
        """Build the Band copy bundle for the active SKU and start price."""
        sku = self._current_sku
        if sku is None:
            return None
        price = self.band_price_input.value()
        priced = replace(
            sku,
            band_list_price_krw=price if price > 0 else sku.band_list_price_krw,
        )
        return build_platform_copy(
            priced,
            channel=ChannelCode.BAND,
            plain_description=(self.store_profile_id == "damine"),
            price_override_krw=price if price > 0 else None,
        )

    def _on_price_changed(self, *_args: object) -> None:
        self._update_band_evidence()
        self._update_preview()

    def _on_copy_changed(self, *_args: object) -> None:
        self._update_preview()

    def _apply_ai_price(self) -> None:
        sku = self._current_sku
        if sku is None:
            return
        recommended = _recommended_price(sku)
        if recommended is None:
            self.status_message.emit("적용할 AI 추천가가 없습니다.")
            return
        self.band_price_input.setValue(recommended)
        self.status_message.emit(f"AI 추천가 {recommended:,}원을 적용했습니다.")

    def _update_preview(self, *_args: object) -> None:
        from nnos.domain.band_validator import validate_band_listing

        title = self.band_title_input.text().strip()
        body = self.band_body_edit.toPlainText().strip()
        price = self.band_price_input.value()
        if hasattr(self, "validation_badge"):
            if self._current_sku is None:
                self.validation_badge.setText("밴드 규격: 상품 선택 필요")
                self.validation_badge.setStyleSheet(f"color: {MUTED}; font-size: 11px;")
            else:
                res = validate_band_listing(
                    title=title,
                    body=body,
                    price_krw=price,
                    plain_description=(self.store_profile_id == "damine"),
                )
                if not res.ok:
                    self.validation_badge.setText(f"❌ 규격 오류: {' · '.join(res.errors)}")
                    self.validation_badge.setStyleSheet(
                        f"color: {WARNING}; font-weight: 700; font-size: 11px;"
                    )
                elif res.warnings:
                    self.validation_badge.setText(f"⚠️ 주의: {' · '.join(res.warnings)}")
                    self.validation_badge.setStyleSheet(
                        f"color: {WARNING}; font-size: 11px;"
                    )
                else:
                    self.validation_badge.setText("✅ 밴드 게시 규격 적합")
                    self.validation_badge.setStyleSheet(
                        f"color: {SUCCESS}; font-weight: 600; font-size: 11px;"
                    )
        if body:
            preview = f"{body}\n\n시작가: {price:,}원"
        else:
            preview = f"{title}\n\n시작가: {price:,}원"
        self.band_copy_preview.setPlainText(preview)

    # ---------------------------------------------------------------- save
    def save_settings(self) -> None:
        """Persist Band start price, band_only, and the dedicated copy."""
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("저장할 상품을 선택하세요.")
            return
        command = getattr(self._runtime, "save_studio_sku", None)
        if not callable(command):
            self.status_message.emit("상품 저장 서비스가 연결되지 않았습니다.")
            return
        attributes = dict(sku.attributes)
        copies_value = attributes.get("platform_copies")
        copies = dict(copies_value) if isinstance(copies_value, Mapping) else {}
        copies["band"] = {
            "title": self.band_title_input.text().strip(),
            "body": self.band_body_edit.toPlainText().strip(),
        }
        attributes["platform_copies"] = copies
        attributes["band_only"] = self.band_only_checkbox.isChecked()
        attributes["user_edited_fields"] = sorted(
            _edited_fields(attributes) | {"band_title", "band_body"}
        )
        fields: dict[str, object] = {
            "band_list_price_krw": self.band_price_input.value(),
            "attributes": attributes,
        }
        try:
            updated = command(sku.sku_id, sku.lock_version, fields)
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        self.status_message.emit(
            f"{getattr(updated, 'sku_code', sku.sku_code)} 밴드 세팅을 저장했습니다."
        )
        self._current_sku = updated if isinstance(updated, Sku) else sku
        self.skus_changed.emit((sku.sku_id,))
        self.refresh()
        self.select_sku(sku.sku_id)

    # ------------------------------------------------------------- publish
    def publish_selected(self) -> None:
        """Reserve the selected SKUs for Band-only publication."""
        sku_ids = tuple(self._selected_sku_ids())
        if not sku_ids:
            self.status_message.emit("밴드 예약 발행할 상품을 선택하세요.")
            return
        command = getattr(self._runtime, "enqueue_band_solo_reservations", None)
        if not callable(command):
            self.status_message.emit("밴드 단독 예약 서비스가 연결되지 않았습니다.")
            return
        self._task_sku_ids = sku_ids
        price = self.band_price_input.value()

        def operation(report) -> object:
            report(f"선택 상품 {len(sku_ids)}벌 밴드 단독 예약 중...")
            return call_with_supported_kwargs(
                command,
                list(sku_ids),
                band_price_override_krw=price if price > 0 else None,
                progress_callback=progress_callback(report),
            )

        self._run_task("밴드 단독 예약 발행 중...", operation)

    def _finish_publish(self, result: object) -> None:
        self.progress_label.setText("작업 완료")
        ids = self._task_sku_ids
        self._task_sku_ids = ()
        payload = result if isinstance(result, Mapping) else {}
        shell = payload.get("shell_band")
        queued = (
            int(shell.get("queued_count", 0))
            if isinstance(shell, Mapping)
            else int(payload.get("queued_count", 0) or 0)
        )
        skipped = int(payload.get("skipped_count", 0) or 0)
        failed = int(payload.get("failed_count", 0) or 0)
        self.refresh()
        self.skus_changed.emit(ids)
        self.status_message.emit(
            f"밴드 단독 예약 발행 완료 · 예약 {queued}건 · "
            f"스킵 {skipped}건 · 실패 {failed}건"
        )

    # --------------------------------------------------------------- tasks
    def _run_task(self, label: str, operation) -> None:
        if self._task is not None:
            self.status_message.emit("이미 작업이 진행 중입니다.")
            return
        self.progress_bar.setVisible(True)
        apply_progress_state(
            self.progress_bar,
            0,
            0,
            label,
            status_label=self.progress_label,
            indeterminate=True,
        )
        for button in self._action_buttons:
            button.setEnabled(False)
        task = ChannelStudioTask(operation, self)
        task.progress_detail.connect(self._on_task_progress_detail)
        task.succeeded.connect(self._finish_publish)
        task.failed.connect(self._on_task_failed)
        task.finished.connect(self._on_task_finished)
        self._task = task
        task.start()

    def _on_task_progress_detail(self, current: int, total: int, label: str) -> None:
        self.progress_bar.setVisible(True)
        apply_progress_state(
            self.progress_bar,
            current,
            total,
            label,
            status_label=self.progress_label,
        )

    def _on_task_failed(self, message: str) -> None:
        self.progress_label.setText(message)
        self.status_message.emit(message)

    def _on_task_finished(self) -> None:
        task = self._task
        self._task = None
        if task is not None:
            task.deleteLater()
        self.progress_bar.setVisible(False)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        for button in self._action_buttons:
            button.setEnabled(True)

    def has_running_task(self) -> bool:
        return self._task is not None

    def copy_current_text(self) -> None:
        text = self.band_copy_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.status_message.emit("밴드 문구를 클립보드에 복사했습니다.")


__all__ = ["BAND_PRICE_PRESETS", "BandStudioView"]

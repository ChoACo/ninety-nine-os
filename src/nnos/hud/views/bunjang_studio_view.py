"""Bunjang-only product studio for title, price, copy, and publishing."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from PyQt6.QtCore import QSize, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidgetItem,
    QMessageBox,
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

BUNJANG_TITLE_LIMIT = 40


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
    evidence = sku.attributes.get("bunjang_price_evidence")
    recommended = _non_negative_int(sku.attributes.get("ai_recommended_price_krw"))
    if recommended is None:
        recommended = _non_negative_int(sku.attributes.get("ai_suggested_price_krw"))
    if recommended is None and isinstance(evidence, Mapping):
        recommended = _non_negative_int(evidence.get("recommended_krw"))
    return recommended


def _tags_from_attributes(sku: Sku) -> list[str]:
    raw = sku.attributes.get("hashtags")
    if isinstance(raw, (list, tuple)):
        return [str(tag).strip() for tag in raw if str(tag).strip()]
    if isinstance(raw, str):
        return [tag.strip() for tag in raw.split(",") if tag.strip()]
    return []


def _edited_fields(attributes: Mapping[str, Any]) -> set[str]:
    raw = attributes.get("user_edited_fields")
    if isinstance(raw, Mapping):
        return {str(key).casefold() for key, enabled in raw.items() if enabled}
    if isinstance(raw, str):
        return {raw.casefold()}
    if isinstance(raw, (list, tuple, set, frozenset)):
        return {str(field).casefold() for field in raw}
    return set()


class BunjangStudioView(QWidget):
    """Bunjang-only listing studio independent from the core ledger workspace."""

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
            "🎨 번장 작업실", "번개장터 전용 제목 · 가격 · 문구 세팅"
        )
        self.refresh_button = QPushButton("🔄 새로고침")
        set_button_variant(self.refresh_button, "subtle")
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        header_layout = header.layout()
        if header_layout is not None:
            header_layout.addWidget(self.refresh_button)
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
        heading.addWidget(QLabel("⚡ 번개 발행 대기"))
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

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        content = QWidget()
        form = QVBoxLayout(content)
        form.setContentsMargins(2, 2, 2, 2)
        form.setSpacing(7)

        self.validation_badge = QLabel("번장 규격: 상품 선택 필요")
        self.validation_badge.setWordWrap(True)
        self.validation_badge.setProperty("role", "caption")
        form.addWidget(self.validation_badge)

        title_row = QHBoxLayout()
        title_row.addWidget(QLabel("번장 제목"), 1)
        self.title_counter_label = QLabel("0 / 40자")
        self.title_counter_label.setObjectName("bunjangTitleCounter")
        title_row.addWidget(self.title_counter_label)
        self.auto_trim_title_button = QPushButton("✂ 40자 자동 정리")
        self.auto_trim_title_button.setEnabled(False)
        self.auto_trim_title_button.clicked.connect(self._auto_trim_title)
        title_row.addWidget(self.auto_trim_title_button)
        form.addLayout(title_row)
        self.title_input = QLineEdit()
        self.title_input.setPlaceholderText("번개장터에 노출할 제목")
        self.title_input.textChanged.connect(self._on_title_changed)
        form.addWidget(self.title_input)

        form.addWidget(QLabel("번장 정상가 · 시세"))
        price_row = QHBoxLayout()
        self.price_input = QSpinBox()
        self.price_input.setObjectName("bunjangPriceInput")
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        self.price_input.valueChanged.connect(self._on_price_changed)
        price_row.addWidget(self.price_input, 1)
        self.ai_price_button = QPushButton("AI 추천가 적용")
        self.ai_price_button.setProperty("variant", "ai")
        self.ai_price_button.clicked.connect(self._apply_ai_price)
        self.ai_price_button.setEnabled(False)
        price_row.addWidget(self.ai_price_button)
        form.addLayout(price_row)
        adjust_row = QHBoxLayout()
        adjust_row.setContentsMargins(0, 0, 0, 0)
        adjust_row.setSpacing(4)
        self.price_adjust_buttons: dict[int, QPushButton] = {}
        for amount, label in (
            (-5_000, "-5천"),
            (-1_000, "-1천"),
            (1_000, "+1천"),
            (5_000, "+5천"),
        ):
            button = QPushButton(label)
            button.setObjectName(
                "bunjangPriceAdjust"
                f"{label.replace('+', 'plus').replace('-', 'minus')}"
            )
            button.clicked.connect(
                lambda _checked=False, delta=amount: self.price_input.setValue(
                    max(0, self.price_input.value() + delta)
                )
            )
            button.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
            )
            self.price_adjust_buttons[amount] = button
            adjust_row.addWidget(button)
        form.addLayout(adjust_row)
        self.ai_price_label = QLabel("AI 추천가: - (분석 전)")
        self.ai_price_label.setWordWrap(True)
        self.ai_price_label.setProperty("role", "caption")
        form.addWidget(self.ai_price_label)

        tags_header = QHBoxLayout()
        tags_header.addWidget(QLabel("번장 검색 태그"), 1)
        self.tags_counter_label = QLabel("0 / 5개")
        self.tags_counter_label.setProperty("role", "caption")
        tags_header.addWidget(self.tags_counter_label)
        form.addLayout(tags_header)
        self.tags_input = QLineEdit()
        self.tags_input.setPlaceholderText("예: 빈티지, 자켓, 오버핏 (최대 5개)")
        self.tags_input.textChanged.connect(self._update_preview)
        form.addWidget(self.tags_input)

        form.addWidget(QLabel("번장 전용 본문"))
        self.body_edit = QTextEdit()
        self.body_edit.setObjectName("bunjangCopyBody")
        self.body_edit.setMinimumHeight(150)
        self.body_edit.textChanged.connect(self._update_preview)
        form.addWidget(self.body_edit)

        form.addWidget(QLabel("번장 문구 미리보기"))
        self.copy_preview = QTextEdit()
        self.copy_preview.setObjectName("bunjangCopyPreview")
        self.copy_preview.setReadOnly(True)
        self.copy_preview.setMaximumHeight(150)
        self.copy_preview.setPlaceholderText(
            "상품을 선택하면 번개장터 문구가 표시됩니다."
        )
        form.addWidget(self.copy_preview)
        scroll.setWidget(content)
        outer.addWidget(scroll, 1)

        actions_widget = QWidget()
        actions = QGridLayout(actions_widget)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(6)
        actions.setVerticalSpacing(5)
        self.save_button = QPushButton("💾 번장 세팅 저장")
        self.save_button.clicked.connect(self.save_settings)
        self._action_buttons.append(self.save_button)
        actions.addWidget(self.save_button, 0, 0)
        self.bunjang_selected_button = QPushButton("⚡ 번개 선택 등록")
        self.bunjang_selected_button.setProperty("variant", "primary")
        self.bunjang_selected_button.clicked.connect(self.publish_selected)
        self._action_buttons.append(self.bunjang_selected_button)
        actions.addWidget(self.bunjang_selected_button, 0, 1)
        self.bunjang_instant_button = QPushButton("🚀 선택 즉시 올리기 (단건)")
        self.bunjang_instant_button.setToolTip(
            "일괄등록 대기열을 거치지 않고 m.bunjang.co.kr/products/new 에서 "
            "선택 상품을 즉시 등록합니다."
        )
        self.bunjang_instant_button.setProperty("variant", "primary")
        self.bunjang_instant_button.clicked.connect(self.publish_selected_instant)
        self._action_buttons.append(self.bunjang_instant_button)
        actions.addWidget(self.bunjang_instant_button, 1, 0)
        self.bunjang_all_button = QPushButton("⚡ 번개 전체 일괄등록")
        self.bunjang_all_button.setProperty("variant", "subtle")
        self.bunjang_all_button.clicked.connect(self.publish_all)
        self._action_buttons.append(self.bunjang_all_button)
        actions.addWidget(self.bunjang_all_button, 1, 1)
        outer.addWidget(actions_widget)

        self.save_bunjang_settings_button = self.save_button
        self.publish_selected_button = self.bunjang_selected_button
        self.publish_all_button = self.bunjang_all_button
        return panel

    # -------------------------------------------------------------- loading
    def _on_refresh_clicked(self, *_args: object) -> None:
        self._brand_sold_stats_loaded = False
        self.refresh()
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"번장 작업실 새로고침 완료 · 대기 {len(self._skus):,}벌 ({ts})"
        self.progress_label.setText(msg)
        self.status_message.emit(msg)

    def refresh(self, *_args: object) -> None:
        """Reload Bunjang-unregistered drafts while preserving selection."""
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
        try:
            snapshot = self._studio_repository.load_workspace("UNLISTED")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        self._skus = sorted(snapshot.skus, key=lambda sku: sku.sku_code)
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
            card = ChannelSkuCard(
                sku,
                load_sku_thumbnail(self._sku_repository, sku.sku_id),
                f"{sku.base_list_price_krw:,}원",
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
        self.title_input.clear()
        self.price_input.setValue(0)
        self.tags_input.clear()
        self.body_edit.clear()
        self.copy_preview.clear()
        self.ai_price_label.setText("AI 추천가: - (분석 전)")
        self.ai_price_button.setEnabled(False)
        self._update_title_counter()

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
        bundle = self._build_copy()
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
        self.title_input.setText(bundle.title if bundle is not None else sku.title)
        self.price_input.setValue(sku.base_list_price_krw)
        self.tags_input.setText(", ".join(_tags_from_attributes(sku)))
        self.body_edit.setPlainText(bundle.body if bundle is not None else "")
        recommended = _recommended_price(sku)
        self.ai_price_button.setEnabled(recommended is not None)
        self.ai_price_label.setText(
            f"AI 추천가: {recommended:,}원" if recommended is not None
            else "AI 추천가: - (분석 전)"
        )
        self._update_title_counter()
        self._update_preview()
        self._sync_card_selection(sku.sku_id)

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
        """Build the Bunjang copy bundle for the active SKU and price."""
        sku = self._current_sku
        if sku is None:
            return None
        price = self.price_input.value()
        return build_platform_copy(
            sku,
            channel=ChannelCode.BUNJANG,
            plain_description=(self.store_profile_id == "damine"),
            price_override_krw=price if price > 0 else None,
        )

    def _on_title_changed(self, *_args: object) -> None:
        self._update_title_counter()
        self._update_preview()

    def _update_title_counter(self) -> None:
        count = len(self.title_input.text())
        self.title_counter_label.setText(f"{count} / {BUNJANG_TITLE_LIMIT}자")
        over_limit = count > BUNJANG_TITLE_LIMIT
        self.title_counter_label.setStyleSheet(
            f"color: {WARNING}; font-weight: 700;"
            if over_limit
            else f"color: {MUTED}; font-size: 11px;"
        )
        self.title_input.setProperty("overLimit", over_limit)
        if hasattr(self, "auto_trim_title_button"):
            self.auto_trim_title_button.setEnabled(over_limit)
        style = self.title_input.style()
        if style is not None:
            style.unpolish(self.title_input)
            style.polish(self.title_input)

    def _auto_trim_title(self) -> None:
        from nnos.domain.bunjang_validator import trim_bunjang_title

        trimmed = trim_bunjang_title(self.title_input.text())
        self.title_input.setText(trimmed)

    def _on_price_changed(self, *_args: object) -> None:
        self._update_preview()

    def _apply_ai_price(self) -> None:
        sku = self._current_sku
        if sku is None:
            return
        recommended = _recommended_price(sku)
        if recommended is None:
            self.status_message.emit("적용할 AI 추천가가 없습니다.")
            return
        self.price_input.setValue(recommended)
        self.status_message.emit(f"AI 추천가 {recommended:,}원을 적용했습니다.")

    def _update_preview(self, *_args: object) -> None:
        from nnos.domain.bunjang_validator import (
            BUNJANG_MAX_TAGS,
            validate_bunjang_listing,
        )

        title = self.title_input.text().strip()
        body = self.body_edit.toPlainText().strip()
        price = self.price_input.value()
        tags = self._parse_tags()
        if hasattr(self, "tags_counter_label"):
            self.tags_counter_label.setText(f"{len(tags)} / {BUNJANG_MAX_TAGS}개")
            self.tags_counter_label.setStyleSheet(
                f"color: {WARNING}; font-weight: 700;"
                if len(tags) > BUNJANG_MAX_TAGS
                else f"color: {MUTED}; font-size: 11px;"
            )
        if hasattr(self, "validation_badge"):
            if self._current_sku is None:
                self.validation_badge.setText("번장 규격: 상품 선택 필요")
                self.validation_badge.setStyleSheet(f"color: {MUTED};")
            else:
                result = validate_bunjang_listing(
                    title=title,
                    price_krw=price,
                    tags=tags,
                    plain_description=(self.store_profile_id == "damine"),
                    description=body,
                )
                if not result.ok:
                    self.validation_badge.setText(f"⚠️ 규격 오류: {result.summary_text}")
                    self.validation_badge.setStyleSheet(
                        f"color: {WARNING}; font-weight: 700;"
                    )
                elif result.warnings:
                    self.validation_badge.setText(f"ℹ️ 확인 권장: {result.summary_text}")
                    self.validation_badge.setStyleSheet(f"color: {WARNING};")
                else:
                    self.validation_badge.setText(f"✅ {result.summary_text}")
                    self.validation_badge.setStyleSheet(
                        f"color: {SUCCESS}; font-weight: 600;"
                    )
        self.copy_preview.setPlainText(
            f"{title}\n\n{body}\n\n가격: {price:,}원"
        )

    def _parse_tags(self) -> list[str]:
        raw = self.tags_input.text().replace("#", " ")
        tokens: list[str] = []
        for part in raw.split(","):
            tokens.extend(token for token in part.split() if token)
        return list(dict.fromkeys(tokens))

    # ---------------------------------------------------------------- save
    def save_settings(self) -> None:
        """Persist Bunjang title/body/tags and the base list price."""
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
        copies["bunjang"] = {
            "title": self.title_input.text().strip(),
            "body": self.body_edit.toPlainText().strip(),
        }
        attributes["platform_copies"] = copies
        attributes["hashtags"] = self._parse_tags()
        attributes["user_edited_fields"] = sorted(
            _edited_fields(attributes) | {"bunjang_title", "bunjang_body"}
        )
        fields: dict[str, object] = {
            "base_list_price_krw": self.price_input.value(),
            "attributes": attributes,
        }
        try:
            updated = command(sku.sku_id, sku.lock_version, fields)
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        self.status_message.emit(
            f"{getattr(updated, 'sku_code', sku.sku_code)} 번장 세팅을 저장했습니다."
        )
        self._current_sku = updated if isinstance(updated, Sku) else sku
        self.skus_changed.emit((sku.sku_id,))
        self.refresh()
        self.select_sku(sku.sku_id)

    # ------------------------------------------------------------- publish
    def publish_selected(self) -> None:
        """Publish the selected SKUs to Bunjang."""
        sku_ids = self._selected_sku_ids()
        if not sku_ids:
            self.status_message.emit("번개 등록할 상품을 선택하세요.")
            return
        self._start_publish(sku_ids, all_items=False)

    def publish_selected_instant(self) -> None:
        """Publish selected SKUs immediately via m.bunjang.co.kr/products/new."""
        sku_ids = self._selected_sku_ids()
        if not sku_ids:
            self.status_message.emit("즉시 올릴 상품을 선택하세요.")
            return
        command = getattr(self._runtime, "publish_bunjang_instant", None)
        if not callable(command):
            self.status_message.emit("번개장터 즉시 올리기 서비스가 연결되지 않았습니다.")
            return
        ids = tuple(dict.fromkeys(sku_ids))
        self._task_sku_ids = ids

        def operation(report) -> object:
            report(f"단건 즉시 올리기 준비 · {len(ids)}벌")
            return call_with_supported_kwargs(
                command,
                list(ids),
                submit=True,
                progress_callback=progress_callback(report),
            )

        self._run_task(f"선택 상품 즉시 올리기 중 · {len(ids)}벌", operation)

    def publish_all(self) -> None:
        """Publish every Bunjang-unregistered draft in the current list."""
        sku_ids = [sku.sku_id for sku in self._skus]
        if not sku_ids:
            self.status_message.emit("번개 등록할 상품이 없습니다.")
            return
        if self.isVisible():
            answer = QMessageBox.question(
                self,
                "번개장터 전체 등록",
                f"번개장터 미등록 상품 {len(sku_ids)}벌을 일괄 등록합니다. "
                "진행하시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self._start_publish(sku_ids, all_items=True)

    def _start_publish(
        self, sku_ids: Sequence[str], *, all_items: bool
    ) -> None:
        command = getattr(self._runtime, "publish_bunjang_batch", None)
        if not callable(command):
            self.status_message.emit("번개장터 일괄 등록 서비스가 연결되지 않았습니다.")
            return
        ids = tuple(dict.fromkeys(sku_ids))
        self._task_sku_ids = ids
        label = "번개 전체 등록" if all_items else "번개 선택 등록"

        def operation(report) -> object:
            report(f"{label} 준비 · {len(ids)}벌")
            return call_with_supported_kwargs(
                command,
                list(ids),
                submit=True,
                progress_callback=progress_callback(report),
            )

        self._run_task(f"{label} 중...", operation)

    def _finish_publish(self, result: object) -> None:
        ids = self._task_sku_ids
        self._task_sku_ids = ()
        self.refresh()
        self.skus_changed.emit(ids)
        summary = (
            result.strip()
            if isinstance(result, str) and result.strip()
            else f"번개장터 일괄 등록 완료 · {len(ids)}벌"
        )
        has_failure = "실패/미준비 0벌" not in summary and (
            "실패" in summary or "오류" in summary or "Error" in summary
        )
        self.progress_label.setText(summary)
        self.status_message.emit(summary)
        if self.isVisible():
            if has_failure:
                QMessageBox.warning(self, "번개장터 등록 결과 (일부 확인 필요)", summary)
            else:
                QMessageBox.information(self, "번개장터 등록 완료", summary)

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
        if self.isVisible():
            QMessageBox.warning(self, "번개장터 등록 실패", message)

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
        text = self.copy_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.status_message.emit("번장 문구를 클립보드에 복사했습니다.")


__all__ = ["BUNJANG_TITLE_LIMIT", "BunjangStudioView"]

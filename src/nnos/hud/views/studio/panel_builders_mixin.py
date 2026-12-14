"""Panel builder mixin for StudioWorkspace (PR-79)."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from PyQt6.QtCore import (
    QSize,
    Qt,
)
from PyQt6.QtGui import (
    QKeySequence,
    QShortcut,
)
from PyQt6.QtWidgets import (
    QComboBox,
    QFormLayout,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import GenderTarget, ShotType
from nnos.hud.widgets.design_system import (
    style_surface_card,
)

from .widgets import (
    _INVENTORY_CARD_QSS,
    _SHOT_LABELS,
    _STATE_FILTERS,
    _ChipGroup,
    _FilmstripList,
    _InventoryList,
    _ReviewCanvas,
)

FolderImport = Callable[[Path], object]
AnalyzeCommand = Callable[..., object]
StudioCommand = Callable[..., object]
TryonCommand = Callable[[str], object]
SaveCommand = Callable[[str, int, dict[str, object]], Sku]
ShotTypeCommand = Callable[[str, ShotType], SkuMedia]
RegroupCommand = Callable[[str], tuple[str, ...]]
ChannelCommand = Callable[[str, str], object]
LookbookCommand = Callable[[str, str], object]
BatchBunjangCommand = Callable[..., object]
ManualBunjangExportCommand = Callable[[list[str], Path], object]
RecordSaleOutcomeCommand = Callable[[str, int, str, str], object]
BunjangRecoveryImport = Callable[[Path], object]
HideBunjangCommand = Callable[[list[str]], object]
PushBunjangUpdatesCommand = Callable[..., object]
SetBunjangHiddenBatchCommand = Callable[..., object]
DeleteBunjangRemoteCommand = Callable[..., object]
BunjangLiveListSyncCommand = Callable[[], object]
ProgressReporter = Callable[[int, int, str], None]
BackgroundOperation = Callable[[ProgressReporter], object]
_PROGRESS_THROTTLE_NS = 120_000_000
_THUMBNAIL_CACHE_LIMIT = 512




class StudioPanelBuildersMixin:
    """Builds toolbar, inventory list, media canvas, and review panel."""

    def _build_toolbar(self) -> QWidget:
        toolbar = QHBoxLayout()
        toolbar.setSpacing(8)
        self.import_button = QPushButton("📁 폴더 불러오기")
        self.import_button.setToolTip("촬영 사진 폴더를 불러와 상품별 자동 그룹핑합니다.")
        self.import_button.clicked.connect(self._choose_folder)
        self._job_buttons.append(self.import_button)
        toolbar.addWidget(self.import_button)

        self.analyze_and_cutout_button = QPushButton("⚡ AI 분석 + 누끼")
        self.analyze_and_cutout_button.setProperty("variant", "primary")
        self.analyze_and_cutout_button.setToolTip(
            "선택 상품(또는 미분석 전체)의 AI 분석과 스튜디오 누끼를 한 번에 실행합니다."
        )
        self.analyze_and_cutout_button.clicked.connect(self._run_analyze_and_cutout)
        self._job_buttons.append(self.analyze_and_cutout_button)
        toolbar.addWidget(self.analyze_and_cutout_button)

        # Compact dropdown grouping secondary/power AI & cutout actions (zero toolbar clutter)
        self.advanced_jobs_button = QToolButton()
        self.advanced_jobs_button.setText("⚙ 세부 작업 ▾")
        self.advanced_jobs_button.setToolTip(
            "단독 AI 분석, 캐시 무시 재분석, 누끼 단독, 배경 재합성, 고가 착샷 생성"
        )
        self.advanced_jobs_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.advanced_jobs_button.setFixedHeight(32)
        adv_menu = QMenu(self.advanced_jobs_button)
        adv_menu.addAction("✨ 선택 AI 분석만", self._analyze_selected)
        adv_menu.addAction("✨ 전체 AI 분석만", self._analyze_all)
        adv_menu.addAction("🔄 캐시 무시 재분석 (선택)", self._force_refresh_selected)
        adv_menu.addSeparator()
        adv_menu.addAction("🎨 선택 스튜디오 누끼만", lambda: self._run_studio("shadow"))
        adv_menu.addAction("🎨 전체 스튜디오 누끼만", self._run_studio_all)
        adv_menu.addAction("🖼 배경 변경 재합성 (선택)", self._apply_studio_background)
        if self.channel_mode != "BAND":
            adv_menu.addSeparator()
            adv_menu.addAction(
                "📸 고가 착샷 생성 (OpenRouter)", self._request_openrouter_lookbook
            )
        if self._show_vton_controls:
            adv_menu.addAction("👗 프리미엄 착샷 (선택 1벌)", self._request_premium_tryon)
        self.advanced_jobs_button.setMenu(adv_menu)
        self._job_buttons.append(self.advanced_jobs_button)
        toolbar.addWidget(self.advanced_jobs_button)

        # Keep hidden backing buttons for backward compatibility with existing callers/tests
        self.analyze_selected_button = QPushButton("✨ 선택 AI 분석")
        self.analyze_selected_button.clicked.connect(self._analyze_selected)
        self.analyze_selected_button.setVisible(False)
        self.force_refresh_selected_button = QPushButton("🔄 캐시 무시 재분석")
        self.force_refresh_selected_button.clicked.connect(self._force_refresh_selected)
        self.force_refresh_selected_button.setVisible(False)
        self.analyze_all_button = QPushButton("✨ 전체 AI 분석")
        self.analyze_all_button.clicked.connect(self._analyze_all)
        self.analyze_all_button.setVisible(False)
        self.cutout_button = QPushButton("🎨 스튜디오 누끼")
        self.cutout_button.clicked.connect(lambda: self._run_studio("shadow"))
        self.cutout_button.setVisible(False)
        self.studio_all_button = QPushButton("🎨 전체 스튜디오 누끼")
        self.studio_all_button.clicked.connect(self._run_studio_all)
        self.studio_all_button.setVisible(False)
        self.apply_studio_background_button = QPushButton("배경 변경 재합성")
        self.apply_studio_background_button.clicked.connect(self._apply_studio_background)
        self.apply_studio_background_button.setVisible(False)
        self.lookbook_button = QPushButton("✨ 고가 착샷 생성 (OpenRouter)")
        self.lookbook_button.clicked.connect(self._request_openrouter_lookbook)
        self.lookbook_button.setVisible(False)
        self.vton_button = QPushButton("👗 프리미엄 착샷 (선택 1벌)")
        self.vton_button.clicked.connect(self._request_premium_tryon)
        self.vton_button.setVisible(False)

        self.studio_background_combo = QComboBox()
        self.studio_background_combo.setToolTip("스튜디오 누끼 배경 스타일 선택")
        for label, value in (
            ("자동 배경", "AUTO"),
            ("오프화이트", "EDITORIAL_OFFWHITE"),
            ("쿨그레이", "SOFT_COOL_GRAY"),
            ("웜스톤", "WARM_STONE"),
            ("순백", "PURE_WHITE"),
        ):
            self.studio_background_combo.addItem(label, value)
        for filename in self._custom_backgrounds:
            self.studio_background_combo.addItem(f"사용자 배경 · {filename}", filename)
        background_index = self.studio_background_combo.findData(self._studio_background_default)
        self.studio_background_combo.setCurrentIndex(max(0, background_index))
        toolbar.addWidget(self.studio_background_combo)

        toolbar.addStretch(1)
        self.state_filter = QComboBox()
        for label, state in _STATE_FILTERS:
            self.state_filter.addItem(label, state)
        self.state_filter.currentIndexChanged.connect(self.refresh)
        self._job_buttons.append(self.state_filter)
        toolbar.addWidget(QLabel("상태"))
        toolbar.addWidget(self.state_filter)

        self.refresh_button = QPushButton("🔄")
        self.refresh_button.setProperty("variant", "subtle")
        self.refresh_button.setToolTip("작업실 목록 새로고침")
        self.refresh_button.setFixedWidth(36)
        self.refresh_button.clicked.connect(self._on_refresh_clicked)
        self._job_buttons.append(self.refresh_button)
        toolbar.addWidget(self.refresh_button)
        container = QWidget()
        container.setLayout(toolbar)
        return container

    def _build_inventory_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        panel.setMinimumWidth(300)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        layout.addWidget(QLabel("재고 · 상품"))
        self.inventory_list = _InventoryList()
        self.inventory_list.setObjectName("inventoryList")
        self.inventory_list.setStyleSheet(_INVENTORY_CARD_QSS)
        self.inventory_list.setMinimumWidth(0)
        self.inventory_list.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.inventory_list.setSpacing(4)
        self.inventory_list.setUniformItemSizes(False)
        self.inventory_list.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.select_all_shortcut = QShortcut(
            QKeySequence(QKeySequence.StandardKey.SelectAll), self.inventory_list
        )
        self.select_all_shortcut.setContext(Qt.ShortcutContext.WidgetShortcut)
        self.select_all_shortcut.activated.connect(self.inventory_list.selectAll)
        self.inventory_list.currentItemChanged.connect(self._select_sku)
        self.inventory_list.itemSelectionChanged.connect(
            self._sync_inventory_card_selection
        )
        self.inventory_list.itemSelectionChanged.connect(self._update_restore_button)
        self.inventory_list.itemSelectionChanged.connect(self._update_bunjang_hide_button)
        self.inventory_list.delete_pressed.connect(self.delete_selected_skus)
        layout.addWidget(self.inventory_list, 1)
        actions = QHBoxLayout()
        self.merge_button = QPushButton("그룹 병합")
        self.merge_button.clicked.connect(self.merge_selected_skus)
        actions.addWidget(self.merge_button)
        self.split_button = QPushButton("사진 분할")
        self.split_button.clicked.connect(self.split_selected_media)
        actions.addWidget(self.split_button)
        self.delete_button = QPushButton("삭제")
        self.delete_button.clicked.connect(self.delete_selected_skus)
        actions.addWidget(self.delete_button)
        self.restore_button = QPushButton("복구")
        self.restore_button.setEnabled(False)
        self.restore_button.clicked.connect(self.restore_selected_skus)
        actions.addWidget(self.restore_button)
        layout.addLayout(actions)
        self.regroup_button = QPushButton("자동 재분할")
        self.regroup_button.clicked.connect(self.regroup_current_sku)
        self._job_buttons.append(self.regroup_button)
        layout.addWidget(self.regroup_button)
        return panel

    def _build_media_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(10, 10, 10, 10)
        header = QHBoxLayout()
        self.preview_title = QLabel("대표 사진")
        header.addWidget(self.preview_title)
        header.addStretch(1)
        self.compare_button = QPushButton("원본 ↔ 스튜디오")
        self.compare_button.clicked.connect(self._cycle_preview_mode)
        header.addWidget(self.compare_button)
        self.delete_photo_button = QPushButton("🗑 선택 사진 삭제")
        self.delete_photo_button.setToolTip(
            "현재 선택한 사진 1장을 상품에서 제거합니다. 원본 파일은 보존됩니다."
        )
        self.delete_photo_button.clicked.connect(self.delete_selected_photo)
        header.addWidget(self.delete_photo_button)
        layout.addLayout(header)
        self.image_canvas = _ReviewCanvas()
        self.image_canvas.delete_pressed.connect(self.delete_selected_photo)
        layout.addWidget(self.image_canvas, 1)
        self.filmstrip = _FilmstripList()
        self.filmstrip.setObjectName("filmstrip")
        self.filmstrip.setStyleSheet(_INVENTORY_CARD_QSS)
        self.filmstrip.setViewMode(QListWidget.ViewMode.IconMode)
        self.filmstrip.setFlow(QListWidget.Flow.LeftToRight)
        self.filmstrip.setWrapping(False)
        self.filmstrip.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.filmstrip.setMovement(QListWidget.Movement.Static)
        self.filmstrip.setSelectionMode(
            QListWidget.SelectionMode.ExtendedSelection
        )
        self.filmstrip.setIconSize(QSize(88, 88))
        self.filmstrip.setGridSize(QSize(100, 100))
        self.filmstrip.setSpacing(3)
        self.filmstrip.setFixedHeight(118)
        self.filmstrip.setHorizontalScrollMode(
            QListWidget.ScrollMode.ScrollPerPixel
        )
        self.filmstrip.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.filmstrip.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
        )
        self.filmstrip.currentItemChanged.connect(self._select_media)
        self.filmstrip.itemSelectionChanged.connect(
            self._update_filmstrip_selection
        )
        self.filmstrip.delete_pressed.connect(self.delete_selected_photo)
        layout.addWidget(self.filmstrip)
        order_row = QHBoxLayout()
        self.set_primary_button = QPushButton("대표 이미지 지정")
        self.set_primary_button.clicked.connect(self.set_selected_media_primary)
        order_row.addWidget(self.set_primary_button)
        self.move_media_up_button = QPushButton("순서 앞")
        self.move_media_up_button.clicked.connect(lambda: self.move_selected_media(-1))
        order_row.addWidget(self.move_media_up_button)
        self.move_media_down_button = QPushButton("순서 뒤")
        self.move_media_down_button.clicked.connect(lambda: self.move_selected_media(1))
        order_row.addWidget(self.move_media_down_button)
        order_row.addStretch(1)
        layout.addLayout(order_row)
        shot_row = QHBoxLayout()
        shot_row.addWidget(QLabel("샷타입"))
        self.shot_buttons: dict[str, QPushButton] = {}
        for shot_type, label in _SHOT_LABELS.items():
            button = QPushButton(label)
            button.setCheckable(True)
            button.clicked.connect(
                lambda _checked=False, shot=shot_type: self._set_shot_type(shot)
            )
            self._job_buttons.append(button)
            self.shot_buttons[label] = button
            shot_row.addWidget(button)
        layout.addLayout(shot_row)
        return panel

    def _build_review_panel(self) -> QWidget:
        panel = QFrame()
        panel.setObjectName("card")
        style_surface_card(panel)
        root = QVBoxLayout(panel)
        root.setContentsMargins(10, 10, 10, 10)
        root.addWidget(QLabel("상품 검수"))
        self.bunjang_sync_label = QLabel("번개 연결 정보 없음")
        self.bunjang_sync_label.setObjectName("bunjangSyncState")
        self.bunjang_sync_label.setWordWrap(True)
        self.bunjang_sync_label.setProperty("role", "badge")
        root.addWidget(self.bunjang_sync_label)
        readiness_row = QVBoxLayout()
        self.bunjang_readiness_label = QLabel("번개장터 · 상품 선택 필요")
        self.bunjang_readiness_label.setObjectName("channelReadiness")
        self.fruits_readiness_label = QLabel("후루츠패밀리 · 상품 선택 필요")
        self.fruits_readiness_label.setObjectName("channelReadiness")
        self.fruits_readiness_label.setVisible(False)
        for badge in (self.bunjang_readiness_label, self.fruits_readiness_label):
            badge.setWordWrap(True)
            badge.setProperty("role", "badge")
            readiness_row.addWidget(badge)
        root.addLayout(readiness_row)
        self.channel_recommendation_badge = QLabel("채널 추천 · 상품 선택 필요")
        self.channel_recommendation_badge.setObjectName("channelRecommendation")
        self.channel_recommendation_badge.setWordWrap(True)
        self.channel_recommendation_badge.setProperty("role", "badge")
        root.addWidget(self.channel_recommendation_badge)
        copy_row = QHBoxLayout()
        self.platform_copy_combo = QComboBox()
        for label, channel in (
            ("번개장터", "BUNJANG"),
            ("네이버밴드", "BAND"),
            ("자사몰", "OWN_STORE"),
            ("후르츠", "FRUITS"),
        ):
            self.platform_copy_combo.addItem(label, channel)
        self.platform_copy_combo.currentIndexChanged.connect(
            self._update_platform_copy_preview
        )
        copy_row.addWidget(self.platform_copy_combo, 1)
        self.copy_platform_text_button = QPushButton("문구 복사")
        self.copy_platform_text_button.clicked.connect(self._copy_platform_text)
        self.platform_copy_button = self.copy_platform_text_button
        copy_row.addWidget(self.copy_platform_text_button)
        root.addLayout(copy_row)
        self.platform_copy_preview = QTextEdit()
        self.platform_copy_preview.setObjectName("platformCopyPreview")
        self.platform_copy_preview.setReadOnly(True)
        self.platform_copy_preview.setMaximumHeight(72)
        self.platform_copy_preview.setPlaceholderText("상품을 선택하면 플랫폼 문구가 표시됩니다.")
        root.addWidget(self.platform_copy_preview)
        # Publishing moved to the dedicated channel studios; keep the widgets
        # and their handlers for API compatibility but hide them from the core.
        self.platform_copy_combo.hide()
        self.platform_copy_button.hide()
        self.platform_copy_preview.hide()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        form.setContentsMargins(2, 2, 2, 2)

        price_row = QHBoxLayout()
        self.price_input = QSpinBox()
        self.price_input.setObjectName("studioPriceInput")
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        price_row.addWidget(self.price_input, 1)
        self.ai_price_button = QPushButton("AI 추천가 적용")
        self.ai_price_button.clicked.connect(self.apply_ai_recommended_price)
        self.ai_price_button.setToolTip("마지막 AI 분석에서 저장한 추천 가격을 적용합니다.")
        price_row.addWidget(self.ai_price_button)
        self.price_evidence_button = QPushButton("📊 가격 산정 근거")
        self.price_evidence_button.setObjectName("priceEvidenceButton")
        self.price_evidence_button.setToolTip(
            "저장된 국내 시세 매물과 단계별 가격 산출 근거를 확인합니다."
        )
        self.price_evidence_button.clicked.connect(self.show_price_evidence)
        self.price_evidence_button.setEnabled(False)
        price_row.addWidget(self.price_evidence_button)
        price_adjust_row = QHBoxLayout()
        price_adjust_row.setContentsMargins(0, 0, 0, 0)
        price_adjust_row.setSpacing(4)
        for amount, label in (
            (-5_000, "-5천"),
            (-1_000, "-1천"),
            (1_000, "+1천"),
            (5_000, "+5천"),
        ):
            button = QPushButton(label)
            button.setObjectName(f"priceAdjust{label.replace('+', 'plus').replace('-', 'minus')}")
            button.clicked.connect(
                lambda _checked=False, delta=amount: self.price_input.setValue(
                    max(0, self.price_input.value() + delta)
                )
            )
            button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            price_adjust_row.addWidget(button)
        price_widget = QWidget()
        price_layout = QVBoxLayout(price_widget)
        price_layout.setContentsMargins(0, 0, 0, 0)
        price_layout.setSpacing(4)
        price_layout.addLayout(price_row)
        price_layout.addLayout(price_adjust_row)
        form.addRow("가격", price_widget)
        self.price_evidence_label = QLabel("AI 추정가: - (번개 시세 표본 없음)")
        self.price_evidence_label.setObjectName("priceEvidence")
        self.price_evidence_label.setWordWrap(True)
        self.price_evidence_label.setProperty("role", "caption")
        form.addRow(self.price_evidence_label)
        self.title_input = QLineEdit()
        self.brand_input = QLineEdit()
        self.category_input = QLineEdit()
        self.model_line_input = QLineEdit()
        self.model_line_input.setPlaceholderText("예: MEXICO 66 NM")
        self.style_code_input = QLineEdit()
        self.style_code_input.setPlaceholderText("예: 1183C522-200")
        form.addRow("상품명", self.title_input)
        form.addRow("브랜드", self.brand_input)
        model_code_row = QHBoxLayout()
        model_line_column = QVBoxLayout()
        model_line_column.addWidget(QLabel("모델명/라인"))
        model_line_column.addWidget(self.model_line_input)
        style_code_column = QVBoxLayout()
        style_code_column.addWidget(QLabel("품번"))
        style_code_column.addWidget(self.style_code_input)
        model_code_row.addLayout(model_line_column)
        model_code_row.addLayout(style_code_column)
        model_code_widget = QWidget()
        model_code_widget.setLayout(model_code_row)
        form.addRow("모델 식별", model_code_widget)
        form.addRow("카테고리", self.category_input)
        self.gender_input = _ChipGroup(
            (("남성", GenderTarget.MEN.value), ("여성", GenderTarget.WOMEN.value),
             ("아동", GenderTarget.KIDS.value), ("공용", GenderTarget.UNISEX.value)),
        )
        form.addRow("성별", self.gender_input)
        size_row = QHBoxLayout()
        self.size_input = _ChipGroup(
            tuple((size, size) for size in ("XS", "S", "M", "L", "XL", "2XL", "Free"))
        )
        size_row.addWidget(self.size_input)
        self.size_custom_input = QLineEdit()
        self.size_custom_input.setPlaceholderText("직접 입력")
        self.size_custom_input.setMinimumWidth(112)
        self.size_custom_input.setMaximumWidth(148)
        self.size_custom_input.textEdited.connect(self._size_text_changed)
        for button in self.size_input.findChildren(QPushButton):
            button.clicked.connect(
                lambda _checked=False, chip=button: self.size_custom_input.setText(chip.text())
            )
        size_row.addWidget(self.size_custom_input)
        form.addRow("사이즈", size_row)
        self.condition_input = _ChipGroup(
            tuple(
                (condition, condition)
                for condition in ("새상품", "사용감 없음", "사용감 적음", "사용감 많음")
            )
        )
        form.addRow("상태", self.condition_input)
        self.color_input = QLineEdit()
        form.addRow("색상", self.color_input)
        self.description_input = QTextEdit()
        self.description_input.setMaximumHeight(94)
        form.addRow("상세 설명", self.description_input)
        self.tags_label = QLabel("태그 없음")
        self.tags_label.setWordWrap(True)
        form.addRow("태그", self.tags_label)
        scroll.setWidget(form_widget)
        root.addWidget(scroll, 1)

        self.save_button = QPushButton("💾 수정 저장")
        self.save_button.setProperty("variant", "primary")
        self.save_button.clicked.connect(self.save_current)
        reconcile_row = QHBoxLayout()
        reconcile_row.setContentsMargins(0, 0, 0, 0)
        reconcile_row.setSpacing(4)
        self.reconcile_channel_input = QComboBox()
        self.reconcile_channel_input.setPlaceholderText("미등록 대상 없음")
        self.reconcile_channel_input.setMinimumWidth(72)
        self.reconcile_channel_input.setMaximumWidth(112)
        reconcile_row.addWidget(self.reconcile_channel_input)
        self.release_reconcile_button = QPushButton(
            "✓ 미등록 확인 · 출고 보류 해제"
        )
        self.release_reconcile_button.clicked.connect(self.release_unlisted_reconcile)
        self.release_reconcile_button.setEnabled(False)
        reconcile_row.addWidget(self.release_reconcile_button, 1)
        actions_widget = QWidget()
        actions = QGridLayout(actions_widget)
        actions.setObjectName("studioActionGrid")
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setHorizontalSpacing(6)
        actions.setVerticalSpacing(5)
        actions.setColumnStretch(0, 1)
        actions.setColumnStretch(1, 1)
        actions.addWidget(self.save_button, 0, 0)
        self.bunjang_instant_button = QPushButton("🚀 번장 즉시 올리기 (단건)")
        self.bunjang_instant_button.setToolTip(
            "일괄등록 대기열 없이 m.bunjang.co.kr/products/new 에서 선택 상품을 바로 등록합니다."
        )
        self.bunjang_instant_button.setProperty("variant", "primary")
        self.bunjang_instant_button.clicked.connect(self._publish_bunjang_instant_selected)
        self._job_buttons.append(self.bunjang_instant_button)
        actions.addWidget(self.bunjang_instant_button, 0, 1)

        self.bunjang_selected_button = QPushButton("⚡ 번장 선택 일괄등록")
        self.bunjang_selected_button.setProperty("variant", "primary")
        self.bunjang_selected_button.clicked.connect(self._publish_bunjang_selected)
        self._job_buttons.append(self.bunjang_selected_button)
        actions.addWidget(self.bunjang_selected_button, 1, 0)

        self.bunjang_all_button = QPushButton("⚡ 번장 전체 일괄등록")
        self.bunjang_all_button.setProperty("variant", "subtle")
        self.bunjang_all_button.clicked.connect(self._publish_bunjang_all)
        self._job_buttons.append(self.bunjang_all_button)
        actions.addWidget(self.bunjang_all_button, 1, 1)

        self.band_solo_publish_button = QPushButton("🟢 밴드 단독 예약")
        self.band_solo_publish_button.setProperty("variant", "primary")
        self.band_solo_publish_button.clicked.connect(self._publish_band_solo_selected)
        self._job_buttons.append(self.band_solo_publish_button)
        actions.addWidget(self.band_solo_publish_button, 2, 0)

        self.open_bunjang_studio_button = QPushButton("번장 상세")
        self.open_bunjang_studio_button.setProperty("variant", "subtle")
        self.open_bunjang_studio_button.clicked.connect(self._request_open_bunjang_studio)
        self.open_band_studio_button = QPushButton("밴드 상세")
        self.open_band_studio_button.setProperty("variant", "subtle")
        self.open_band_studio_button.clicked.connect(self._request_open_band_studio)
        handoff_row = QHBoxLayout()
        handoff_row.setContentsMargins(0, 0, 0, 0)
        handoff_row.setSpacing(6)
        handoff_row.addWidget(self.open_bunjang_studio_button, 1)
        handoff_row.addWidget(self.open_band_studio_button, 1)
        handoff_widget = QWidget()
        handoff_widget.setLayout(handoff_row)
        actions.addWidget(handoff_widget, 2, 1)
        self.band_post_preview = QTextEdit()
        self.band_post_preview.setObjectName("bandPostPreview")
        self.band_post_preview.setReadOnly(True)
        self.band_post_preview.setMaximumHeight(68)
        self.band_post_preview.setPlaceholderText("밴드 게시 미리보기 (제목 + 가격)")
        self.band_post_preview.setVisible(self.channel_mode == "BAND")
        self._band_preset_widget = QWidget()
        band_preset_row = QHBoxLayout(self._band_preset_widget)
        band_preset_row.setContentsMargins(0, 0, 0, 0)
        band_preset_row.setSpacing(4)
        for preset_price, preset_label in (
            (5_000, "5천 (일반)"),
            (10_000, "1만 (패딩·코트)"),
            (15_000, "1.5만"),
            (20_000, "2만"),
        ):
            btn = QPushButton(preset_label)
            btn.clicked.connect(
                lambda _checked=False, p=preset_price: self.price_input.setValue(p)
            )
            band_preset_row.addWidget(btn, 1)
        self._band_preset_widget.setVisible(self.channel_mode == "BAND")
        if self.channel_mode == "BAND":
            form.addRow("고정가 프리셋", self._band_preset_widget)
            form.addRow("밴드 미리보기", self.band_post_preview)
            self.title_input.textChanged.connect(self._update_band_post_preview)
            self.price_input.valueChanged.connect(self._update_band_post_preview)
            for widget in (
                self.bunjang_sync_label,
                self.bunjang_readiness_label,
                self.channel_recommendation_badge,
                self.ai_price_button,
                self.price_evidence_button,
            ):
                widget.setVisible(False)
            for field_widget in (
                model_code_widget,
                self.condition_input,
                self.color_input,
                self.description_input,
                self.tags_label,
            ):
                field_widget.setVisible(False)
                label_widget = form.labelForField(field_widget)
                if label_widget is not None:
                    label_widget.setVisible(False)

        if self.channel_mode == "BUNJANG":
            self.band_solo_publish_button.setVisible(False)
            self.open_band_studio_button.setVisible(False)
        elif self.channel_mode == "BAND":
            self.bunjang_instant_button.setVisible(False)
            self.bunjang_selected_button.setVisible(False)
            self.bunjang_all_button.setVisible(False)
            self.open_bunjang_studio_button.setVisible(False)
            self.open_band_studio_button.setVisible(False)

        self.reconcile_widget = QWidget()
        self.reconcile_widget.setLayout(reconcile_row)
        self.reconcile_widget.setVisible(False)
        actions.addWidget(self.reconcile_widget, 3, 0, 1, 2)
        root.addWidget(actions_widget)
        self.review_scroll = scroll
        return panel

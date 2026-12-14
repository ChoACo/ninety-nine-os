"""Layer-5 product photo review, catalog editing, and analysis workspace."""

from __future__ import annotations

import re
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from threading import Lock
from typing import Any

from PyQt6.QtCore import (
    QItemSelectionModel,
    QSize,
    Qt,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QPixmap,
)
from PyQt6.QtWidgets import (
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidgetItem,
    QMessageBox,
    QProgressBar,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from nnos.channels.bunjang.exporter import IMAGE_LIMIT_PER_PRODUCT
from nnos.domain.categories import (
    resolve_category_id,
)
from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import ChannelCode, MediaRole, ShotType, SkuState
from nnos.domain.media_order import (
    effective_media,
)
from nnos.hud.widgets.design_system import (
    PAGE_MARGINS,
    SECTION_SPACING,
    apply_progress_state,
    make_page_header,
    style_caption,
    style_progress_bar,
)
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.hud.widgets.thumbnails import load_thumbnail_pixmap as load_thumbnail_pixmap
from nnos.intelligence.band_channel_recommender import BandChannelRecommender
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.band_studio_ai import compute_band_fixed_price_krw

from .studio import (
    _DRAFT_STATES,
    _STATE_LABELS,
    StudioAiMediaMixin,
    StudioPanelBuildersMixin,
    StudioReviewMixin,
    _BackgroundTask,
    _FilmstripThumbnail,
    _InventoryCard,
    _sku_capture_sort_key,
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




class StudioWorkspace(
    StudioPanelBuildersMixin,
    StudioAiMediaMixin,
    StudioReviewMixin,
    QWidget,
):
    """Three-column inventory, media, and product-review workspace."""

    status_message = pyqtSignal(str, arguments=())
    channel_action_requested = pyqtSignal(str, str, arguments=())
    sku_progress = pyqtSignal(str, str, arguments=())
    sku_studio_completed = pyqtSignal(str, arguments=())
    sku_analysis_saved = pyqtSignal(str, arguments=())
    skus_changed = pyqtSignal(object, arguments=())
    open_bunjang_studio_requested = pyqtSignal(str, arguments=())
    open_band_studio_requested = pyqtSignal(str, arguments=())
    task_progress = pyqtSignal(int, int, str, arguments=())
    task_finished = pyqtSignal(arguments=())

    def __init__(
        self,
        db: object,
        parent: QWidget | None = None,
        *,
        folder_import: FolderImport | None = None,
        analyze_command: AnalyzeCommand | None = None,
        studio_command: StudioCommand | None = None,
        tryon_command: TryonCommand | None = None,
        lookbook_command: LookbookCommand | None = None,
        studio_background_command: Callable[[str, str], object] | None = None,
        studio_background_default: str = "AUTO",
        custom_backgrounds: tuple[str, ...] = (),
        save_command: SaveCommand | None = None,
        shot_type_command: ShotTypeCommand | None = None,
        regroup_command: RegroupCommand | None = None,
        channel_command: ChannelCommand | None = None,
        bunjang_batch_command: BatchBunjangCommand | None = None,
        bunjang_instant_command: BatchBunjangCommand | None = None,
        hide_bunjang_command: HideBunjangCommand | None = None,
        push_bunjang_updates_command: PushBunjangUpdatesCommand | None = None,
        set_bunjang_hidden_batch_command: SetBunjangHiddenBatchCommand | None = None,
        delete_bunjang_remote_command: DeleteBunjangRemoteCommand | None = None,
        record_sale_outcome_command: RecordSaleOutcomeCommand | None = None,
        show_vton_controls: bool = False,
        band_solo_publish_command: Callable[[Sequence[str]], dict[str, Any]] | None = None,
        store_profile_id: str = "ninety_nine",
        channel_mode: str = "ALL",
        defer_initial_load: bool = False,
    ) -> None:
        super().__init__(parent)  # type: ignore[arg-type]
        self.setMinimumHeight(640)
        self._repository = SkuRepository(db)  # type: ignore[arg-type]
        self._uow = LedgerUnitOfWork(db)  # type: ignore[arg-type]
        self._studio_repository = StudioWorkspaceRepository(db)  # type: ignore[arg-type]
        self._folder_import = folder_import
        self._analyze_command = analyze_command
        self._studio_command = studio_command
        self._tryon_command = tryon_command
        self._lookbook_command = lookbook_command
        self._studio_background_command = studio_background_command
        self._studio_background_default = studio_background_default
        self._custom_backgrounds = custom_backgrounds
        self._save_command = save_command
        self._shot_type_command = shot_type_command
        self._regroup_command = regroup_command
        self._channel_command = channel_command
        self._bunjang_batch_command = bunjang_batch_command
        self._bunjang_instant_command = bunjang_instant_command
        self._hide_bunjang_command = hide_bunjang_command
        self._push_bunjang_updates_command = push_bunjang_updates_command
        self._set_bunjang_hidden_batch_command = set_bunjang_hidden_batch_command
        self._delete_bunjang_remote_command = delete_bunjang_remote_command
        self._record_sale_outcome_command = record_sale_outcome_command
        self._band_solo_publish_command = band_solo_publish_command
        normalized_mode = str(channel_mode or "ALL").strip().upper()
        self.channel_mode = (
            normalized_mode if normalized_mode in {"ALL", "BUNJANG", "BAND"} else "ALL"
        )
        self._plain_description = store_profile_id == "damine"
        self._channel_recommender = BandChannelRecommender()
        try:
            self._band_sold_brand_stats = InventoryMatrixRepository(
                db  # type: ignore[arg-type]
            ).load_band_sold_brand_counts()
        except Exception:
            self._band_sold_brand_stats = {}
        self._show_vton_controls = show_vton_controls
        self._thumbnail_cache: OrderedDict[tuple[str, int], QPixmap] = OrderedDict()
        self._sku_progress_lock = Lock()
        self._last_sku_progress_ns: dict[str, int] = {}
        self._active_task: _BackgroundTask | None = None
        self._task_outcome: tuple[bool, object] | None = None
        self._task_success_handler: Callable[[object], None] | None = None
        self._skus: list[Sku] = []
        self._media: list[SkuMedia] = []
        self._shadow_sources: dict[str, SkuMedia] = {}
        self._current_sku: Sku | None = None
        self._selected_media: SkuMedia | None = None
        self._preview_mode = "original"
        self._ai_recommended_price: int | None = None
        self._price_evidence_dialog: PriceEvidenceDialog | None = None
        self._inventory_cards: dict[str, _InventoryCard] = {}
        self._inventory_items: dict[str, QListWidgetItem] = {}
        self._filmstrip_widgets: dict[str, _FilmstripThumbnail] = {}
        self._busy_skus: dict[str, str] = {}
        self._reconcile_channels: dict[str, tuple[str, ...]] = {}
        self.sku_progress.connect(self._apply_sku_progress)
        self.sku_studio_completed.connect(self._refresh_sku_thumbnail)
        self.sku_analysis_saved.connect(self._refresh_after_analysis_sku)

        root = QVBoxLayout(self)
        root.setContentsMargins(*PAGE_MARGINS)
        root.setSpacing(SECTION_SPACING)
        self._job_buttons: list[QWidget] = []
        if self.channel_mode == "BUNJANG":
            header_title = "🎨 번장 작업실 · 촬영 · AI · 누끼"
            header_subtitle = "촬영 폴더 불러오기 · AI 분석 · 누끼 · 번개장터 즉시/일괄 등록"
        elif self.channel_mode == "BAND":
            header_title = "🎨 밴드 작업실 · 초경량 AI · 누끼 · 고정가 예약"
            header_subtitle = (
                "촬영 폴더 불러오기 · OCR/초경량 AI(제목·고정가) · 누끼 · 네이버밴드 단독 예약"
            )
        else:
            header_title = "🎨 작업실"
            header_subtitle = "촬영 · AI 분석 · 누끼 · 채널 등록 원스톱"
        root.addWidget(make_page_header(header_title, header_subtitle))
        root.addWidget(self._build_toolbar())
        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_inventory_panel())
        splitter.addWidget(self._build_media_panel())
        splitter.addWidget(self._build_review_panel())
        splitter.setStretchFactor(0, 2)
        splitter.setStretchFactor(1, 6)
        splitter.setStretchFactor(2, 4)
        root.addWidget(splitter, 1)
        status_row = QHBoxLayout()
        self.progress_label = style_caption(QLabel("대기 중"))
        self.progress_label.setMinimumWidth(240)
        status_row.addWidget(self.progress_label, 1)
        self.progress_bar = style_progress_bar(QProgressBar(), min_width=240)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        status_row.addWidget(self.progress_bar)
        root.addLayout(status_row)
        self._initial_load_done = not defer_initial_load
        if not defer_initial_load:
            self.refresh()

    @property
    def inventory_cards(self) -> dict[str, _InventoryCard]:
        """Cards keyed by SKU id, for progress-state inspection."""
        return self._inventory_cards

    def _on_refresh_clicked(self, *_args: object) -> None:
        self._thumbnail_cache.clear()
        self.refresh()
        ts = datetime.now().strftime("%H:%M:%S")
        msg = f"작업실 새로고침 완료 · {len(self._skus):,}벌 ({ts})"
        self.progress_label.setText(msg)
        self.status_message.emit(msg)

    def refresh(self, *_args: object) -> None:
        self._initial_load_done = True
        current_id = self._current_sku.sku_id if self._current_sku else None
        scrollbar = self.inventory_list.verticalScrollBar()
        assert scrollbar is not None
        scroll_val = scrollbar.value()
        prev_row = self.inventory_list.currentRow()
        selected_ids = {
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        } if hasattr(self, "inventory_list") else set()
        state = str(self.state_filter.currentData() or "") if hasattr(self, "state_filter") else ""
        snapshot = self._studio_repository.load_workspace(state)
        self._reconcile_channels = dict(snapshot.reconcile_channels)
        linked_bunjang_skus = set(snapshot.linked_bunjang_sku_ids)

        self._skus = list(snapshot.skus)
        media_by_sku = {
            sku.sku_id: self._repository.list_media(sku.sku_id) for sku in self._skus
        }
        self._skus.sort(
            key=lambda sku: _sku_capture_sort_key(
                sku.sku_code, media_by_sku[sku.sku_id]
            )
        )
        self.inventory_list.blockSignals(True)
        self.inventory_list.clear()
        self._inventory_cards.clear()
        self._inventory_items.clear()
        selected_item: QListWidgetItem | None = None
        for sku in self._skus:
            media = media_by_sku[sku.sku_id]
            visible_media = effective_media(media)
            primary = next((entry for entry in visible_media if entry.is_primary), None)
            if primary is None:
                primary = next(
                    (
                        entry
                        for entry in visible_media
                        if entry.media_role == MediaRole.STUDIO_SHADOW
                    ),
                    None,
                )
            if primary is None and visible_media:
                primary = visible_media[0]
            thumbnail = (
                self._load_cached_thumbnail(self._media_thumbnail_path(primary))
                if primary is not None
                else QPixmap()
            )
            hold_channels = self._reconcile_channels.get(sku.sku_id, ())
            bunjang_dirty = sku.attributes.get("bunjang_sync_dirty") is True
            bunjang_hidden_value = sku.attributes.get("bunjang_hidden")
            bunjang_hidden = (
                bunjang_hidden_value
                if isinstance(bunjang_hidden_value, bool)
                else None
            )
            registered_at = sku.attributes.get("bunjang_registered_at")
            bunjang_registered_at = (
                registered_at if isinstance(registered_at, str) else None
            )
            views_value = sku.attributes.get("bunjang_views")
            bunjang_views = (
                views_value
                if isinstance(views_value, int) and not isinstance(views_value, bool)
                else None
            )
            card_display_price = sku.base_list_price_krw
            if self.channel_mode == "BAND":
                fixed_price, _ = compute_band_fixed_price_krw(sku)
                card_display_price = (
                    sku.band_list_price_krw
                    if sku.band_list_price_krw and sku.band_list_price_krw > 0
                    else fixed_price
                )
            card = _InventoryCard(
                sku,
                len(visible_media),
                thumbnail,
                shipping_hold=bool(hold_channels),
                bunjang_dirty=bunjang_dirty,
                bunjang_synced=(
                    sku.sku_id in linked_bunjang_skus and not bunjang_dirty
                ),
                bunjang_hidden=bunjang_hidden,
                bunjang_registered_at=bunjang_registered_at,
                bunjang_views=bunjang_views,
                display_price_krw=card_display_price,
            )
            busy_label = self._busy_skus.get(sku.sku_id)
            if busy_label:
                card.set_progress(busy_label)
            identity = card.title_label.text()
            inventory_state = (
                "미반영"
                if bunjang_dirty
                else "출고 확인필요"
                if hold_channels
                else "동기화됨"
                if sku.sku_id in linked_bunjang_skus
                else _STATE_LABELS[sku.state]
            )
            if bunjang_hidden is not None:
                inventory_state += " · 숨김" if bunjang_hidden else " · 노출중"
            if bunjang_registered_at:
                inventory_state += f" · 등록 {bunjang_registered_at}"
            if bunjang_views is not None:
                inventory_state += f" · 조회 {bunjang_views:,}"
            item = QListWidgetItem(
                f"{identity}\n{sku.base_list_price_krw:,}원 · 사진 {len(visible_media)}장 · "
                f"{inventory_state}"
            )
            item.setData(Qt.ItemDataRole.UserRole, sku.sku_id)
            viewport = self.inventory_list.viewport()
            item.setSizeHint(
                QSize(
                    max(0, viewport.width() - 8) if viewport is not None else 0,
                    card.recommended_height,
                )
            )
            self.inventory_list.addItem(item)
            self.inventory_list.setItemWidget(item, card)
            self._inventory_cards[sku.sku_id] = card
            self._inventory_items[sku.sku_id] = item
            if sku.sku_id == current_id:
                selected_item = item
        self.inventory_list.blockSignals(False)
        if selected_item is not None:
            self.inventory_list.setCurrentItem(
                selected_item, QItemSelectionModel.SelectionFlag.NoUpdate
            )
        elif self.inventory_list.count():
            fallback_row = min(max(prev_row, 0), self.inventory_list.count() - 1)
            selected_item = self.inventory_list.item(fallback_row)
            self.inventory_list.setCurrentRow(fallback_row)
        else:
            self._current_sku = None
            self._media = []
            self._clear_review_panel()
            self._render_media()
        for sku_id in selected_ids:
            selected_to_restore = self._inventory_items.get(sku_id)
            if selected_to_restore is not None:
                selected_to_restore.setSelected(True)
        self._sync_inventory_card_selection()
        self._update_restore_button()
        if selected_item is not None and self.inventory_list.currentItem() is selected_item:
            self._select_sku(selected_item, None)
        scrollbar.setValue(min(scroll_val, scrollbar.maximum()))
        if self._current_sku is not None and hasattr(self, "bunjang_readiness_label"):
            self._update_readiness_badges(self._current_sku)
        self._update_bunjang_hide_button()

    def _update_bunjang_hide_button(self) -> None:
        if not hasattr(self, "hide_bunjang_button"):
            return
        enabled = bool(
            self._active_task is None
            and self._linked_bunjang_sku_ids(self._selected_sku_ids())
        )
        self.hide_bunjang_button.setEnabled(enabled)
        if hasattr(self, "unhide_bunjang_button"):
            self.unhide_bunjang_button.setEnabled(enabled)

    def _hide_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self,
                "번개 상품숨김",
                "선택 상품 중 원격 PID가 연결된 번개장터 상품이 없습니다.",
            )
            return
        names: list[str] = []
        for sku_id in sku_ids:
            names.append(self._bunjang_operator_label(sku_id))
        warning = (
            f"원격 PID가 연결된 번개장터 상품 {len(sku_ids)}건을 상품숨김 처리합니다.\n"
            "판매상태를 판매완료로 바꾸지 않습니다.\n\n"
            + "\n".join(f"• {name}" for name in names[:8])
        )
        if len(names) > 8:
            warning += f"\n외 {len(names) - 8}건"
        answer = QMessageBox.question(
            self,
            "번개 상품숨김 확인",
            warning + "\n\n진행하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        command = self._hide_bunjang_command
        if command is None:
            self.status_message.emit("번개장터 상품숨김 서비스가 연결되지 않았습니다.")
            return
        self._start_background_task(
            "번개장터 선택 상품숨김 중...",
            lambda _progress: command(sku_ids),
            self._finish_bunjang_hide,
        )

    def _finish_bunjang_hide(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        hidden_ids = result.get("hidden_sku_ids", ())
        self.refresh()
        if isinstance(hidden_ids, (list, tuple)) and hidden_ids:
            self.skus_changed.emit(tuple(str(sku_id) for sku_id in hidden_ids))
        self.status_message.emit(
            "번개 상품숨김 완료 · "
            f"숨김 {result.get('hidden_count', 0)}건 · "
            f"확인 필요 {result.get('failed_count', 0)}건 · "
            f"미등록/건너뜀 {result.get('skipped_count', 0)}건"
        )

    def _linked_bunjang_sku_ids(self, sku_ids: Sequence[str]) -> list[str]:
        repository = ListingRepository(self._repository.db)
        linked: list[str] = []
        for sku_id in dict.fromkeys(sku_ids):
            listings = [
                listing
                for listing in repository.list_for_sku(sku_id)
                if listing.channel_code == ChannelCode.BUNJANG
                and bool(listing.remote_listing_id)
            ]
            if listings:
                linked.append(sku_id)
        return linked

    def _push_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self, "번개 수정 반영", "선택 상품 중 번개장터에 연결된 상품이 없습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 수정 반영 확인",
            f"선택한 {len(sku_ids)}벌의 수정 내용(제목·가격·설명·태그·변경된 사진)을 "
            "번개장터에 반영합니다. (숨김 상태는 유지됩니다)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._push_bunjang_updates_command,
            "번개 반영 중...",
            "번개 수정 반영",
            "applied_count",
        )

    def _unhide_bunjang_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self,
                "번개 숨김 해제",
                "선택 상품 중 원격 PID가 연결된 번개장터 상품이 없습니다.",
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 숨김 해제 확인",
            f"선택한 {len(sku_ids)}벌의 번개장터 상품숨김을 해제합니다. 계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._set_bunjang_hidden_batch_command,
            "숨김해제 중...",
            "번개 숨김 해제",
            "changed_count",
            hidden=False,
        )

    def _delete_bunjang_remote_selected(self) -> None:
        sku_ids = self._linked_bunjang_sku_ids(self._selected_sku_ids())
        if not sku_ids:
            QMessageBox.information(
                self, "번개 원격 삭제", "선택 상품 중 번개장터에 연결된 상품이 없습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "번개 원격 삭제 확인",
            f"선택한 {len(sku_ids)}벌을 번개장터에서 영구 삭제하고 등록 연결을 해제합니다. "
            "계속하시겠습니까?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._start_bunjang_control_task(
            sku_ids,
            self._delete_bunjang_remote_command,
            "원격 삭제 중...",
            "번개 원격 삭제",
            "deleted_count",
        )

    def _start_bunjang_control_task(
        self,
        sku_ids: Sequence[str],
        command: Callable[..., object] | None,
        stage_label: str,
        action_label: str,
        success_key: str,
        *,
        hidden: bool | None = None,
    ) -> None:
        if command is None:
            self.status_message.emit(f"{action_label} 서비스가 연결되지 않았습니다.")
            return
        ids = tuple(dict.fromkeys(sku_ids))

        def operation(progress: ProgressReporter) -> object:
            if ids:
                self._emit_sku_progress(ids[0], stage_label)

            def report(current: int, total: int, sku_id: str) -> None:
                self._emit_sku_progress(sku_id, "")
                if current < total:
                    self._emit_sku_progress(ids[current], stage_label)
                progress(current, total, f"[{current}/{total}] {action_label} 중...")

            try:
                if hidden is None:
                    return command(list(ids), progress_callback=report)
                return command(list(ids), hidden=hidden, progress_callback=report)
            finally:
                for sku_id in ids:
                    self._emit_sku_progress(sku_id, "")

        def finish(payload: object) -> None:
            result = payload if isinstance(payload, Mapping) else {}
            self.refresh()
            succeeded = int(result.get(success_key, 0))
            skipped = int(result.get("skipped_count", 0))
            failed = int(result.get("failed_count", 0))
            message = f"성공 {succeeded}건 · 스킵 {skipped}건 · 실패 {failed}건"
            success_ids_key = {
                "applied_count": "applied_sku_ids",
                "changed_count": "changed_sku_ids",
                "hidden_count": "hidden_sku_ids",
                "deleted_count": "deleted_sku_ids",
            }.get(success_key)
            success_ids = result.get(success_ids_key, ()) if success_ids_key else ()
            if isinstance(success_ids, (tuple, list)) and success_ids:
                self.skus_changed.emit(tuple(str(sku_id) for sku_id in success_ids))
                labels = [
                    f"• {self._bunjang_operator_label(str(sku_id))}"
                    for sku_id in success_ids[:10]
                ]
                if len(success_ids) > 10:
                    labels.append(f"외 {len(success_ids) - 10}건")
                message += "\n\n완료 상품:\n" + "\n".join(labels)
            failures = result.get("failed", ())
            if isinstance(failures, (tuple, list)) and failures:
                reasons: list[str] = []
                for item in failures[:10]:
                    if not isinstance(item, Mapping):
                        continue
                    sku_id = str(item.get("sku_id", ""))
                    label = self._bunjang_operator_label(sku_id) if sku_id else "?"
                    reasons.append(
                        f"• {label}: {item.get('error', '알 수 없는 오류')}"
                    )
                if len(failures) > 10:
                    reasons.append(f"외 {len(failures) - 10}건")
                if reasons:
                    message += "\n\n실패 사유:\n" + "\n".join(reasons)
            skipped_details = result.get("skipped_details", ())
            if isinstance(skipped_details, (tuple, list)) and skipped_details:
                reasons = [
                    f"• {self._bunjang_operator_label(str(item.get('sku_id', '')))}: "
                    f"{item.get('reason', '수동 검수 필요')}"
                    for item in skipped_details[:10]
                    if isinstance(item, Mapping)
                ]
                if len(skipped_details) > 10:
                    reasons.append(f"외 {len(skipped_details) - 10}건")
                if reasons:
                    message += "\n\n안전 잠금으로 건너뜀:\n" + "\n".join(reasons)
            QMessageBox.information(self, f"{action_label} 완료", message)

        self._start_background_task(
            f"{action_label} 대상 {len(ids)}벌 준비 중...", operation, finish
        )

    def _bunjang_operator_label(self, sku_id: str) -> str:
        sku = self._repository.get_sku(sku_id)
        if sku is None:
            return sku_id or "?"
        remote_pid = next(
            (
                listing.remote_listing_id
                for listing in ListingRepository(self._repository.db).list_for_sku(
                    sku_id
                )
                if listing.channel_code == ChannelCode.BUNJANG
                and listing.remote_listing_id
            ),
            None,
        )
        pid = remote_pid or sku.attributes.get("bunjang_pid") or sku.sku_code
        return f"PID {pid} · {sku.title}" if sku.title else f"PID {pid}"

    def _choose_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "촬영 폴더 불러오기")
        if not folder:
            return
        if self._folder_import is None:
            self.status_message.emit("폴더 등록 서비스가 연결되지 않았습니다.")
            return
        command = self._folder_import
        self._start_background_task(
            "촬영 폴더 불러오는 중...",
            lambda progress: command(Path(folder)),
            self._finish_folder_import,
        )

    def _finish_folder_import(self, result: object) -> None:
        created_ids = getattr(result, "created_sku_ids", result)
        if not isinstance(created_ids, (tuple, list)):
            created_ids = ()
        created = tuple(str(sku_id) for sku_id in created_ids)
        duplicate_count = int(getattr(result, "duplicate_count", 0))
        liquidated_duplicate_count = int(
            getattr(result, "liquidated_duplicate_count", 0)
        )
        errors = tuple(str(error) for error in getattr(result, "errors", ()))
        message = f"불러오기 완료 · 신규 {len(created)}벌"
        if liquidated_duplicate_count:
            message += f", 기존 중복 {duplicate_count}벌(폐기 포함) 스킵"
        else:
            message += f", 기존 중복 {duplicate_count}벌 스킵"
        if errors:
            message += f" · 오류 {len(errors)}건: {'; '.join(errors[:2])}"
            if len(errors) > 2:
                message += f" 외 {len(errors) - 2}건"
        if created:
            filter_data = self.state_filter.currentData()
            if filter_data != "UNLISTED":
                unlisted_index = self.state_filter.findData("UNLISTED")
                if unlisted_index >= 0:
                    self.state_filter.setCurrentIndex(unlisted_index)
            self._current_sku = self._repository.get_sku(created[0])
        self.refresh()
        self.status_message.emit(message)
        if not created and liquidated_duplicate_count:
            guidance = (
                f"이미 폐기된 상품 {liquidated_duplicate_count}벌이 있습니다. "
                "상단 필터를 '폐기'로 바꾸어 복구하거나 새 폴더를 선택하세요."
            )
            QMessageBox.information(self, "이미 폐기된 상품", guidance)

    def _update_restore_button(self, *_args: object) -> None:
        if not hasattr(self, "restore_button"):
            return
        state_filter = str(self.state_filter.currentData() or "")
        eligible_filter = state_filter in {"ACTIVE", SkuState.LIQUIDATED.value}
        selected_ids = self._selected_ids()
        selected_skus = [
            self._repository.get_sku(sku_id) for sku_id in selected_ids
        ]
        self.restore_button.setEnabled(
            eligible_filter
            and bool(selected_skus)
            and all(
                sku is not None and sku.state == SkuState.LIQUIDATED
                for sku in selected_skus
            )
        )

    def restore_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if not self.restore_button.isEnabled() or not sku_ids:
            self.status_message.emit("복구할 폐기 상품을 선택하세요.")
            return
        try:
            restored = self._studio_repository.restore_liquidated_skus(
                sku_ids, actor="studio_workspace"
            )
            self.status_message.emit(f"폐기 상품 {len(restored)}개를 촬영 상태로 복구했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _selected_ids(self) -> tuple[str, ...]:
        selected = sorted(
            self.inventory_list.selectedItems(),
            key=self.inventory_list.row,
        )
        current = self.inventory_list.currentItem()
        if not selected and current is not None:
            selected = [current]
        return tuple(
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in selected
        )

    def delete_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if not sku_ids:
            self.status_message.emit("삭제할 상품을 선택하세요.")
            return
        selected_skus = [self._repository.get_sku(sku_id) for sku_id in sku_ids]
        if any(sku is None for sku in selected_skus):
            self.status_message.emit("선택한 상품을 원장에서 찾을 수 없습니다.")
            return
        if any(sku.state == SkuState.SOLD for sku in selected_skus if sku):
            self.status_message.emit("판매 완료 상품은 삭제할 수 없습니다.")
            return
        liquidated_ids = tuple(
            sku_id
            for sku_id, sku in zip(sku_ids, selected_skus, strict=True)
            if sku is not None and sku.state == SkuState.LIQUIDATED
        )
        if len(liquidated_ids) == len(sku_ids):
            confirmation = (
                f"선택한 폐기 상품 {len(liquidated_ids)}건을 원장 DB에서 영구 삭제합니다.\n"
                "(원본 사진 파일은 유지되며 같은 폴더를 다시 불러올 수 있습니다)\n\n"
                "계속하시겠습니까?"
            )
        else:
            confirmation = ""
        unlisted_ids: list[str] = []
        for sku_id, sku in zip(sku_ids, selected_skus, strict=True):
            assert sku is not None
            if sku.state == SkuState.LIQUIDATED:
                continue
            has_listing = self._sku_has_listing(sku_id)
            if sku.state in _DRAFT_STATES and not has_listing:
                unlisted_ids.append(sku_id)
        unlisted_count = len(unlisted_ids)
        registered_count = len(sku_ids) - unlisted_count - len(liquidated_ids)
        if confirmation:
            pass
        elif liquidated_ids:
            confirmation = (
                f"폐기 {len(liquidated_ids)}건은 원장 DB에서 영구 삭제하고, "
                f"미등록 {unlisted_count}건은 완전 삭제, 등록 완료 {registered_count}건은 "
                "폐기 처리합니다. 진행하시겠습니까?"
            )
        elif unlisted_count and not registered_count:
            confirmation = (
                f"선택한 미등록 상품 {unlisted_count}건을 완전히 삭제합니다"
                "(원본 사진 파일은 유지되며 재작업 가능). 진행하시겠습니까?"
            )
        elif unlisted_count:
            confirmation = (
                f"미등록 {unlisted_count}건은 완전 삭제, 등록 완료 {registered_count}건은 "
                "폐기 처리됩니다. 진행하시겠습니까?"
            )
        else:
            confirmation = (
                f"등록 완료 상품 {registered_count}건을 폐기 처리합니다. "
                "연결된 활성 채널 등록도 내림 대기 처리됩니다. 진행하시겠습니까?"
            )
        answer = QMessageBox.question(
            self,
            "상품 삭제",
            confirmation,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            result = self._studio_repository.delete_or_hard_delete_skus(
                sku_ids,
                liquidated_ids=liquidated_ids,
                actor="studio_workspace",
                reason="studio_delete",
            )
            message = (
                f"완전 삭제 {result.deleted_count}건 · 폐기 {result.liquidated_count}건"
            )
            if liquidated_ids:
                message = (
                    f"원장 영구 삭제 {result.hard_deleted_count}건 · {message}"
                )
            self.status_message.emit(message)
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _sku_has_listing(self, sku_id: str) -> bool:
        return self._studio_repository.sku_has_listing(sku_id)

    def _request_channel_action(self, channel: str) -> None:
        self._request_channel_batch(channel, self._selected_sku_ids())

    def _selected_sku_ids(self) -> list[str]:
        selected = [
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        ]
        if not selected and self._current_sku is not None:
            selected = [self._current_sku.sku_id]
        return list(dict.fromkeys(selected))

    def _unlisted_sku_ids(self) -> list[str]:
        return self._studio_repository.list_unlisted_sku_ids()

    def _ready_bunjang_ids(self, sku_ids: Sequence[str]) -> list[str]:
        ready: list[str] = []
        for sku_id in dict.fromkeys(sku_ids):
            sku = self._repository.get_sku(sku_id)
            if sku is None or not sku.title.strip() or sku.base_list_price_krw <= 0:
                continue
            try:
                resolve_category_id(sku.category, sku.gender_target)
            except (KeyError, ValueError):
                continue
            photos = effective_media(
                [
                    media
                    for media in self._repository.list_media(sku_id)
                    if media.media_role != MediaRole.STUDIO_VTON
                ]
            )
            if (
                photos
                and len(photos) <= IMAGE_LIMIT_PER_PRODUCT
                and all(Path(item.original_path).is_file() for item in photos)
            ):
                ready.append(sku_id)
        return ready

    def _publish_bunjang_selected(self) -> None:
        self._publish_bunjang(self._selected_sku_ids(), all_items=False)

    def _publish_bunjang_instant_selected(self) -> None:
        sku_ids = tuple(self._selected_sku_ids())
        if not sku_ids:
            self.status_message.emit("번장 즉시 올릴 상품을 선택하세요.")
            return
        command = self._bunjang_instant_command
        if command is None:
            self.status_message.emit("번개장터 단건 즉시 올리기 서비스가 연결되지 않았습니다.")
            return

        def operation(progress: ProgressReporter) -> object:
            for sku_id in sku_ids:
                self._emit_sku_progress(sku_id, "번장 단건 즉시 올리기 중...")
            try:
                return command(
                    list(sku_ids),
                    submit=True,
                    progress_callback=progress,
                )
            finally:
                for sku_id in sku_ids:
                    self._emit_sku_progress(sku_id, "")

        def finish(result: object) -> None:
            self.refresh()
            self.skus_changed.emit(sku_ids)
            summary = (
                result.strip()
                if isinstance(result, str) and result.strip()
                else f"번개장터 즉시 올리기 완료 · {len(sku_ids)}벌"
            )
            self.status_message.emit(summary)
            if self.isVisible():
                has_failure = "실패/미준비 0벌" not in summary and (
                    "실패" in summary or "오류" in summary or "Error" in summary
                )
                if has_failure:
                    QMessageBox.warning(self, "번개장터 즉시 올리기 결과", summary)
                else:
                    QMessageBox.information(self, "번개장터 즉시 올리기 완료", summary)

        self._start_background_task(
            f"선택 상품 {len(sku_ids)}벌 번장 즉시 올리기 중...",
            operation,
            finish,
        )

    def _publish_bunjang_all(self) -> None:
        self._publish_bunjang(self._unlisted_sku_ids(), all_items=True)

    def _publish_band_solo_selected(self) -> None:
        sku_ids = tuple(self._selected_sku_ids())
        if not sku_ids:
            self.status_message.emit("밴드 단독 예약할 상품을 선택하세요.")
            return
        command = self._band_solo_publish_command
        if command is None:
            self.status_message.emit("밴드 단독 예약 서비스가 연결되지 않았습니다.")
            return

        def operation(progress: ProgressReporter) -> object:
            progress(0, len(sku_ids), "번장 등록 없이 밴드 단독 예약 중...")
            result = command(sku_ids)
            progress(len(sku_ids), len(sku_ids), "밴드 단독 예약 결과 확인")
            return result

        def finish(result: object) -> None:
            if not isinstance(result, dict):
                self.status_message.emit("밴드 단독 예약 결과를 확인할 수 없습니다.")
                return
            shell_result = result.get("shell_band")
            succeeded = (
                int(shell_result.get("queued_count", 0))
                if isinstance(shell_result, dict)
                else int(result.get("queued_count", 0) or 0)
            )
            skipped = (
                int(result.get("skipped_count", 0) or 0)
                + int(result.get("blocked_count", 0) or 0)
                + int(result.get("skipped_ineligible_count", 0) or 0)
                + len(result.get("already_channeled", ()))
            )
            failed = int(result.get("failed_count", 0) or 0)
            self.skus_changed.emit(sku_ids)
            self.refresh()
            self.status_message.emit(
                f"밴드 단독 예약 완료 · 예약 성공 {succeeded}건 · "
                f"스킵 {skipped}건 · 실패 {failed}건"
            )

        self._start_background_task(
            f"선택 상품 {len(sku_ids)}건 밴드 단독 예약 중...",
            operation,
            finish,
        )

    def _publish_bunjang(self, sku_ids: Sequence[str], *, all_items: bool) -> None:
        ready_ids = self._ready_bunjang_ids(sku_ids)
        if not ready_ids:
            self.status_message.emit("번개장터 필수값과 사진이 준비된 상품이 없습니다.")
            return
        if all_items:
            answer = QMessageBox.question(
                self,
                "번개장터 전체 등록",
                f"번개장터 준비 완료 상품 {len(ready_ids)}벌을 일괄 등록합니다. 진행하시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        command = self._bunjang_batch_command
        if command is None:
            self.status_message.emit("번개장터 일괄 등록 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_batch(command, ready_ids)

    def _start_bunjang_batch(
        self,
        command: BatchBunjangCommand,
        sku_ids: Sequence[str],
        *,
        submit: bool = True,
    ) -> None:
        ids = tuple(dict.fromkeys(sku_ids))
        stage_label = (
            "번개장터 일괄 등록 중..." if submit else "번개장터 준비 테스트 중..."
        )

        def operation(progress: ProgressReporter) -> object:
            for sku_id in ids:
                self._emit_sku_progress(sku_id, stage_label)

            def report(current: int, total: int, label: str) -> None:
                progress(current, total, label)

            try:
                return command(
                    list(ids),
                    submit=submit,
                    progress_callback=report,
                )
            finally:
                for sku_id in ids:
                    self._emit_sku_progress(sku_id, "")

        def finish_batch(result: object) -> None:
            self.refresh()
            if submit:
                self.skus_changed.emit(ids)
                completed = self._studio_repository.count_active_bunjang_listings(ids)
                summary = (
                    result.strip()
                    if isinstance(result, str) and result.strip()
                    else f"{completed}벌 번개 등록 완료 → [상품 통합 관리]로 이동됨"
                )
                self.status_message.emit(summary)
                if self.isVisible():
                    has_failure = "실패/미준비 0벌" not in summary and (
                        "실패" in summary or "오류" in summary or "Error" in summary
                    )
                    if has_failure:
                        QMessageBox.warning(
                            self, "번개장터 일괄 등록 결과 (일부 확인 필요)", summary
                        )
                    else:
                        QMessageBox.information(self, "번개장터 일괄 등록 완료", summary)
            else:
                self.status_message.emit(str(result))

        action_label = "일괄 등록" if submit else "준비 테스트"
        self._start_background_task(
            f"번개장터 {len(ids)}벌 {action_label} 중...",
            operation,
            finish_batch,
        )

    def _request_channel_batch(self, channel: str, sku_ids: Sequence[str]) -> None:
        ids = tuple(dict.fromkeys(sku_ids))
        if not ids:
            self.status_message.emit("먼저 상품을 선택하세요.")
            return
        if self._channel_command is None:
            for sku_id in ids:
                self.channel_action_requested.emit(sku_id, channel)
            return
        command = self._channel_command

        def run_channel_batch(progress: ProgressReporter) -> object:
            results: list[str] = []
            failures: list[str] = []
            for index, sku_id in enumerate(ids, start=1):
                self._emit_sku_progress(sku_id, f"{channel} 등록 중...")
                progress(index, len(ids), f"{channel} 등록 {index}/{len(ids)}")
                try:
                    results.append(str(command(sku_id, channel)))
                except Exception as exc:
                    failures.append(f"{sku_id}: {type(exc).__name__}: {exc}")
                finally:
                    self._emit_sku_progress(sku_id, "")
            result = (
                f"{channel} 순차 등록 처리 · 성공 {len(results)}벌 · "
                f"실패 {len(failures)}벌"
            )
            if failures:
                result += " · " + " / ".join(failures[:5])
            return result

        def finish_channel(result: object) -> None:
            self.status_message.emit(str(result))
            self.refresh()

        self._start_background_task(
            f"{channel} {len(ids)}벌 순차 등록 중...",
            run_channel_batch,
            finish_channel,
        )

    def _with_sku_progress(
        self,
        sku_id: str,
        stage_label: str,
        operation: BackgroundOperation,
    ) -> BackgroundOperation:
        """Wrap a single-SKU operation with start/end progress signals."""

        def run(progress: ProgressReporter) -> object:
            self._emit_sku_progress(sku_id, stage_label)
            try:
                return operation(progress)
            finally:
                self._emit_sku_progress(sku_id, "")

        return run

    def _start_background_task(
        self,
        label: str,
        operation: BackgroundOperation,
        success_handler: Callable[[object], None],
    ) -> None:
        if self._active_task is not None:
            return
        self._clear_all_sku_progress()
        self._task_outcome = None
        self._task_success_handler = success_handler
        self.progress_bar.setVisible(True)
        apply_progress_state(
            self.progress_bar,
            0,
            0,
            label,
            status_label=self.progress_label,
            indeterminate=True,
        )
        for button in self._job_buttons:
            button.setEnabled(False)
        task = _BackgroundTask(operation, self)
        self._active_task = task
        task.progress.connect(self._update_task_progress)
        task.outcome.connect(self._record_task_outcome)
        task.finished.connect(self._finish_background_task)
        task.start()

    def _humanize_progress_label(self, label: str) -> str:
        def _replace_sku(match: re.Match[str]) -> str:
            sid = match.group(0)
            sku = self._skus_by_id.get(sid)
            if sku is None:
                return "상품"
            title = (sku.title or sku.brand or sku.sku_code or "상품").strip()
            return title[:22] + ("…" if len(title) > 22 else "")

        return re.sub(r"\bsku_[0-9a-fA-F]{12,}\b", _replace_sku, str(label or ""))

    @pyqtSlot(int, int, str)
    def _update_task_progress(self, current: int, total: int, label: str) -> None:
        clean_label = self._humanize_progress_label(label)
        self.task_progress.emit(current, total, clean_label)
        apply_progress_state(
            self.progress_bar,
            current,
            total,
            clean_label,
            status_label=self.progress_label,
        )

    @pyqtSlot(bool, object)
    def _record_task_outcome(self, succeeded: bool, result: object) -> None:
        self._task_outcome = succeeded, result

    @pyqtSlot()
    def _finish_background_task(self) -> None:
        self.task_finished.emit()
        outcome = self._task_outcome
        task = self._active_task
        self._active_task = None
        if task is not None:
            task.deleteLater()
        self._task_outcome = None
        self._clear_all_sku_progress()
        self.progress_bar.setVisible(False)
        for button in self._job_buttons:
            button.setEnabled(True)
        if outcome is None:
            return
        succeeded, result = outcome
        if succeeded:
            self.progress_label.setText("작업 완료")
            handler = self._task_success_handler
            if handler is not None:
                try:
                    handler(result)
                except Exception as exc:
                    self.status_message.emit(f"{type(exc).__name__}: {exc}")
        else:
            message = str(result)
            self.refresh()
            if message.startswith("ModelTemplateNotFoundError:"):
                guidance = (
                    "착샷 기준 모델 사진(mens_minimal_01.jpg, "
                    "womens_minimal_01.jpg, kids_minimal_01.jpg)을 "
                    "vton_templates 폴더에 넣어주세요"
                )
                self.progress_label.setText(guidance)
                self.status_message.emit(guidance)
                QMessageBox.warning(self, "CatVTON 모델 사진 필요", guidance)
            elif message.startswith("FashnConfigurationError:"):
                guidance = (
                    "fal.ai API 키가 설정되지 않았습니다. "
                    "[⚙ 설정 · 로그인] 화면에서 'fal.ai API 키 (프리미엄 착샷 전용)'를 "
                    "저장한 뒤 다시 시도하세요."
                )
                self.progress_label.setText(guidance)
                self.status_message.emit(guidance)
                QMessageBox.warning(self, "fal.ai API 키 필요", guidance)
            else:
                self.progress_label.setText(message)
                self.status_message.emit(message)
        self._task_success_handler = None

    def has_running_task(self) -> bool:
        """Return whether a background studio/channel operation is still active."""
        return self._active_task is not None

    def cancel_running_task(self) -> bool:
        """Force-stop any active background studio worker and restore controls."""
        task = self._active_task
        if task is None:
            return False
        try:
            task.requestInterruption()
            if not task.wait(300):
                task.terminate()
                task.wait(1_000)
        except Exception:
            pass
        self._active_task = None
        self._task_outcome = None
        self._task_success_handler = None
        self._clear_all_sku_progress()
        self.progress_bar.setVisible(False)
        self.progress_label.setText("⏹ 작업이 강제 중지되었습니다.")
        for button in self._job_buttons:
            button.setEnabled(True)
        self.task_finished.emit()
        self.status_message.emit("⏹ 작업실 현재 작업을 강제 중지했습니다.")
        return True

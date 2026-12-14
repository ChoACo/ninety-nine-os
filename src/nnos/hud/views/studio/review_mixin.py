"""SKU review binding, price evidence, and save/sale mixin for StudioWorkspace (PR-79)."""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import (
    QSize,
    Qt,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QLabel,
    QListWidgetItem,
    QMessageBox,
)

from nnos.channels.band.post_content import (
    clean_band_title,
    strip_no_brand_from_band_title,
)
from nnos.channels.fruits.mapper import map_sku_to_fruits
from nnos.domain.categories import (
    BUNJANG_LEAVES_BY_ID,
    is_size_exempt_category,
    resolve_category_id,
)
from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import ChannelCode, GenderTarget, MediaRole, ShotType
from nnos.domain.media_order import (
    effective_media,
)
from nnos.domain.normalization import normalize_size
from nnos.hud.theme import (
    SUCCESS,
    WARNING,
)
from nnos.hud.widgets.design_system import (
    set_badge_tint,
)
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.hud.widgets.thumbnails import load_thumbnail_pixmap
from nnos.intelligence.platform_copy_adapter import build_platform_copy
from nnos.services.band_studio_ai import compute_band_fixed_price_krw

from .widgets import (
    _STATE_LABELS,
    _non_negative_int,
    _SaleOutcomeDialog,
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




class StudioReviewMixin:
    """Binds selected SKU review form, readiness badges, and sale outcomes."""

    @pyqtSlot(str, str)
    def _apply_sku_progress(self, sku_id: str, stage_label: str) -> None:
        """Show the inline gauge only on the SKU currently being processed."""
        if self._active_task is None:
            return
        if stage_label:
            for other_id in tuple(self._busy_skus):
                if other_id != sku_id:
                    self._busy_skus.pop(other_id, None)
                    self._set_inventory_progress(other_id, None)
            self._busy_skus[sku_id] = stage_label
            self._set_inventory_progress(sku_id, stage_label)
        else:
            self._busy_skus.pop(sku_id, None)
            self._set_inventory_progress(sku_id, None)

    def _set_inventory_progress(self, sku_id: str, label: str | None) -> None:
        card = self._inventory_cards.get(sku_id)
        if card is None:
            return
        card.set_progress(label)
        item = self._inventory_items.get(sku_id)
        if item is not None:
            item.setSizeHint(QSize(280, card.recommended_height))
            self.inventory_list.updateGeometries()

    @pyqtSlot(str)
    def _refresh_sku_thumbnail(self, sku_id: str) -> None:
        """Update one inventory card as soon as its studio output is persisted."""
        card = self._inventory_cards.get(sku_id)
        if card is None:
            return
        media = self._repository.list_media(sku_id)
        visible_media = effective_media(media)
        thumbnail_media = next(
            (item for item in visible_media if item.media_role == MediaRole.STUDIO_SHADOW),
            None,
        )
        if thumbnail_media is None:
            thumbnail_media = next(
                (item for item in visible_media if item.is_primary),
                visible_media[0] if visible_media else None,
            )
        thumbnail = (
            self._load_cached_thumbnail(self._media_thumbnail_path(thumbnail_media))
            if thumbnail_media is not None
            else QPixmap()
        )
        card.thumbnail_label.setPixmap(thumbnail)
        card.photo_count_label.setText(f"사진 {len(visible_media)}장")

    def _load_cached_thumbnail(
        self, path: str, *, size: int = 72, radius: int = 10
    ) -> QPixmap:
        """Load a left-list thumbnail once per path/mtime, retaining an LRU of 512."""
        try:
            mtime_ns = Path(path).stat().st_mtime_ns
        except OSError:
            mtime_ns = -1
        key = (path, mtime_ns)
        cached = self._thumbnail_cache.get(key)
        if cached is not None:
            self._thumbnail_cache.move_to_end(key)
            return cached
        pixmap = load_thumbnail_pixmap(path, size=size, radius=radius)
        self._thumbnail_cache[key] = pixmap
        self._thumbnail_cache.move_to_end(key)
        while len(self._thumbnail_cache) > _THUMBNAIL_CACHE_LIMIT:
            self._thumbnail_cache.popitem(last=False)
        return pixmap

    @pyqtSlot(str)
    def _refresh_after_analysis_sku(self, sku_id: str) -> None:
        """Update only the saved SKU card while a batch is running."""
        self.refresh_sku_card(sku_id)

    def refresh_sku_card(self, sku_id: str) -> None:
        """Refresh one visible card's price/status text without rebuilding the list."""
        card = self._inventory_cards.get(sku_id)
        item = self._inventory_items.get(sku_id)
        if card is None or item is None:
            return
        sku = self._repository.get_sku(sku_id)
        if sku is None:
            return
        self._skus = [sku if existing.sku_id == sku_id else existing for existing in self._skus]
        card.price_label.setText(f"{sku.base_list_price_krw:,}원")
        hold = bool(self._reconcile_channels.get(sku_id, ()))
        linked = self._studio_repository.has_linked_bunjang_listing(sku_id)
        dirty = sku.attributes.get("bunjang_sync_dirty") is True
        state_text = (
            "미반영"
            if dirty
            else "출고 확인필요"
            if hold
            else "동기화됨"
            if linked
            else _STATE_LABELS[sku.state]
        )
        hidden = sku.attributes.get("bunjang_hidden")
        if isinstance(hidden, bool):
            state_text += " · 숨김" if hidden else " · 노출중"
        registered_at = sku.attributes.get("bunjang_registered_at")
        if isinstance(registered_at, str):
            state_text += f" · 등록 {registered_at}"
        views = sku.attributes.get("bunjang_views")
        if isinstance(views, int) and not isinstance(views, bool):
            state_text += f" · 조회 {views:,}"
        card.state_label.setText(state_text)
        media_count = int(card.photo_count_label.text().removeprefix("사진 ").removesuffix("장"))
        product_title = sku.title.strip() or "상품명 미입력"
        identity = f"[{sku.brand.strip()}] {product_title}" if sku.brand.strip() else product_title
        card.title_label.setText(identity)
        card.title_label.setToolTip(identity)
        item.setText(
            f"{identity}\n{sku.base_list_price_krw:,}원 · 사진 {media_count}장 · {state_text}"
        )

    def _emit_sku_progress(self, sku_id: str, stage_label: str) -> None:
        """Throttle repeated per-SKU card progress events to protect the GUI queue."""
        now = time.monotonic_ns()
        with self._sku_progress_lock:
            last = self._last_sku_progress_ns.get(sku_id, 0)
            if now - last < _PROGRESS_THROTTLE_NS:
                return
            self._last_sku_progress_ns[sku_id] = now
        self.sku_progress.emit(sku_id, stage_label)

    def _clear_all_sku_progress(self) -> None:
        visible_busy_skus = tuple(self._busy_skus)
        self._busy_skus.clear()
        for sku_id in visible_busy_skus:
            self._set_inventory_progress(sku_id, None)

    def _sync_inventory_card_selection(self, *_args: object) -> None:
        selected_ids = {
            str(item.data(Qt.ItemDataRole.UserRole))
            for item in self.inventory_list.selectedItems()
        }
        current = self.inventory_list.currentItem()
        if not selected_ids and current is not None:
            selected_ids.add(str(current.data(Qt.ItemDataRole.UserRole)))
        for sku_id, card in self._inventory_cards.items():
            card.set_selected(sku_id in selected_ids)

    def select_sku(self, sku_id: str) -> bool:
        """Refresh the list and select a SKU by stable ledger identity."""
        for attempt in range(2):
            for row in range(self.inventory_list.count()):
                item = self.inventory_list.item(row)
                if item is not None and str(item.data(Qt.ItemDataRole.UserRole)) == sku_id:
                    self.inventory_list.setCurrentRow(row)
                    self.inventory_list.scrollToItem(item)
                    return True
            if attempt == 0:
                self.state_filter.setCurrentIndex(0)
                self.refresh()
        self.status_message.emit(f"상품 작업실 목록에서 SKU를 찾지 못했습니다: {sku_id}")
        return False

    def _select_sku(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._sync_inventory_card_selection()
        if current is None:
            return
        sku_id = str(current.data(Qt.ItemDataRole.UserRole))
        self._current_sku = next((sku for sku in self._skus if sku.sku_id == sku_id), None)
        if self._current_sku is None:
            return
        self._media = self._repository.list_media(sku_id)
        self._bind_sku(self._current_sku)
        self._render_media()

    def _bind_sku(self, sku: Sku) -> None:
        self.save_button.setEnabled(True)
        bunjang_pid = sku.attributes.get("bunjang_pid")
        listing_id = self._studio_repository.latest_bunjang_remote_listing_id(
            sku.sku_id
        )
        if (not isinstance(bunjang_pid, str) or not bunjang_pid) and listing_id:
            bunjang_pid = listing_id
        if isinstance(bunjang_pid, str) and bunjang_pid:
            exposure = "숨김" if sku.attributes.get("bunjang_hidden") is True else "노출중"
            sync_state = (
                "미반영"
                if sku.attributes.get("bunjang_sync_dirty") is True
                else "동기화됨"
            )
            details = [f"번개 PID: {bunjang_pid}", exposure, sync_state]
            registered = sku.attributes.get("bunjang_registered_at")
            if isinstance(registered, str) and registered:
                details.append(f"등록 {registered}")
            views = sku.attributes.get("bunjang_views")
            if isinstance(views, int) and not isinstance(views, bool):
                details.append(f"조회 {views:,}")
            self.bunjang_sync_label.setText(" · ".join(details))
            self.bunjang_sync_label.setVisible(True)
        else:
            self.bunjang_sync_label.setText("번개 연결 정보 없음")
            self.bunjang_sync_label.setVisible(False)
        if self.channel_mode == "BAND":
            fixed_price, fixed_rationale = compute_band_fixed_price_krw(sku)
            band_display_price = (
                sku.band_list_price_krw
                if sku.band_list_price_krw and sku.band_list_price_krw > 0
                else fixed_price
            )
            self.price_input.setValue(band_display_price)
            self.price_evidence_label.setText(
                f"밴드 고정가 기준: {fixed_rationale} (시세검색 생략 · 제목+가격 전용)"
            )
        else:
            self.price_input.setValue(sku.base_list_price_krw)
        evidence = sku.attributes.get("bunjang_price_evidence")
        recommended = _non_negative_int(sku.attributes.get("ai_recommended_price_krw"))
        if recommended is None:
            recommended = _non_negative_int(sku.attributes.get("ai_suggested_price_krw"))
        if recommended is None and isinstance(evidence, Mapping):
            recommended = _non_negative_int(evidence.get("recommended_krw"))
        self._ai_recommended_price = recommended
        if self.channel_mode != "BAND":
            self.price_evidence_label.setText(self._price_evidence_text(evidence))
        self.price_evidence_label.setToolTip(
            str(evidence.get("query") or "") if isinstance(evidence, Mapping) else ""
        )
        if sku.attributes.get("price_review_required") is True:
            reason = str(
                sku.attributes.get("price_review_reason") or "고가/가격급락 수동 검수 필요"
            )
            self.status_message.emit(
                f"⚠ {reason} · 가격 확인 후 💾 수정 저장을 눌러 잠금을 해제하세요."
            )
        self.ai_price_button.setEnabled(self._ai_recommended_price is not None)
        self.price_evidence_button.setEnabled(isinstance(evidence, Mapping))
        self.ai_price_button.setText(
            "AI 추천가 적용" if self._ai_recommended_price is not None else "AI 추천가"
        )
        if self.channel_mode == "BAND":
            self.title_input.setText(clean_band_title(sku.title, sku.attributes))
        else:
            self.title_input.setText(sku.title)
        self.brand_input.setText(sku.brand)
        self.model_line_input.setText(str(sku.attributes.get("model_line") or ""))
        self.style_code_input.setText(str(sku.attributes.get("style_code") or ""))
        self.category_input.setText(sku.category)
        self.gender_input.set_selected(sku.gender_target.value)
        if self.size_input.set_selected(sku.size):
            self.size_custom_input.setText(sku.size)
        else:
            self.size_input.clear_selection()
            self.size_custom_input.setText(sku.size)
        self.condition_input.set_selected(sku.condition_grade)
        self.color_input.setText(sku.color)
        self.description_input.setPlainText(sku.description)
        raw_tags = sku.attributes.get("hashtags")
        tags = (
            [str(tag) for tag in raw_tags if str(tag).strip()]
            if isinstance(raw_tags, (list, tuple))
            else [tag.strip() for tag in raw_tags.split(",") if tag.strip()]
            if isinstance(raw_tags, str)
            else []
        )
        self.tags_label.setText(" · ".join(tags) if tags else "태그 없음")
        self._update_readiness_badges(sku)
        self._update_channel_recommendation(sku)
        self._update_platform_copy_preview()
        self._update_band_post_preview()
        self._refresh_reconcile_controls(sku.sku_id)

    def _update_channel_recommendation(self, sku: Sku) -> None:
        registered = (
            sku.attributes.get("bunjang_registered_at")
            or sku.first_listed_at
            or sku.attributes.get("first_listed_at")
        )
        days: int | None = None
        if isinstance(registered, str) and registered.strip():
            try:
                parsed = datetime.fromisoformat(registered.replace("Z", "+00:00"))
                days = max(0, (datetime.now(parsed.tzinfo).date() - parsed.date()).days)
            except ValueError:
                days = None
        views_value = sku.attributes.get("bunjang_views")
        views = (
            views_value
            if isinstance(views_value, int) and not isinstance(views_value, bool)
            else None
        )
        recommendation = self._channel_recommender.recommend(
            sku,
            bunjang_listed_days=days,
            bunjang_views=views,
            band_sold_brand_stats=self._band_sold_brand_stats,
        )
        self.channel_recommendation_badge.setText(recommendation.badge_text)
        self.channel_recommendation_badge.setToolTip(
            f"{recommendation.reason}\n신뢰도 {recommendation.confidence:.0%}"
        )

    def _update_band_post_preview(self, *_args: object) -> None:
        if not hasattr(self, "band_post_preview"):
            return
        if self.channel_mode != "BAND":
            return
        title = strip_no_brand_from_band_title(self.title_input.text().strip())
        price = int(self.price_input.value() or 0)
        self.band_post_preview.setPlainText(
            f"{title}\n{price:,}" if title else ""
        )

    def _update_platform_copy_preview(self, *_args: object) -> None:
        sku = self._current_sku
        if sku is None:
            self.platform_copy_preview.clear()
            self.copy_platform_text_button.setEnabled(False)
            return
        bundle = build_platform_copy(
            sku,
            channel=str(self.platform_copy_combo.currentData() or "BUNJANG"),
            plain_description=self._plain_description,
        )
        self.platform_copy_preview.setPlainText(
            f"{bundle.title}\n\n{bundle.body}\n\n가격: {bundle.price_krw:,}원"
        )
        self.copy_platform_text_button.setEnabled(True)

    def _copy_platform_text(self) -> None:
        text = self.platform_copy_preview.toPlainText()
        if text:
            QApplication.clipboard().setText(text)
            self.status_message.emit("플랫폼별 문구를 클립보드에 복사했습니다.")

    def _clear_review_panel(self) -> None:
        """Clear all review data when the active filter has no matching SKU."""
        self.bunjang_sync_label.setText("번개 연결 정보 없음")
        self.bunjang_sync_label.setVisible(False)
        self.channel_recommendation_badge.setText("채널 추천 · 상품 선택 필요")
        self.channel_recommendation_badge.setToolTip("")
        self.platform_copy_preview.clear()
        self.copy_platform_text_button.setEnabled(False)
        self.bunjang_readiness_label.setText("번개장터 · 상품 선택 필요")
        self.bunjang_readiness_label.setToolTip("")
        self.bunjang_readiness_label.setProperty("role", "badge")
        self.fruits_readiness_label.setText("후루츠패밀리 · 상품 선택 필요")
        self.fruits_readiness_label.setToolTip("")
        self.fruits_readiness_label.setProperty("role", "badge")
        self.price_input.setValue(0)
        self._ai_recommended_price = None
        self.ai_price_button.setText("AI 추천가 적용")
        self.ai_price_button.setEnabled(False)
        self.price_evidence_button.setEnabled(False)
        self.price_evidence_label.setText("AI 추정가: - (번개 시세 표본 없음)")
        self.price_evidence_label.setToolTip("")
        self.title_input.clear()
        self.brand_input.clear()
        self.model_line_input.clear()
        self.style_code_input.clear()
        self.category_input.clear()
        self.gender_input.clear_selection()
        self.size_input.clear_selection()
        self.size_custom_input.clear()
        self.condition_input.clear_selection()
        self.color_input.clear()
        self.description_input.clear()
        self.tags_label.setText("태그 없음")
        self.save_button.setEnabled(False)
        self.reconcile_channel_input.clear()
        self.reconcile_channel_input.setEnabled(False)
        if hasattr(self, "reconcile_widget"):
            self.reconcile_widget.setVisible(False)
        self.release_reconcile_button.setEnabled(False)
        self.release_reconcile_button.setVisible(False)

    def _price_evidence_text(self, evidence: object) -> str:
        recommended = self._ai_recommended_price
        if isinstance(evidence, Mapping):
            sample_count = _non_negative_int(evidence.get("sample_count")) or 0
            source = str(evidence.get("source") or "")
            if "market_tier" in evidence:
                final_price = _non_negative_int(evidence.get("recommended_krw"))
                details = [
                    f"추천가 {final_price:,}원" if final_price is not None else "추천가 -"
                ]
                tier_labels = {
                    "NON_MAINSTREAM": "비주류",
                    "MAINSTREAM": "주류",
                    "HIGH_END": "고가",
                }
                tier = tier_labels.get(str(evidence.get("market_tier") or ""))
                if tier:
                    details.append(tier)
                grade = str(evidence.get("visual_condition_grade") or "").strip()
                percentile = str(evidence.get("percentile_used") or "").strip()
                if grade:
                    grade_text = f"상태 {grade}"
                    if percentile.startswith("P"):
                        grade_text += f" ({percentile})"
                    details.append(grade_text)
                season_labels = {
                    "PEAK": "제철",
                    "SHOULDER": "환절기",
                    "OFF_SEASON": "역시즌",
                }
                season = season_labels.get(str(evidence.get("season_status") or ""))
                if season:
                    details.append(season)
                retail_price = _non_negative_int(evidence.get("retail_price_krw"))
                if retail_price:
                    details.append(f"신품가 참고 {retail_price:,}원")
                if evidence.get("defer_markdown_until_season") is True:
                    details.append("제철까지 마크다운 보류")
                if evidence.get("retail_anchor_warning"):
                    details.append("신품가 대비 시세 저평가 확인")
                learned_count = _non_negative_int(
                    evidence.get("learned_sample_count")
                )
                learned_multiplier = evidence.get("learned_multiplier")
                learned_basis = str(evidence.get("learned_basis") or "none")
                if (
                    learned_count is not None
                    and learned_count >= 3
                    and learned_basis != "none"
                    and isinstance(learned_multiplier, (int, float))
                    and not isinstance(learned_multiplier, bool)
                ):
                    percent = round((float(learned_multiplier) - 1.0) * 100)
                    percent_text = f"{percent:+d}%" if percent else "0%"
                    details.append(
                        f"자체학습 {percent_text} (판매 {learned_count}건)"
                    )
                return " · ".join(details)
            market_recommended = _non_negative_int(evidence.get("recommended_krw"))
            if market_recommended is not None and market_recommended > 0:
                recommended = market_recommended
            min_krw = _non_negative_int(evidence.get("min_krw")) or 0
            max_krw = _non_negative_int(evidence.get("max_krw")) or 0
            platforms_raw = evidence.get("platforms_used")
            platforms = (
                [str(value) for value in platforms_raw]
                if isinstance(platforms_raw, (tuple, list))
                else []
            )
            platform_labels = {
                "bunjang": "번개",
                "karrot": "당근",
                "joongna": "중고나라",
                "fruitsfamily": "후루츠패밀리",
            }
            if source == "global_ai_fallback":
                amount = f"{recommended:,}원" if recommended is not None else "-"
                return (
                    f"글로벌/AI 추정가: {amount} "
                    "(국내 시세 표본 부족 · 해외/아카이브 기준)"
                )
            if source in {
                "bunjang_live",
                "karrot_live",
                "joongna_live",
                "fruitsfamily_live",
                "multi_kr_live",
            } and sample_count > 0 and recommended is not None:
                used_labels = [
                    platform_labels[name]
                    for name in platforms
                    if name in platform_labels
                ]
                label = "·".join(used_labels) if used_labels else {
                    "bunjang_live": "번개",
                    "karrot_live": "당근",
                    "joongna_live": "중고나라",
                    "fruitsfamily_live": "후루츠패밀리",
                    "multi_kr_live": "국내 통합",
                }[source]
                return (
                    f"{label} 시세: {recommended:,}원 "
                    f"(표본 {sample_count}건 · {min_krw:,}~{max_krw:,}원)"
                )
            if sample_count > 0:
                prefix = (
                    f"AI 추정가: {recommended:,}원"
                    if recommended is not None
                    else "AI 추정가: -"
                )
                return f"{prefix} (번개 시세 표본 부족: {sample_count}건)"
        if recommended is not None and recommended > 0:
            return f"AI 추정가: {recommended:,}원 (번개 시세 표본 없음)"
        return "AI 추정가: - (번개 시세 표본 없음)"

    def _refresh_reconcile_controls(self, sku_id: str) -> None:
        channels = self._reconcile_channels.get(sku_id, ())
        self.reconcile_channel_input.clear()
        labels = {
            ChannelCode.BUNJANG.value: "번개장터",
            ChannelCode.FRUITS.value: "후루츠패밀리",
            ChannelCode.BAND.value: "네이버 밴드",
        }
        for channel in channels:
            self.reconcile_channel_input.addItem(
                labels.get(channel, channel), channel
            )
        enabled = bool(channels)
        if not enabled:
            self.reconcile_channel_input.setCurrentIndex(-1)
        self.reconcile_channel_input.setEnabled(enabled)
        if hasattr(self, "reconcile_widget"):
            self.reconcile_widget.setVisible(bool(enabled))
        self.reconcile_channel_input.setToolTip(
            "미등록 확인이 필요한 채널이 있는 상품을 선택하세요."
            if not enabled
            else "출고 보류 해제 대상 채널"
        )
        self.release_reconcile_button.setEnabled(enabled)

    def _request_open_bunjang_studio(self) -> None:
        sku_id = self._current_sku.sku_id if getattr(self, "_current_sku", None) is not None else ""
        self.open_bunjang_studio_requested.emit(sku_id)

    def _request_open_band_studio(self) -> None:
        sku_id = self._current_sku.sku_id if getattr(self, "_current_sku", None) is not None else ""
        self.open_band_studio_requested.emit(sku_id)

    def release_unlisted_reconcile(self, *_args: object) -> None:
        sku = self._current_sku
        channel = str(self.reconcile_channel_input.currentData() or "")
        if sku is None or not channel:
            self.status_message.emit("미등록 확인이 필요한 출고 보류 상품을 선택하세요.")
            return
        answer = QMessageBox.question(
            self,
            "미등록 확인",
            (
                "실제 마켓에 올라가지 않은 것을 확인했습니다. "
                "출고 보류를 해제하고 작업 대기로 되돌립니다."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        try:
            removed = self._repository.release_unlisted_reconcile(
                sku.sku_id,
                ChannelCode(channel),
                actor="studio_workspace",
            )
            self.status_message.emit(
                f"미등록 확인 완료 · {channel} 출고 보류 해제 ({removed}건)"
            )
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def apply_ai_recommended_price(self, *_args: object) -> None:
        """Restore the last ledgered AI suggestion to the editable price field."""
        if self._ai_recommended_price is None:
            self.status_message.emit("저장된 AI 추천가가 없습니다. AI 분석을 먼저 실행하세요.")
            return
        self.price_input.setValue(self._ai_recommended_price)
        self.status_message.emit(f"AI 추천가 {self._ai_recommended_price:,}원을 적용했습니다.")

    def show_price_evidence(self, *_args: object) -> None:
        sku = self._current_sku
        if sku is None:
            return
        evidence = sku.attributes.get("bunjang_price_evidence")
        if not isinstance(evidence, Mapping):
            return
        dialog = PriceEvidenceDialog(evidence, self)
        self._price_evidence_dialog = dialog
        dialog.exec()

    def _update_readiness_badges(self, sku: Sku | None = None) -> None:
        current = sku or self._current_sku
        if current is None:
            return
        media = effective_media(
            [
                item
                for item in self._repository.list_media(current.sku_id)
                if item.media_role != MediaRole.STUDIO_VTON
            ]
        )
        media_paths = [item.original_path for item in media]
        category_id = resolve_category_id(current.category, current.gender_target)
        leaf = BUNJANG_LEAVES_BY_ID.get(category_id)
        size = normalize_size(
            current.size,
            evidence=current.attributes.values(),
            category=current.category,
        )
        size_ok = is_size_exempt_category(current.category, category_id=category_id) or (
            bool(size.strip())
            and size.casefold() not in {"확인 필요", "미확인", "미상", "기타"}
        )
        bunjang_missing: list[str] = []
        if leaf is None:
            bunjang_missing.append("카테고리 매핑")
        if not size_ok:
            bunjang_missing.append("사이즈 매핑")
        if not current.title.strip():
            bunjang_missing.append("상품명")
        elif len(current.title.strip()) > 40:
            bunjang_missing.append("상품명(40자 초과)")
        if not current.description.strip():
            bunjang_missing.append("상세 설명")
        if current.base_list_price_krw <= 0:
            bunjang_missing.append("판매가")
        if not media_paths:
            bunjang_missing.append("사진")
        if len(media_paths) > 12:
            bunjang_missing.append("사진 수(최대 12장)")
        self._set_readiness_badge(
            self.bunjang_readiness_label,
            "번개장터",
            bunjang_missing,
            detail=(
                f"카테고리: {leaf.path if leaf is not None else '매핑 불가'} · "
                f"사이즈: {size if size_ok else '매핑 불가'}"
            ),
        )

        fruits = map_sku_to_fruits(current, photos=media_paths)
        fruits_missing = [str(field) for field in fruits["missing_fields"]]
        self._set_readiness_badge(
            self.fruits_readiness_label,
            "후루츠패밀리",
            fruits_missing,
            detail=(
                f"카테고리: {fruits['category'] or '매핑 불가'}"
                f"/{fruits['subcategory'] or '매핑 불가'} · "
                f"사이즈: {fruits['size'] or '매핑 불가'}"
            ),
        )

    @staticmethod
    def _set_readiness_badge(
        label: QLabel, channel: str, missing: list[str], *, detail: str
    ) -> None:
        if missing:
            missing_detail = "필수 누락: " + ", ".join(missing)
            label.setText(
                f"{channel} · 준비 미완료 · 필수 누락 {len(missing)} ({missing_detail})"
            )
            set_badge_tint(label, WARNING)
            label.setToolTip(detail + "\n" + missing_detail)
        else:
            label.setText(f"{channel} · 등록 준비됨 · 카테고리/사이즈/필수값 확인")
            set_badge_tint(label, SUCCESS)
            label.setToolTip(detail + "\n필수 항목 누락 없음")

    def save_current(self) -> None:
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("저장할 상품이 선택되지 않았습니다.")
            return
        if self._save_command is None:
            self.status_message.emit("상품 저장 서비스가 연결되지 않았습니다.")
            return
        try:
            raw_title = self.title_input.text().strip()
            saved_title = (
                strip_no_brand_from_band_title(raw_title)
                if self.channel_mode == "BAND"
                else raw_title
            )
            saved_description = (
                ""
                if self.channel_mode == "BAND"
                else self.description_input.toPlainText().strip()
            )
            saved_attrs: dict[str, object] = {
                **sku.attributes,
                "model_line": self.model_line_input.text().strip(),
                "style_code": self.style_code_input.text().strip(),
            }
            if self.channel_mode == "BAND":
                saved_attrs["band_only"] = True
            fields: dict[str, object] = {
                "title": saved_title,
                "brand": self.brand_input.text().strip(),
                "category": self.category_input.text().strip(),
                "size": self.size_custom_input.text().strip() or "Free",
                "gender_target": GenderTarget(
                    self.gender_input.selected_value or GenderTarget.UNISEX.value
                ),
                "condition_grade": self.condition_input.selected_value or "사용감 없음",
                "color": self.color_input.text().strip(),
                "description": saved_description,
                "base_list_price_krw": self.price_input.value(),
                "band_list_price_krw": self.price_input.value(),
                "attributes": saved_attrs,
            }
            updated = self._save_command(
                sku.sku_id,
                sku.lock_version,
                fields,
            )
            self._current_sku = updated
            self._bind_sku(updated)
            self.status_message.emit(f"{updated.sku_code} 수정 내용을 저장했습니다.")
            self.skus_changed.emit((updated.sku_id,))
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _record_sale_outcome(self, *_args: object) -> None:
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("판매 확정할 상품을 선택하세요.")
            return
        command = self._record_sale_outcome_command
        if command is None:
            self.status_message.emit("판매 확정 서비스가 연결되지 않았습니다.")
            return
        default_price = (
            sku.final_sold_price
            if sku.final_sold_price is not None and sku.final_sold_price > 0
            else sku.base_list_price_krw
        )
        dialog = _SaleOutcomeDialog(default_price, self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            command(
                sku.sku_id,
                dialog.final_price_krw,
                dialog.channel_code,
                dialog.notes,
            )
        except Exception as exc:
            detail = f"{type(exc).__name__}: {exc}"
            self.status_message.emit(detail)
            QMessageBox.warning(self, "판매 확정 실패", detail)
            return
        message = (
            f"{sku.sku_code} 상품을 {dialog.final_price_krw:,}원으로 판매 확정했습니다.\n"
            f"판매 채널: {dialog.channel_code}"
        )
        self.status_message.emit(message)
        QMessageBox.information(self, "판매 확정 완료", message)
        self.skus_changed.emit((sku.sku_id,))
        self.refresh()
        refreshed = self._repository.get_sku(sku.sku_id)
        if refreshed is not None:
            self._current_sku = refreshed
            self._bind_sku(refreshed)

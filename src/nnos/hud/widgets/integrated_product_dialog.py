"""Focused editor and Bunjang operator controls for one registered product."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from PyQt6.QtCore import QSize, Qt, QThread, pyqtSignal
from PyQt6.QtGui import QIcon
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from nnos.domain.enums import ChannelCode, GenderTarget
from nnos.domain.media_order import effective_media
from nnos.hud.theme import status_label
from nnos.hud.widgets.image_canvas import load_image_pixmap
from nnos.hud.widgets.price_evidence_dialog import PriceEvidenceDialog
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


class _ReanalyzeWorker(QThread):
    finished_ok = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, runner: object, sku_id: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._runner = runner
        self._sku_id = sku_id

    def run(self) -> None:
        try:
            if callable(self._runner):
                self._runner(self._sku_id)
        except Exception as exc:
            self.failed.emit(f"{type(exc).__name__}: {exc}")
            return
        self.finished_ok.emit()


class IntegratedProductDialog(QDialog):
    """Edit local catalog data and operate a product already linked to Bunjang."""

    def __init__(
        self,
        db: object,
        sku_id: str,
        runtime: object | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = db
        self._sku_id = sku_id
        self._runtime = runtime
        self._repository = SkuRepository(db)  # type: ignore[arg-type]
        self._media = effective_media(self._repository.list_media(sku_id))
        self._selected_media_index = 0
        self.setObjectName("integratedProductDialog")
        self.setWindowTitle("플랫폼 상품 개별 관리")
        self.resize(1_080, 760)

        sku = self._repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"상품을 찾을 수 없습니다: {sku_id}")
        self._sku = sku
        listing = next(
            (
                item
                for item in ListingRepository(db).list_for_sku(sku_id)  # type: ignore[arg-type]
                if item.channel_code == ChannelCode.BUNJANG
                and (
                    item.remote_listing_id
                    or item.listing_status.value in {"ACTIVE", "DELISTED", "SOLD_HERE"}
                )
            ),
            None,
        )
        self._listing = listing

        root = QVBoxLayout(self)
        columns = QHBoxLayout()
        columns.setSpacing(16)
        root.addLayout(columns, 1)

        photo_panel = QVBoxLayout()
        self.photo_preview = QLabel("대표 사진 없음")
        self.photo_preview.setObjectName("integratedProductPreview")
        self.photo_preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.photo_preview.setMinimumSize(380, 430)
        self.photo_preview.setStyleSheet("background: #171719; border-radius: 8px;")
        photo_panel.addWidget(self.photo_preview, 1)
        self.thumbnail_strip = QListWidget()
        self.thumbnail_strip.setObjectName("integratedProductThumbnails")
        self.thumbnail_strip.setViewMode(QListWidget.ViewMode.IconMode)
        self.thumbnail_strip.setFlow(QListWidget.Flow.LeftToRight)
        self.thumbnail_strip.setWrapping(False)
        self.thumbnail_strip.setIconSize(QSize(68, 68))
        self.thumbnail_strip.setFixedHeight(98)
        self.thumbnail_strip.currentRowChanged.connect(self._show_media)
        self._refresh_thumbnail_strip()
        photo_panel.addWidget(self.thumbnail_strip)
        photo_actions = QHBoxLayout()
        self.set_primary_button = QPushButton("대표 이미지 변경")
        self.set_primary_button.clicked.connect(self._set_primary_image)
        self.price_evidence_button = QPushButton("📊 가격 산정 근거")
        self.price_evidence_button.clicked.connect(self._show_price_evidence)
        photo_actions.addWidget(self.set_primary_button)
        photo_actions.addWidget(self.price_evidence_button)
        photo_panel.addLayout(photo_actions)
        columns.addLayout(photo_panel, 5)

        editor = QVBoxLayout()
        self.status_badge = QLabel()
        self.status_badge.setObjectName("integratedListingStatus")
        self.status_badge.setWordWrap(True)
        self.status_badge.setStyleSheet("padding: 8px; background: #25252a; border-radius: 6px;")
        editor.addWidget(self.status_badge)
        form_widget = QWidget()
        form = QFormLayout(form_widget)
        self.price_input = QSpinBox()
        self.price_input.setRange(0, 100_000_000)
        self.price_input.setSingleStep(1_000)
        self.price_input.setSuffix("원")
        self.price_input.setValue(sku.base_list_price_krw)
        form.addRow("가격", self.price_input)
        adjustments = QHBoxLayout()
        for delta, text in ((-5_000, "-5천"), (-1_000, "-1천"), (1_000, "+1천"), (5_000, "+5천")):
            button = QPushButton(text)
            button.clicked.connect(
                lambda _checked=False, change=delta: self.price_input.setValue(
                    max(0, self.price_input.value() + change)
                )
            )
            adjustments.addWidget(button)
        form.addRow("가격 조정", adjustments)
        self.title_input = QLineEdit(sku.title)
        self.brand_input = QLineEdit(sku.brand)
        self.model_line_input = QLineEdit(str(sku.attributes.get("model_line") or ""))
        self.style_code_input = QLineEdit(str(sku.attributes.get("style_code") or ""))
        self.category_input = QLineEdit(sku.category)
        self.gender_input = QComboBox()
        for value, label in (
            ("MEN", "남성"),
            ("WOMEN", "여성"),
            ("UNISEX", "공용"),
            ("KIDS", "아동"),
        ):
            self.gender_input.addItem(label, value)
        gender_index = self.gender_input.findData(sku.gender_target.value)
        self.gender_input.setCurrentIndex(max(0, gender_index))
        self.size_input = QLineEdit(sku.size)
        self.condition_input = QLineEdit(
            str(sku.attributes.get("condition") or sku.condition_grade)
        )
        self.color_input = QLineEdit(sku.color)
        self.material_input = QLineEdit(sku.material)
        self.description_input = QTextEdit()
        self.description_input.setMaximumHeight(100)
        self.description_input.setPlainText(sku.description)
        for label, widget in (
            ("상품명", self.title_input),
            ("브랜드", self.brand_input),
            ("모델명/라인", self.model_line_input),
            ("품번", self.style_code_input),
            ("카테고리", self.category_input),
            ("성별", self.gender_input),
            ("사이즈", self.size_input),
            ("상태", self.condition_input),
            ("색상", self.color_input),
            ("소재", self.material_input),
            ("상세 설명", self.description_input),
        ):
            form.addRow(label, widget)
        editor.addWidget(form_widget, 1)
        columns.addLayout(editor, 6)

        actions = QGridLayout()
        self.save_button = QPushButton("💾 수정 저장")
        self.save_button.setProperty("variant", "primary")
        self.save_button.clicked.connect(self._save)
        self.push_button = QPushButton("🔄 번개 수정 반영")
        self.push_button.setProperty("variant", "primary")
        self.push_button.clicked.connect(self._push_updates)
        self.include_photos_checkbox = QCheckBox("사진도 함께 번개에 반영")
        self.hide_button = QPushButton("👁 번개 상품숨김")
        self.hide_button.clicked.connect(lambda: self._set_hidden(True))
        self.unhide_button = QPushButton("👁‍🗨 번개 숨김 해제")
        self.unhide_button.clicked.connect(lambda: self._set_hidden(False))
        self.sale_button = QPushButton("💰 판매 확정 · 실거래가 기록")
        self.sale_button.clicked.connect(self._record_sale)
        self.reanalyze_button = QPushButton("✨ AI 재분석 · 메타 보강")
        self.reanalyze_button.setToolTip(
            "사진과 기존 확정 정보를 유지하며 AI로 메타·설명·시세를 보강합니다."
        )
        self.reanalyze_button.clicked.connect(
            lambda _checked=False: self._reanalyze_ai(force_refresh=False)
        )
        self.clean_reanalyze_button = QPushButton("🔄 캐시 무시 재분석 (처음부터)")
        self.clean_reanalyze_button.setToolTip(
            "기존 DB·잠금·캐시를 모두 무시하고 사진만으로 "
            "처음 보는 상품처럼 처음부터 다시 분석합니다."
        )
        self.clean_reanalyze_button.clicked.connect(
            lambda _checked=False: self._reanalyze_ai(force_refresh=True)
        )
        self._reanalyze_worker: _ReanalyzeWorker | None = None
        self.action_buttons = (
            self.save_button,
            self.push_button,
            self.hide_button,
            self.unhide_button,
            self.sale_button,
            self.reanalyze_button,
            self.clean_reanalyze_button,
        )
        grid_buttons = (
            self.save_button,
            self.push_button,
            self.hide_button,
            self.unhide_button,
            self.sale_button,
            self.reanalyze_button,
        )
        for index, button in enumerate(grid_buttons):
            if button is self.push_button:
                push_controls = QVBoxLayout()
                push_controls.addWidget(button)
                push_controls.addWidget(self.include_photos_checkbox)
                actions.addLayout(push_controls, index // 3, index % 3)
            elif button is self.reanalyze_button:
                ai_controls = QVBoxLayout()
                ai_controls.addWidget(button)
                ai_controls.addWidget(self.clean_reanalyze_button)
                actions.addLayout(ai_controls, index // 3, index % 3)
            else:
                actions.addWidget(button, index // 3, index % 3)
        root.addLayout(actions)
        self._bind_status()
        if self._media:
            self.thumbnail_strip.setCurrentRow(0)
        else:
            self.set_primary_button.setEnabled(False)
        self.push_button.setEnabled(bool(listing and listing.remote_listing_id))
        self.include_photos_checkbox.setEnabled(bool(listing and listing.remote_listing_id))
        self.hide_button.setEnabled(bool(listing and listing.remote_listing_id))
        self.unhide_button.setEnabled(bool(listing and listing.remote_listing_id))
        has_ai = self._resolve_reanalyze_runner() is not None
        self.reanalyze_button.setEnabled(has_ai)
        self.clean_reanalyze_button.setEnabled(has_ai)

    def _bind_status(self) -> None:
        listing = self._listing
        pid = listing.remote_listing_id if listing is not None else ""
        status = (
            status_label(listing.listing_status.value)
            if listing is not None
            else "연동 이력 없음"
        )
        registered = self._sku.attributes.get("bunjang_registered_at") or (
            listing.published_at if listing is not None else "미확인"
        )
        views = self._sku.attributes.get("bunjang_views", "미확인")
        hidden = self._sku.attributes.get("bunjang_hidden") is True
        dirty = self._sku.attributes.get("bunjang_sync_dirty") is True
        self.status_badge.setText(
            f"번개 PID: {pid or '—'} · 등록일: {registered} · 조회수: {views} · "
            f"{'숨김' if hidden else '노출'} · "
            f"{'수정 미반영' if dirty else '동기화됨'} · {status}"
        )

    def _show_media(self, index: int) -> None:
        if not 0 <= index < len(self._media):
            return
        self._selected_media_index = index
        media = self._media[index]
        pixmap = load_image_pixmap(media.studio_path or media.original_path)
        self.photo_preview.setPixmap(
            pixmap.scaled(
                self.photo_preview.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )

    def _refresh_thumbnail_strip(self, selected_media_id: str | None = None) -> None:
        self.thumbnail_strip.blockSignals(True)
        self.thumbnail_strip.clear()
        for media in self._media:
            path = media.studio_path or media.original_path
            thumbnail = load_image_pixmap(path)
            item = QListWidgetItem()
            item.setIcon(QIcon(thumbnail.scaled(68, 68, Qt.AspectRatioMode.KeepAspectRatio)))
            item.setToolTip(Path(path).name)
            item.setData(Qt.ItemDataRole.UserRole, media.media_id)
            self.thumbnail_strip.addItem(item)
        selected_index = next(
            (
                index
                for index, media in enumerate(self._media)
                if media.media_id == selected_media_id
            ),
            0,
        )
        self.thumbnail_strip.setCurrentRow(selected_index if self._media else -1)
        self.thumbnail_strip.blockSignals(False)
        if self._media:
            self._show_media(selected_index)
        else:
            self._selected_media_index = 0
            self.photo_preview.setText("대표 사진 없음")

    def _set_primary_image(self) -> None:
        if not self._media:
            return
        media = self._media[self._selected_media_index]
        all_media = sorted(
            self._repository.list_media(self._sku_id),
            key=lambda item: (item.sort_order, item.media_id),
        )
        reordered_ids = (
            media.media_id,
            *(item.media_id for item in all_media if item.media_id != media.media_id),
        )
        self._repository.reorder_media(self._sku_id, reordered_ids)
        # Re-selecting an already-primary photo is still an explicit request to
        # synchronize the representative image to Bunjang (e.g. old lookbooks).
        self._repository.mark_bunjang_sync_dirty(self._sku_id, ("images",))
        self._media = effective_media(self._repository.list_media(self._sku_id))
        self._sku = self._repository.get_sku(self._sku_id) or self._sku
        self._refresh_thumbnail_strip(media.media_id)
        self._bind_status()

    def _show_price_evidence(self) -> None:
        evidence = self._sku.attributes.get("bunjang_price_evidence")
        PriceEvidenceDialog(evidence if isinstance(evidence, Mapping) else {}, self).exec()

    def _save(self) -> None:
        attributes = dict(self._sku.attributes)
        attributes.update(
            {
                "model_line": self.model_line_input.text().strip(),
                "style_code": self.style_code_input.text().strip(),
                "condition": self.condition_input.text().strip(),
            }
        )
        fields: dict[str, object] = {
            "title": self.title_input.text().strip(),
            "brand": self.brand_input.text().strip(),
            "category": self.category_input.text().strip(),
            "gender_target": GenderTarget(str(self.gender_input.currentData())),
            "size": self.size_input.text().strip(),
            "description": self.description_input.toPlainText().strip(),
            "condition_grade": self.condition_input.text().strip(),
            "color": self.color_input.text().strip(),
            "material": self.material_input.text().strip(),
            "base_list_price_krw": self.price_input.value(),
            "band_list_price_krw": self.price_input.value(),
            "attributes": attributes,
        }
        lock_values = {
            "title": fields["title"],
            "brand": fields["brand"],
            "category": fields["category"],
            "gender_target": fields["gender_target"],
            "size": fields["size"],
            "base_list_price_krw": fields["base_list_price_krw"],
            "color": fields["color"],
            "material": fields["material"],
        }
        locked = {
            str(item)
            for item in attributes.get("manual_locked_fields", [])
            if isinstance(attributes.get("manual_locked_fields"), list)
        }
        for name, value in lock_values.items():
            previous = (
                self._sku.gender_target
                if name == "gender_target"
                else getattr(self._sku, name)
            )
            if value != previous:
                locked.add(name)
        for name in ("model_line", "style_code"):
            if attributes.get(name) != self._sku.attributes.get(name):
                locked.add(name)
        if fields["condition_grade"] != self._sku.condition_grade:
            locked.add("condition")
        if fields["color"] != self._sku.color:
            locked.add("color")
        if fields["material"] != self._sku.material:
            locked.add("material")
        if locked:
            attributes["manual_locked_fields"] = sorted(locked)
            fields["attributes"] = attributes
        saver = getattr(self._runtime, "save_studio_sku", None)
        try:
            if callable(saver):
                self._sku = saver(self._sku_id, self._sku.lock_version, fields)
            else:
                self._sku = self._repository.update_sku(
                    self._sku_id,
                    expected_lock_version=self._sku.lock_version,
                    **fields,
                )
        except Exception as exc:
            QMessageBox.warning(self, "수정 저장 실패", f"{type(exc).__name__}: {exc}")
            return
        self.accept()

    def _confirmed(self, title: str, message: str) -> bool:
        return QMessageBox.question(
            self,
            title,
            message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _run_action(self, method_name: str, *args: object, **kwargs: object) -> bool:
        command = getattr(self._runtime, method_name, None)
        if not callable(command):
            QMessageBox.warning(
                self,
                "서비스 미연결",
                f"{method_name} 서비스가 연결되지 않았습니다.",
            )
            return False
        try:
            result = command(*args, **kwargs)
        except Exception as exc:
            QMessageBox.warning(self, "번개 운영 작업 실패", f"{type(exc).__name__}: {exc}")
            return False
        if isinstance(result, Mapping) and (
            "applied_count" in result or "failed_count" in result or "failed" in result
        ):
            failures = result.get("failed", [])
            failure_items = failures if isinstance(failures, (list, tuple)) else []
            failed_count = result.get("failed_count", len(failure_items))
            failed_count = failed_count if isinstance(failed_count, int) else len(failure_items)
            if failed_count > 0 or failure_items:
                details: list[str] = []
                for failure in failure_items:
                    if isinstance(failure, Mapping):
                        sku_label = str(failure.get("sku_id") or "상품")
                        reason = str(
                            failure.get("error")
                            or failure.get("detail")
                            or "실패 사유가 제공되지 않았습니다."
                        )
                        details.append(f"• {sku_label}: {reason}")
                    else:
                        details.append(f"• {failure}")
                message = f"번개 수정 반영 실패: {failed_count}건"
                if details:
                    message = f"{message}\n" + "\n".join(details)
                QMessageBox.warning(self, "번개 수정 반영 실패", message)
                return False
            applied_count = result.get("applied_count", 0)
            QMessageBox.information(
                self,
                "번개 수정 반영 완료",
                f"번개 수정 반영이 완료되었습니다. (성공 {applied_count}건)",
            )
        self.accept()
        return True

    def _push_updates(self) -> None:
        if self._confirmed("번개 수정 반영", "저장된 수정 내용을 번개 상품에 반영할까요?"):
            if self.include_photos_checkbox.isChecked():
                try:
                    self._repository.mark_bunjang_sync_dirty(self._sku_id, ("images",))
                    self._sku = self._repository.get_sku(self._sku_id) or self._sku
                    self._bind_status()
                except Exception as exc:
                    QMessageBox.warning(
                        self,
                        "사진 반영 준비 실패",
                        f"사진 반영 상태를 기록하지 못했습니다: {type(exc).__name__}: {exc}",
                    )
                    return
            self._run_action("push_bunjang_updates", [self._sku_id])

    def _set_hidden(self, hidden: bool) -> None:
        label = "숨김" if hidden else "숨김 해제"
        if self._confirmed(f"번개 상품 {label}", f"선택 상품을 {label} 처리할까요?"):
            self._run_action("set_bunjang_hidden_batch", [self._sku_id], hidden=hidden)

    def _record_sale(self) -> None:
        from nnos.hud.widgets.sale_confirm_dialog import ManualSaleConfirmDialog

        dialog = ManualSaleConfirmDialog(
            self,
            default_price_krw=max(1, self._sku.base_list_price_krw),
            subtitle=f"{self._sku.title}",
            default_channel="KARROT",
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        price = dialog.selected_price_krw
        channel = dialog.selected_channel
        hide_bunjang = dialog.should_hide_bunjang
        self._run_action(
            "record_manual_sale_outcome",
            self._sku_id,
            price,
            channel,
            "",
        )
        if hide_bunjang:
            self._run_action("set_bunjang_hidden_batch", [self._sku_id], hidden=True)

    def _resolve_reanalyze_runner(self, *, force_refresh: bool = False):
        runtime = self._runtime
        if runtime is None:
            return None
        analyze_studio = getattr(runtime, "analyze_studio_skus", None)
        if callable(analyze_studio):
            return lambda sid: analyze_studio((sid,), force_refresh=force_refresh)
        analysis_service = getattr(runtime, "analysis_service", None)
        analyze_sku = getattr(analysis_service, "analyze_sku", None)
        if callable(analyze_sku):
            return lambda sid: analyze_sku(sid, force_refresh=force_refresh)
        return None

    def _reload_form_from_sku(self) -> None:
        sku = self._repository.get_sku(self._sku_id)
        if sku is None:
            return
        self._sku = sku
        self.price_input.setValue(sku.base_list_price_krw)
        self.title_input.setText(sku.title)
        self.brand_input.setText(sku.brand)
        self.model_line_input.setText(str(sku.attributes.get("model_line") or ""))
        self.style_code_input.setText(str(sku.attributes.get("style_code") or ""))
        self.category_input.setText(sku.category)
        gender_index = self.gender_input.findData(sku.gender_target.value)
        self.gender_input.setCurrentIndex(max(0, gender_index))
        self.size_input.setText(sku.size)
        self.condition_input.setText(
            str(sku.attributes.get("condition") or sku.condition_grade)
        )
        self.color_input.setText(sku.color)
        self.material_input.setText(sku.material)
        self.description_input.setPlainText(sku.description)
        self._bind_status()

    def _reanalyze_ai(self, *, force_refresh: bool = False) -> None:
        runner = self._resolve_reanalyze_runner(force_refresh=force_refresh)
        if runner is None:
            QMessageBox.warning(
                self,
                "AI 재분석 불가",
                "AI 분석 서비스가 연결되지 않았습니다.",
            )
            return
        title = (
            "캐시 무시 재분석 (처음부터)" if force_refresh else "AI 재분석 · 메타 보강"
        )
        prompt = (
            "기존 DB·잠금·캐시를 모두 무시하고 사진만으로 처음 보는 상품처럼 "
            "처음부터 다시 AI 분석할까요?"
            if force_refresh
            else "이 상품의 사진과 정보를 AI로 다시 분석해 "
            "브랜드·카테고리·성별·설명·시세를 보강할까요?"
        )
        if not self._confirmed(title, prompt):
            return
        for button in self.action_buttons:
            button.setEnabled(False)
        if force_refresh:
            self.clean_reanalyze_button.setText("🔄 캐시 무시 재분석 중…")
        else:
            self.reanalyze_button.setText("✨ AI 재분석 중…")
        worker = _ReanalyzeWorker(runner, self._sku_id, self)
        self._reanalyze_worker = worker
        worker.finished_ok.connect(self._on_reanalyze_done)
        worker.failed.connect(self._on_reanalyze_failed)
        worker.start()

    def _restore_action_buttons(self) -> None:
        self.reanalyze_button.setText("✨ AI 재분석 · 메타 보강")
        self.clean_reanalyze_button.setText("🔄 캐시 무시 재분석 (처음부터)")
        has_pid = bool(self._listing and self._listing.remote_listing_id)
        self.save_button.setEnabled(True)
        self.sale_button.setEnabled(True)
        self.push_button.setEnabled(has_pid)
        self.include_photos_checkbox.setEnabled(has_pid)
        self.hide_button.setEnabled(has_pid)
        self.unhide_button.setEnabled(has_pid)
        has_ai = self._resolve_reanalyze_runner() is not None
        self.reanalyze_button.setEnabled(has_ai)
        self.clean_reanalyze_button.setEnabled(has_ai)

    def _on_reanalyze_done(self) -> None:
        self._reanalyze_worker = None
        self._restore_action_buttons()
        self._reload_form_from_sku()
        QMessageBox.information(
            self,
            "AI 재분석 완료",
            "AI 재분석 및 메타데이터 보강이 완료되었습니다.\n"
            "필요 시 내용을 확인한 뒤 '번개 수정 반영'을 눌러 원격에도 적용하세요.",
        )

    def _on_reanalyze_failed(self, detail: str) -> None:
        self._reanalyze_worker = None
        self._restore_action_buttons()
        QMessageBox.warning(self, "AI 재분석 실패", detail)


__all__ = ["IntegratedProductDialog"]

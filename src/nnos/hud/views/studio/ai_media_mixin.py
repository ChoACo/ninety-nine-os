"""AI analysis, cutout rendering, and media operations mixin for StudioWorkspace (PR-79)."""

from __future__ import annotations

import inspect
import os
import threading
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import cast

from PyQt6.QtCore import (
    QSize,
    Qt,
)
from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QListWidgetItem,
    QMessageBox,
    QVBoxLayout,
)

from nnos.domain.entities import Sku, SkuMedia
from nnos.domain.enums import MediaRole, ShotType, SkuState
from nnos.domain.media_order import (
    effective_media,
    studio_shadow_original_map,
)
from nnos.domain.uid import compute_item_uid
from nnos.hud.widgets.thumbnails import load_thumbnail_pixmap

from .widgets import (
    LOOKBOOK_MODEL_OPTIONS,
    PREMIUM_TRYON_CONFIRMATION_TEXT,
    _AnalysisBatchResult,
    _FilmstripThumbnail,
    _StudioBatchResult,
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




class StudioAiMediaMixin:
    """Handles AI analysis, studio cutout/tryon, and filmstrip/media ordering."""

    def delete_selected_photo(self, *_args: object) -> None:
        """Remove exactly the selected media row while preserving its file."""
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("사진을 삭제할 상품을 선택하세요.")
            return
        selected = self._selected_media
        if selected is None:
            current = self.filmstrip.currentItem()
            if current is not None:
                selected = next(
                    (
                        media
                        for media in self._media
                        if media.media_id
                        == str(current.data(Qt.ItemDataRole.UserRole))
                    ),
                    None,
                )
        current_media = self._repository.list_media(sku.sku_id)
        if len(current_media) <= 1:
            message = "최소 1장의 사진이 필요합니다"
            self.progress_label.setText(message)
            self.status_message.emit(message)
            return
        if selected is None:
            self.status_message.emit("삭제할 사진을 선택하세요.")
            return
        selected_index = next(
            (
                index
                for index, media in enumerate(current_media)
                if media.media_id == selected.media_id
            ),
            None,
        )
        if selected_index is None:
            self.status_message.emit("선택한 사진을 원장에서 찾을 수 없습니다.")
            return
        try:
            remaining = self._repository.delete_media_and_reorder(
                sku.sku_id, selected.media_id
            )
            self._uow.record_sku_media_change(
                sku.sku_id,
                event_type="SKU_MEDIA_DELETED",
                actor="studio_workspace",
                payload={
                    "media_id": selected.media_id,
                    "remaining_count": len(remaining),
                },
            )
        except ValueError as exc:
            message = str(exc)
            self.progress_label.setText(message)
            self.status_message.emit(message)
            return
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")
            return
        next_index = min(selected_index, len(remaining) - 1) if remaining else 0
        self._selected_media = remaining[next_index] if remaining else None
        self.refresh()
        message = f"사진 1장을 삭제했습니다. (남은 {len(remaining)}장)"
        self.progress_label.setText(message)
        self.status_message.emit(message)

    def merge_selected_skus(self, *_args: object) -> None:
        sku_ids = self._selected_ids()
        if len(sku_ids) < 2:
            self.status_message.emit("그룹 병합은 상품을 2개 이상 선택하세요.")
            return
        target_id, *source_ids = sku_ids
        try:
            self._studio_repository.merge_skus(
                target_id,
                source_ids,
                actor="studio_workspace",
            )
            self.status_message.emit(f"상품 {len(source_ids) + 1}개 그룹을 병합했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def split_selected_media(self, *_args: object) -> None:
        source = self._current_sku
        selected_items = sorted(
            self.filmstrip.selectedItems(), key=self.filmstrip.row
        )
        media_ids = tuple(
            str(item.data(Qt.ItemDataRole.UserRole)) for item in selected_items
        )
        if source is None or not media_ids:
            self.status_message.emit("분리할 상품과 사진을 선택하세요.")
            return
        if source.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            self.status_message.emit("판매/폐기된 상품에서는 사진을 분리할 수 없습니다.")
            return
        current_media = self._repository.list_media(source.sku_id)
        if len(media_ids) >= len(current_media):
            self.status_message.emit("원본 상품에 사진을 한 장 이상 남겨야 합니다.")
            return
        selected_media = [item for item in current_media if item.media_id in media_ids]
        if len(selected_media) != len(media_ids):
            self.status_message.emit("선택한 사진을 원장에 찾을 수 없습니다.")
            return
        try:
            content_uid = compute_item_uid(
                item.original_path for item in selected_media
            )
            if self._repository.content_uid_exists(content_uid):
                raise ValueError("같은 사진으로 등록된 상품이 이미 있습니다.")
            sku_code = f"NN-{content_uid.upper()}"
            created = self._studio_repository.split_sku_media(
                source,
                media_ids=media_ids,
                current_media=current_media,
                content_uid=content_uid,
                sku_code=sku_code,
                actor="studio_workspace",
            )
            self.status_message.emit(f"사진을 새 상품 {created.sku_code}으로 분리했습니다.")
            self.refresh()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def regroup_current_sku(self, *_args: object) -> None:
        source = self._current_sku
        if source is None:
            self.status_message.emit("자동 재분할할 상품을 선택하세요.")
            return
        if self._regroup_command is None:
            self.status_message.emit("자동 재분할 서비스가 연결되지 않았습니다.")
            return
        command = self._regroup_command
        self._start_background_task(
            "자동 재분할 중...",
            self._with_sku_progress(
                source.sku_id,
                "자동 재분할 중...",
                lambda progress: command(source.sku_id),
            ),
            self._finish_regroup,
        )

    def _finish_regroup(self, result: object) -> None:
        created_ids = tuple(str(sku_id) for sku_id in cast(Sequence[object], result))
        if not created_ids:
            self.status_message.emit("촬영 시각 기준으로 분할된 상품이 없습니다.")
            return
        unlisted_index = self.state_filter.findData("UNLISTED")
        if unlisted_index >= 0:
            self.state_filter.setCurrentIndex(unlisted_index)
        self._current_sku = self._repository.get_sku(created_ids[0])
        self.refresh()
        self.status_message.emit(
            f"자동 재분할 완료 · {len(created_ids)}벌 생성, 기존 묶음 상품 폐기"
        )

    def _analyze_selected(self) -> None:
        self._run_analysis(self._selected_ids())

    def _force_refresh_selected(self) -> None:
        sku_ids = self._selected_ids()
        current = self._current_sku
        if current is not None and current.sku_id in sku_ids and self._save_command is not None:
            attributes = dict(current.attributes)
            attributes["model_line"] = self.model_line_input.text().strip()
            attributes["style_code"] = self.style_code_input.text().strip()
            try:
                self._current_sku = self._save_command(
                    current.sku_id,
                    current.lock_version,
                    {"attributes": attributes},
                )
                self._bind_sku(self._current_sku)
            except Exception as exc:
                self.status_message.emit(
                    f"모델명/품번 저장 실패: {type(exc).__name__}: {exc}"
                )
                return
        self._run_analysis(sku_ids, force_refresh=True)

    def _analyze_all(self) -> None:
        self._run_analysis(tuple(sku.sku_id for sku in self._skus))

    def _run_analysis(
        self, sku_ids: tuple[str, ...], *, force_refresh: bool = False
    ) -> None:
        if not sku_ids:
            self.status_message.emit("분석할 상품을 선택하세요.")
            return
        if self._analyze_command is None:
            self.status_message.emit("AI 분석 서비스가 연결되지 않았습니다.")
            return
        command = self._analyze_command

        def analyze(progress: ProgressReporter) -> _AnalysisBatchResult:
            completed: list[str] = []
            failures: list[tuple[str, str]] = []

            def analyze_one(sku_id: str) -> tuple[str, str | None]:
                self._emit_sku_progress(sku_id, "AI 분석 중...")
                try:
                    if force_refresh:
                        command((sku_id,), force_refresh=True)
                    else:
                        command((sku_id,))
                    return sku_id, None
                except Exception as exc:
                    return sku_id, f"{type(exc).__name__}: {exc}"
                finally:
                    self._emit_sku_progress(sku_id, "")

            try:
                ai_workers = max(1, min(20, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "12"))))
            except ValueError:
                ai_workers = 12
            with ThreadPoolExecutor(
                max_workers=min(ai_workers, max(1, len(sku_ids))),
                thread_name_prefix="nnos-analysis",
            ) as pool:
                futures = [pool.submit(analyze_one, sku_id) for sku_id in sku_ids]
                for index, future in enumerate(as_completed(futures), start=1):
                    sku_id, error = future.result()
                    if error is None:
                        completed.append(sku_id)
                        self.sku_analysis_saved.emit(sku_id)
                    else:
                        failures.append((sku_id, error))
                    progress(
                        index,
                        len(sku_ids),
                        f"AI 분석 중... ({index}/{len(sku_ids)})",
                    )
            return _AnalysisBatchResult(tuple(completed), tuple(failures))

        self._start_background_task(
            "AI 분석 준비 중...", analyze, self._finish_analysis
        )

    def _finish_analysis(self, result: object) -> None:
        self.refresh()
        if not isinstance(result, _AnalysisBatchResult):
            summary = f"AI 분석 완료 · 결과 확인 필요: {result}"
            self.progress_label.setText(summary)
            self.status_message.emit(summary)
            QMessageBox.information(self, "AI 분석 완료", summary)
            return

        if result.completed_sku_ids:
            self.skus_changed.emit(result.completed_sku_ids)

        failure_counts: dict[str, int] = {}
        for _sku_id, reason in result.failures:
            failure_counts[reason] = failure_counts.get(reason, 0) + 1
        top_reasons = sorted(
            failure_counts.items(), key=lambda item: (-item[1], item[0])
        )[:3]
        summary = (
            f"AI 분석 완료 · 성공 {len(result.completed_sku_ids)}건 · "
            f"실패 {len(result.failures)}건"
        )
        details = ""
        if top_reasons:
            details = "\n\n주요 실패 사유:\n" + "\n".join(
                f"• {reason} ({count}건)" for reason, count in top_reasons
            )
        if result.failures:
            failed_skus = "\n".join(
                f"• {sku_id}: {reason}"
                for sku_id, reason in result.failures[:5]
            )
            details += "\n\n실패 상품:\n" + failed_skus
            if len(result.failures) > 5:
                details += f"\n외 {len(result.failures) - 5}건"
        message = summary + details
        self.progress_label.setText(summary)
        self.status_message.emit(message)
        QMessageBox.information(self, "AI 분석 완료", message)

    def _request_premium_tryon(self, *_args: object) -> None:
        """Ask for explicit cost approval, then render exactly one selected SKU."""
        sku = self._current_sku
        if sku is None:
            self.status_message.emit("프리미엄 착샷을 생성할 상품 1벌을 선택하세요.")
            return
        tryon_command = self._tryon_command
        studio_command = self._studio_command
        if tryon_command is None and studio_command is None:
            self.status_message.emit("프리미엄 착샷 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "프리미엄 착샷 비용 확인",
            PREMIUM_TRYON_CONFIRMATION_TEXT,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            self.status_message.emit("프리미엄 착샷 생성을 취소했습니다.")
            return
        sku_id = sku.sku_id
        operation: BackgroundOperation
        if tryon_command is not None:
            def run_tryon(_progress: ProgressReporter) -> object:
                return tryon_command(sku_id)

            operation = run_tryon
        else:
            assert studio_command is not None

            def run_studio_vton(_progress: ProgressReporter) -> object:
                return studio_command(sku_id, "vton")

            operation = run_studio_vton
        self._start_background_task(
            "프리미엄 착샷 생성 중... (선택 1벌)",
            self._with_sku_progress(
                sku_id, "프리미엄 착샷 생성 중...", operation
            ),
            self._finish_studio,
        )

    def _request_openrouter_lookbook(self, *_args: object) -> None:
        """Require explicit model/cost approval before a paid lookbook request."""
        sku = self._current_sku
        command = self._lookbook_command
        if sku is None:
            self.status_message.emit("착샷을 생성할 상품 1벌을 선택하세요.")
            return
        if command is None:
            self.status_message.emit("OpenRouter 착샷 서비스가 연결되지 않았습니다.")
            return
        model = self._confirm_openrouter_lookbook(sku.base_list_price_krw)
        if model is None:
            self.status_message.emit(
                "OpenRouter 착샷 생성을 취소했습니다. API를 호출하지 않았습니다."
            )
            return
        sku_id = sku.sku_id

        def generate(_progress: ProgressReporter) -> object:
            return command(sku_id, model)

        self._start_background_task(
            "OpenRouter 에디토리얼 착샷 생성 중...",
            self._with_sku_progress(sku_id, "에디토리얼 착샷 생성 중...", generate),
            self._finish_studio,
        )

    def _confirm_openrouter_lookbook(self, price_krw: int) -> str | None:
        dialog = QDialog(self)
        dialog.setWindowTitle("OpenRouter 에디토리얼 착샷 비용 확인")
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel("생성 모델과 예상 1장 비용을 확인해 주세요."))
        model_combo = QComboBox()
        for label, model, cost in LOOKBOOK_MODEL_OPTIONS:
            model_combo.addItem(label, (model, cost))
        layout.addWidget(model_combo)
        if price_krw < 100_000:
            warning = QLabel("현재 10만원 미만 상품입니다. 그래도 착샷을 생성할까요?")
            warning.setWordWrap(True)
            layout.addWidget(warning)
        cost_label = QLabel()
        layout.addWidget(cost_label)

        def update_cost(_index: int = 0) -> None:
            selected = model_combo.currentData()
            cost_label.setText(f"예상 비용: 약 {selected[1]}원 / 1장")

        model_combo.currentIndexChanged.connect(update_cost)
        update_cost()
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Yes | QDialogButtonBox.StandardButton.Cancel
        )
        yes_button = buttons.button(QDialogButtonBox.StandardButton.Yes)
        if yes_button is not None:
            yes_button.setText("비용 확인 후 생성")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        selected = model_combo.currentData()
        return str(selected[0])

    def _apply_studio_background(self, *_args: object) -> None:
        sku = self._current_sku
        command = self._studio_background_command
        if sku is None or command is None:
            self.status_message.emit("배경을 다시 합성할 상품 또는 서비스가 없습니다.")
            return
        sku_id = sku.sku_id
        preset = str(self.studio_background_combo.currentData())

        def compose(_progress: ProgressReporter) -> object:
            return command(sku_id, preset)

        self._start_background_task(
            "스튜디오 배경 재합성 중...",
            self._with_sku_progress(sku_id, "배경 재합성 중...", compose),
            self._finish_studio,
        )

    def _call_studio_command(
        self,
        command: StudioCommand,
        sku_id: str,
        mode: str,
        *,
        background_preset: str | None = None,
    ) -> object:
        """Pass the selected background when supported, preserving older injected callbacks."""
        try:
            parameters = inspect.signature(command).parameters.values()
            accepts_background = any(
                item.kind == inspect.Parameter.VAR_POSITIONAL for item in parameters
            ) or len(inspect.signature(command).parameters) >= 3
        except (TypeError, ValueError):
            accepts_background = False
        if mode == "shadow" and accepts_background:
            preset = (
                background_preset
                if background_preset is not None
                else str(self.studio_background_combo.currentData())
            )
            return command(sku_id, mode, preset)
        return command(sku_id, mode)

    def _run_analyze_and_cutout(self, *_args: object) -> None:
        """Run network-bound AI analysis (12 workers) and GPU cutout concurrently."""
        sku_ids = self._selected_ids()
        if not sku_ids:
            self.status_message.emit("AI 분석과 누끼를 동시에 실행할 상품을 선택하세요.")
            return
        if self._analyze_command is None or self._studio_command is None:
            self.status_message.emit("AI 분석 또는 스튜디오 누끼 서비스가 연결되지 않았습니다.")
            return
        analyze_command = self._analyze_command
        studio_command = self._studio_command
        # Capture Qt combo value on the GUI thread before spawning worker threads.
        background_preset = str(self.studio_background_combo.currentData())

        def combined(progress: ProgressReporter) -> dict[str, object]:
            from nnos.gpu.cuda_guard import release_cuda_cache_safely

            total_steps = len(sku_ids) * 2
            done_steps = 0
            step_lock = threading.Lock()
            ai_ok: list[str] = []
            ai_fail: list[tuple[str, str]] = []
            cutout_ok: list[str] = []
            cutout_fail: list[tuple[str, str]] = []

            def tick(detail: str) -> None:
                nonlocal done_steps
                with step_lock:
                    done_steps += 1
                    cur = done_steps
                progress(cur, total_steps, detail)

            progress(0, total_steps, f"1단계 AI 분석 시작 · {len(sku_ids):,}벌")

            def run_ai_stage() -> None:
                try:
                    workers = max(
                        1, min(6, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "6")))
                    )
                except ValueError:
                    workers = 6

                def one_ai(sku_id: str) -> tuple[str, str | None]:
                    self._emit_sku_progress(sku_id, "AI 분석 중...")
                    try:
                        analyze_command((sku_id,))
                        return sku_id, None
                    except Exception as exc:
                        return sku_id, f"{type(exc).__name__}: {exc}"
                    finally:
                        self._emit_sku_progress(sku_id, "")

                with ThreadPoolExecutor(
                    max_workers=min(workers, max(1, len(sku_ids))),
                    thread_name_prefix="nnos-ai-par",
                ) as pool:
                    futures = [pool.submit(one_ai, sid) for sid in sku_ids]
                    for fut in as_completed(futures):
                        sid, err = fut.result()
                        if err is None:
                            ai_ok.append(sid)
                            self.sku_analysis_saved.emit(sid)
                        else:
                            ai_fail.append((sid, err))
                        tick(f"AI 분석 완료 · {sid}")

            def run_cutout_stage() -> None:
                for sid in sku_ids:
                    if self._has_studio_shadow(sid):
                        cutout_ok.append(sid)
                        tick(f"누끼 기존 유지 · {sid}")
                        continue
                    self._emit_sku_progress(sid, "누끼 처리 중...")
                    try:
                        self._call_studio_command(
                            studio_command,
                            sid,
                            "shadow",
                            background_preset=background_preset,
                        )
                        cutout_ok.append(sid)
                        self.sku_studio_completed.emit(sid)
                    except Exception as exc:
                        cutout_fail.append((sid, f"{type(exc).__name__}: {exc}"))
                    finally:
                        self._emit_sku_progress(sid, "")
                    tick(f"누끼 완료 · {sid}")

            # Run AI analysis and GPU studio cutout in separate stages to prevent
            # PyTorch CUDA <-> ONNXRuntime-GPU CUDA native crashes and SQLite SKU races.
            run_ai_stage()
            release_cuda_cache_safely()
            run_cutout_stage()

            for sid in sku_ids:
                self._emit_sku_progress(sid, "")

            return {
                "ai_ok": tuple(ai_ok),
                "ai_fail": tuple(ai_fail),
                "cutout_ok": tuple(cutout_ok),
                "cutout_fail": tuple(cutout_fail),
            }

        def finish_combined(result: object) -> None:
            self.refresh()
            if isinstance(result, Mapping):
                ai_ok = tuple(result.get("ai_ok", ()))
                ai_fail = tuple(result.get("ai_fail", ()))
                cutout_ok = tuple(result.get("cutout_ok", ()))
                cutout_fail = tuple(result.get("cutout_fail", ()))
                changed = tuple(dict.fromkeys((*ai_ok, *cutout_ok)))
                if changed:
                    self.skus_changed.emit(changed)
                summary = (
                    f"AI+누끼 동시 완료 · AI 성공 {len(ai_ok)} / 실패 {len(ai_fail)} · "
                    f"누끼 성공 {len(cutout_ok)} / 실패 {len(cutout_fail)}"
                )
            else:
                summary = f"AI+누끼 동시 완료: {result}"
            self.progress_label.setText(summary)
            self.status_message.emit(summary)
            if self.isVisible():
                QMessageBox.information(self, "AI 분석 + 누끼 동시 완료", summary)

        self._start_background_task(
            f"AI 분석 + 누끼 동시 실행 중... ({len(sku_ids)}벌)",
            combined,
            finish_combined,
        )

    def _run_studio(self, mode: str) -> None:
        if mode == "shadow":
            self._run_studio_batch(self._selected_ids())
            return
        if self._current_sku is None or self._studio_command is None:
            self.status_message.emit("상품 또는 스튜디오 서비스가 연결되지 않았습니다.")
            return
        sku_id = self._current_sku.sku_id
        command = self._studio_command
        background_preset = str(self.studio_background_combo.currentData())
        title = (
            "CatVTON 착샷 작업 중... (1/1)"
            if mode == "vton"
            else "스튜디오 누끼 작업 중... (1/1)"
        )
        stage_label = "착샷 생성 중..." if mode == "vton" else "누끼 처리 중..."
        self._start_background_task(
            title,
            self._with_sku_progress(
                sku_id,
                stage_label,
                lambda progress: self._call_studio_command(
                    command, sku_id, mode, background_preset=background_preset
                ),
            ),
            self._finish_studio,
        )

    def _run_studio_all(self, *_args: object) -> None:
        eligible = tuple(
            sku.sku_id
            for sku in self._skus
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}
        )
        if not eligible:
            self.status_message.emit("현재 목록에 스튜디오 누끼를 실행할 활성 상품이 없습니다.")
            return
        if self._studio_command is None:
            self.status_message.emit("스튜디오 서비스가 연결되지 않았습니다.")
            return

        skipped = tuple(
            sku_id for sku_id in eligible if self._has_studio_shadow(sku_id)
        )
        skipped_set = set(skipped)
        targets = tuple(sku_id for sku_id in eligible if sku_id not in skipped_set)
        if not targets:
            self._finish_studio_batch(_StudioBatchResult((), skipped, ()))
            return
        self._run_studio_batch(targets, skipped_sku_ids=skipped)

    def _has_studio_shadow(self, sku_id: str) -> bool:
        media = self._repository.list_media(sku_id)
        originals = [
            item for item in media if item.media_role == MediaRole.ORIGINAL
        ]
        required = [
            next(
                (item for item in originals if item.shot_type == shot_type),
                None,
            )
            for shot_type in (ShotType.FRONT, ShotType.BACK)
        ]
        required_ids = {
            item.media_id for item in required if item is not None
        }
        replacements = studio_shadow_original_map(media)
        mapped_sources = {
            source.media_id
            for shadow_id, source in replacements.items()
            if (
                shadow := next(
                    (item for item in media if item.media_id == shadow_id), None
                )
            ) is not None
            and Path(shadow.studio_path or shadow.original_path).is_file()
        }
        if required_ids:
            return required_ids <= mapped_sources
        return any(
            item.media_role == MediaRole.STUDIO_SHADOW
            and Path(item.studio_path or item.original_path).is_file()
            for item in media
        )

    def _run_studio_batch(
        self,
        sku_ids: tuple[str, ...],
        *,
        skipped_sku_ids: tuple[str, ...] = (),
    ) -> None:
        if not sku_ids and not skipped_sku_ids:
            self.status_message.emit("누끼 처리할 상품을 선택하세요.")
            return
        if self._studio_command is None:
            self.status_message.emit("스튜디오 서비스가 연결되지 않았습니다.")
            return
        command = self._studio_command
        background_preset = str(self.studio_background_combo.currentData())
        total = len(sku_ids) + len(skipped_sku_ids)

        def cutout(progress: ProgressReporter) -> _StudioBatchResult:
            completed: list[str] = []
            failures: list[tuple[str, str]] = []
            skipped_count = len(skipped_sku_ids)
            progress(
                skipped_count,
                total,
                f"스튜디오 누끼 준비 중... ({skipped_count}/{total})",
            )
            for index, sku_id in enumerate(sku_ids, start=skipped_count + 1):
                self._emit_sku_progress(sku_id, "누끼 처리 중...")
                progress(index - 1, total, f"누끼 처리 중... ({index}/{total})")
                succeeded = False
                try:
                    self._call_studio_command(
                        command, sku_id, "shadow", background_preset=background_preset
                    )
                    completed.append(sku_id)
                    succeeded = True
                except Exception as exc:
                    failures.append((sku_id, f"{type(exc).__name__}: {exc}"))
                finally:
                    self._emit_sku_progress(sku_id, "")
                if succeeded:
                    self.sku_studio_completed.emit(sku_id)
                progress(index, total, f"스튜디오 누끼 처리 중... ({index}/{total})")
            return _StudioBatchResult(
                tuple(completed), skipped_sku_ids, tuple(failures)
            )

        self._start_background_task(
            f"스튜디오 누끼 준비 중... ({total}개)",
            cutout,
            self._finish_studio_batch,
        )

    def _finish_studio_batch(self, result: object) -> None:
        if not isinstance(result, _StudioBatchResult):
            self.status_message.emit(f"스튜디오 누끼 완료: {result}")
            self.refresh()
            return
        self.refresh()
        if result.completed_sku_ids:
            self.skus_changed.emit(result.completed_sku_ids)
        current = self._current_sku
        if current is not None and current.sku_id in result.completed_sku_ids:
            shadow = next(
                (
                    item
                    for item in self._repository.list_media(current.sku_id)
                    if item.media_role == MediaRole.STUDIO_SHADOW
                    and item.is_primary
                ),
                None,
            )
            if shadow is not None:
                self._preview_mode = "studio"
                self._media = self._repository.list_media(current.sku_id)
                self._selected_media = next(
                    (item for item in self._media if item.media_id == shadow.media_id),
                    shadow,
                )
                self._render_media()
        message = (
            "스튜디오 누끼 완료 · "
            f"성공 {len(result.completed_sku_ids)}건, "
            f"스킵 {len(result.skipped_sku_ids)}건, "
            f"실패 {len(result.failures)}건"
        )
        if result.failures:
            message += f" · 첫 오류: {result.failures[0][1]}"
        self.status_message.emit(message)

    def _finish_studio(self, result: object) -> None:
        self.status_message.emit(f"스튜디오 처리 완료: {result}")
        self.refresh()
        if isinstance(result, (tuple, list)):
            result_paths = {str(Path(str(path)).resolve(strict=False)) for path in result}
            shadow_media = next(
                (
                    item
                    for item in self._media
                    if item.media_role == MediaRole.STUDIO_SHADOW
                    and str(Path(item.original_path).resolve(strict=False)) in result_paths
                ),
                None,
            )
            vton_media = next(
                (
                    item for item in self._media
                    if item.media_role.value == "STUDIO_VTON"
                    and str(Path(item.original_path).resolve(strict=False)) in result_paths
                ),
                None,
            )
        else:
            shadow_media = None
            vton_media = None
        if shadow_media is not None:
            self._preview_mode = "studio"
            self._selected_media = shadow_media
            self._render_media()
        if vton_media is None:
            vton_media = next(
                (item for item in self._media if item.media_role.value == "STUDIO_VTON"),
                None,
            )
        if vton_media is not None:
            self._preview_mode = "vton"
            self._selected_media = vton_media
            self._render_media()
            for row in range(self.filmstrip.count()):
                item = self.filmstrip.item(row)
                if item is not None and item.data(Qt.ItemDataRole.UserRole) == vton_media.media_id:
                    self.filmstrip.setCurrentItem(item)
                    break

    def _render_media(self) -> None:
        if self._preview_mode == "vton" and not any(
            item.media_role == MediaRole.STUDIO_VTON for item in self._media
        ):
            self._preview_mode = "original"
        self._shadow_sources = studio_shadow_original_map(self._media)
        visible_media = effective_media(self._media, preserve_order=True)
        visible_ids = {item.media_id for item in visible_media}
        if (
            self._selected_media is not None
            and self._selected_media.media_id not in visible_ids
        ):
            replacement_id = next(
                (
                    shadow_id
                    for shadow_id, source in self._shadow_sources.items()
                    if source.media_id == self._selected_media.media_id
                ),
                None,
            )
            self._selected_media = next(
                (
                    item
                    for item in visible_media
                    if item.media_id == replacement_id
                ),
                visible_media[0] if visible_media else None,
            )
        self.filmstrip.blockSignals(True)
        self.filmstrip.clear()
        self._filmstrip_widgets.clear()
        for number, media in enumerate(visible_media, start=1):
            pixmap = load_thumbnail_pixmap(
                self._media_thumbnail_path(media), size=88, radius=8
            )
            item = QListWidgetItem(str(number))
            item.setData(Qt.ItemDataRole.UserRole, media.media_id)
            item.setSizeHint(QSize(100, 100))
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            self.filmstrip.addItem(item)
            thumbnail = _FilmstripThumbnail(number, pixmap)
            self.filmstrip.setItemWidget(item, thumbnail)
            self._filmstrip_widgets[media.media_id] = thumbnail
            if self._selected_media and media.media_id == self._selected_media.media_id:
                self.filmstrip.setCurrentItem(item)
        self.filmstrip.blockSignals(False)
        if visible_media:
            if self.filmstrip.currentItem() is None:
                self.filmstrip.setCurrentRow(0)
                self._selected_media = visible_media[0]
            self._update_filmstrip_selection()
            self._show_current_image()
        else:
            self._selected_media = None
            self.image_canvas.clear()
        self.delete_photo_button.setEnabled(bool(visible_media))
        self._update_media_order_controls()

    def _update_filmstrip_selection(self, *_args: object) -> None:
        current = self.filmstrip.currentItem()
        selected_id = (
            str(current.data(Qt.ItemDataRole.UserRole))
            if current is not None
            else None
        )
        for media_id, widget in self._filmstrip_widgets.items():
            widget.set_selected(media_id == selected_id)

    def _select_media(
        self, current: QListWidgetItem | None, _previous: QListWidgetItem | None
    ) -> None:
        self._update_filmstrip_selection()
        if current is None:
            return
        media_id = str(current.data(Qt.ItemDataRole.UserRole))
        self._selected_media = next(
            (media for media in self._media if media.media_id == media_id), None
        )
        self._show_current_image()
        self._update_media_order_controls()

    def set_selected_media_primary(self, *_args: object) -> None:
        selected = self._selected_media
        if selected is None:
            self.status_message.emit("대표 이미지로 지정할 사진을 선택하세요.")
            return
        ordered_visible = [
            item.media_id
            for item in effective_media(self._media, preserve_order=True)
        ]
        ordered_visible.remove(selected.media_id)
        ordered_visible.insert(0, selected.media_id)
        ordered = self._full_media_order(ordered_visible)
        self._persist_media_order(ordered, event_type="SKU_MEDIA_PRIMARY_CHANGED")

    def move_selected_media(self, direction: int) -> None:
        selected = self._selected_media
        if selected is None or direction not in {-1, 1}:
            return
        visible = effective_media(self._media, preserve_order=True)
        ordered = [item.media_id for item in visible]
        source_index = ordered.index(selected.media_id)
        target_index = max(0, min(len(ordered) - 1, source_index + direction))
        if target_index == source_index:
            return
        ordered.pop(source_index)
        ordered.insert(target_index, selected.media_id)
        self._persist_media_order(
            self._full_media_order(ordered), event_type="SKU_MEDIA_REORDERED"
        )

    def _full_media_order(self, visible_ids: list[str]) -> list[str]:
        """Expand the filmstrip order to the repository's complete row set.

        A hidden source row follows its visible studio replacement so manual
        changes keep the pair in one slot while satisfying reorder_media's
        complete-ID contract.
        """
        media_by_id = {item.media_id: item for item in self._media}
        source_by_shadow = studio_shadow_original_map(self._media)
        ordered: list[str] = []
        for media_id in visible_ids:
            if media_id not in ordered:
                ordered.append(media_id)
            source = source_by_shadow.get(media_id)
            if source is not None and source.media_id not in ordered:
                ordered.append(source.media_id)
        for item in self._media:
            if item.media_id in media_by_id and item.media_id not in ordered:
                ordered.append(item.media_id)
        return ordered

    def _persist_media_order(self, ordered_ids: list[str], *, event_type: str) -> None:
        sku = self._current_sku
        if sku is None:
            return
        selected_id = self._selected_media.media_id if self._selected_media else ordered_ids[0]
        try:
            self._media = list(
                self._repository.reorder_media(sku.sku_id, tuple(ordered_ids))
            )
            self._selected_media = next(
                (item for item in self._media if item.media_id == selected_id),
                self._media[0] if self._media else None,
            )
            self._uow.record_sku_media_change(
                sku.sku_id,
                event_type=event_type,
                actor="studio_workspace",
                payload={
                    "media_ids": ordered_ids,
                    "primary_media_id": ordered_ids[0],
                },
            )
            self._render_media()
            self._refresh_sku_thumbnail(sku.sku_id)
            self._update_readiness_badges(sku)
            self.status_message.emit("대표 사진과 업로드 순서를 저장했습니다.")
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _update_media_order_controls(self) -> None:
        visible_media = effective_media(self._media, preserve_order=True)
        selected_index = next(
            (
                index
                for index, item in enumerate(visible_media)
                if self._selected_media is not None
                and item.media_id == self._selected_media.media_id
            ),
            -1,
        )
        available = selected_index >= 0
        self.set_primary_button.setEnabled(available)
        self.move_media_up_button.setEnabled(available and selected_index > 0)
        self.move_media_down_button.setEnabled(
            available and selected_index < len(visible_media) - 1
        )

    def _show_current_image(self) -> None:
        media = self._selected_media
        if media is None:
            self.image_canvas.clear()
            return
        self.image_canvas.load_path(self._media_preview_path(media))

    def _media_thumbnail_path(self, media: SkuMedia) -> str:
        """Filmstrip/card thumbnails always show the catalog cutout when present."""
        if media.media_role == MediaRole.STUDIO_VTON:
            return media.studio_path or media.original_path
        if media.media_role == MediaRole.STUDIO_SHADOW:
            return media.studio_path or media.original_path
        return media.original_path

    def _media_preview_path(self, media: SkuMedia) -> str:
        if media.media_role == MediaRole.STUDIO_VTON:
            return media.studio_path or media.original_path
        if media.media_role == MediaRole.STUDIO_SHADOW:
            if self._preview_mode == "original":
                source = self._shadow_sources.get(media.media_id)
                return source.original_path if source is not None else media.original_path
            return media.studio_path or media.original_path
        if self._preview_mode == "studio" and media.studio_path:
            return media.studio_path
        return media.original_path

    def _cycle_preview_mode(self, *_args: object) -> None:
        modes = ["original", "studio"]
        if any(item.media_role == MediaRole.STUDIO_VTON for item in self._media):
            modes.append("vton")
        if self._preview_mode not in modes:
            self._preview_mode = "original"
        current_index = modes.index(self._preview_mode)
        self._preview_mode = modes[(current_index + 1) % len(modes)]
        if self._preview_mode == "vton":
            vton_media = next(
                (item for item in self._media if item.media_role == MediaRole.STUDIO_VTON),
                None,
            )
            if vton_media is not None:
                self._selected_media = vton_media
                for row in range(self.filmstrip.count()):
                    item = self.filmstrip.item(row)
                    if (
                        item is not None
                        and item.data(Qt.ItemDataRole.UserRole) == vton_media.media_id
                    ):
                        self.filmstrip.setCurrentItem(item)
                        break
        self._show_current_image()
        self._render_media()

    def _set_shot_type(self, shot_type: ShotType) -> None:
        if self._selected_media is None or self._shot_type_command is None:
            return
        try:
            updated = self._shot_type_command(self._selected_media.media_id, shot_type)
            self._selected_media = updated
            self._media = self._repository.list_media(updated.sku_id)
            self._render_media()
        except Exception as exc:
            self.status_message.emit(f"{type(exc).__name__}: {exc}")

    def _size_text_changed(self, value: str) -> None:
        if not self.size_input.set_selected(value):
            self.size_input.clear_selection()

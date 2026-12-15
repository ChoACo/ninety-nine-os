"""Bulk action, reconciliation, audit, and summary mixin for InventoryMatrixView."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QMessageBox,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
)

logger = logging.getLogger(__name__)


class InventoryMatrixActionsMixin:
    def _run_three_core_reconcile(self, _checked: bool = False) -> dict[str, object]:
        from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

        button = getattr(self, "three_core_sync_button", None)
        if button is not None:
            button.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            orchestrator = CoreSyncOrchestrator(
                self._db, store_profile_id=self.store_profile_id
            )
            result = orchestrator.run_three_core_reconcile(days=30)
            cons = result["consistency"]
            self.reload()
            self._reload_bunjang_session()
            self._refresh_band_sold_table()
            self.skus_changed.emit(())
            err_count = int(result.get("sync_errors", 0))
            err_suffix = f" · 부분 오류 {err_count}건" if err_count else ""
            band_sold_synced = int(result.get("band_sold_synced_to_os", 0))
            if hasattr(self, "band_native_panel"):
                self.band_native_panel.reload()
            summary = (
                f"3코어 통합 동기화 완료 · 1:1 연결 {result['linked_1to1']}건 · "
                f"밴드 판매→OS 반영 {band_sold_synced}건 · "
                f"양방향 전파 OS→밴드 {result['os_to_band_synced']}건 / "
                f"밴드→OS {result['band_to_os_synced']}건 · "
                f"잔여 불일치 {cons['total_drift']}건 · "
                f"가격/메타 치명 경고 {cons['audit_critical_count']}건{err_suffix}"
            )
            self.status_message.emit(summary)
            return result
        except Exception as exc:
            logger.exception("3-core unified reconcile failed")
            err_msg = f"3코어 통합 동기화 중 오류가 발생했습니다: {exc}"
            self.status_message.emit(err_msg)
            if self.isVisible():
                QMessageBox.warning(self, "3코어 통합 동기화 오류", err_msg)
            return {
                "error": str(exc),
                "linked_1to1": 0,
                "os_to_band_synced": 0,
                "band_to_os_synced": 0,
                "sync_errors": 1,
                "consistency": {},
            }
        finally:
            QApplication.restoreOverrideCursor()
            if button is not None:
                button.setEnabled(self._task is None)


    def _run_cleanup_band_sold_bunjang_3d(self, _checked: bool = False) -> None:
        cleanup_cmd = self._command("cleanup_band_sold_bunjang_after_grace")
        list_cmd = self._command("list_band_sold_bunjang_cleanup_targets")
        if cleanup_cmd is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "판매완료 7일 경과 번장 정리 서비스가 연결되지 않았습니다.",
            )
            return
        eligible_count = 0
        waiting_count = 0
        if callable(list_cmd):
            try:
                preview = list_cmd(grace_days=7)
                if isinstance(preview, Mapping):
                    eligible_count = int(preview.get("eligible_count", 0) or 0)
                    waiting_count = int(preview.get("waiting_grace_count", 0) or 0)
                elif isinstance(preview, Sequence):
                    eligible_count = sum(
                        1
                        for item in preview
                        if isinstance(item, Mapping) and bool(item.get("eligible"))
                    )
                    waiting_count = sum(
                        1
                        for item in preview
                        if isinstance(item, Mapping) and not bool(item.get("eligible"))
                    )
            except Exception as exc:
                QMessageBox.warning(
                    self, "7일 경과 정리 대상 조회 실패", str(exc)
                )
                return
        if callable(list_cmd) and eligible_count == 0:
            QMessageBox.information(
                self,
                "판매완료 7일 경과 번장 정리",
                f"현재 7일이 지나 번개장터에서 정리할 상품이 없습니다.\n"
                f"· 7일 숨김 보관 대기 중: {waiting_count:,}건",
            )
            return
        answer = QMessageBox.question(
            self,
            "판매완료 7일 경과 번장 정리",
            f"밴드에서 판매완료(낙찰)된 뒤 7일이 지난 번개장터 상품 "
            f"{eligible_count:,}건을 번개장터에서 정리할까요?\n"
            f"· 7일 미만 숨김 보관 유지: {waiting_count:,}건\n"
            f"· OS 판매완료 원장과 밴드 판매 이력은 그대로 보존됩니다.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._launch(
            f"판매완료 7일 경과 번장 정리 중 ({eligible_count:,}건)…",
            lambda report: cleanup_cmd(grace_days=7, progress_callback=report),
            session_context=("bunjang", "default"),
        )


    def _open_inventory_audit_dialog(self, _checked: bool = False) -> None:
        from nnos.hud.widgets.inventory_audit_dialog import InventoryAuditDialog

        try:
            dialog = InventoryAuditDialog(
                self._db,
                store_profile_id=self.store_profile_id,
                parent=self,
            )
            dialog.exec()
            if dialog.applied_price_count > 0:
                self.reload()
                self.status_message.emit(
                    f"가격 검증 제안가 {dialog.applied_price_count}건을 반영했습니다 "
                    "(번장 수정대기 등록)."
                )
            if dialog.selected_for_reanalysis:
                target_ids = tuple(dict.fromkeys(dialog.selected_for_reanalysis))
                self.model.clear_checked_sku_ids()
                self.model.set_checked_sku_ids(target_ids, checked=True)
                self._update_count()
                self.status_message.emit(
                    f"이상 항목 {len(target_ids):,}건을 전체 페이지 기준으로 선택했습니다. "
                    "'✨ 선택 AI 재분석' 또는 '🧹 메타 일괄 보정'을 실행하세요."
                )
        except Exception as exc:
            logger.exception("Inventory audit dialog failed")
            err_msg = f"전체 가격·메타 검증 실행 중 오류가 발생했습니다: {exc}"
            self.status_message.emit(err_msg)
            if self.isVisible():
                QMessageBox.warning(self, "전체 가격·메타 검증 오류", err_msg)


    def _run_repair_metadata(self, ids: tuple[str, ...]) -> None:
        command = self._command("repair_inventory_metadata")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "메타 일괄 보정 서비스가 연결되지 않았습니다."
            )
            return
        scope_label = f"선택한 {len(ids):,}벌" if ids else "전체 재고"
        answer = QMessageBox.question(
            self,
            "메타 일괄 보정",
            f"{scope_label}의 브랜드·카테고리·성별·사이즈·시즌·3-Tier를\n"
            "상품명과 상세 정보 기준으로 즉시 보정할까요?\n"
            "(수동으로 수정 잠금된 항목은 덮어쓰지 않습니다.)",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        target_ids = list(ids) if ids else None
        self._launch(
            f"{scope_label} 메타 보정 중…",
            lambda report: command(target_ids, progress_callback=report),
        )


    def _sku_display_labels(self, ids: Sequence[str]) -> dict[str, str]:
        """Map SKU IDs to short human-readable titles for progress labels."""
        labels: dict[str, str] = {}
        for row in self.model.rows:
            title = str(row.title or "").strip()
            if row.sku_id and title:
                labels[row.sku_id] = title[:28] + ("…" if len(title) > 28 else "")
        missing = [sid for sid in ids if sid not in labels]
        if missing:
            from nnos.ledger.sku_repo import SkuRepository

            repo = SkuRepository(self._db)
            for sid in missing:
                sku = repo.get_sku(sid)
                if sku is not None:
                    title = str(sku.title or sku.sku_code or "").strip()
                    if title:
                        labels[sid] = title[:28] + ("…" if len(title) > 28 else "")
        return labels


    def _run_ai_reanalyze(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("analyze_studio_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "AI 재분석 서비스가 연결되지 않았습니다."
            )
            return
        answer = QMessageBox.question(
            self,
            "선택 상품 AI 재분석",
            f"선택한 {len(ids):,}벌의 사진과 정보를 AI로 다시 분석해\n"
            "브랜드·카테고리·성별·설명·시세를 보강할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        display_labels = self._sku_display_labels(ids)

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            import os
            import threading
            from concurrent.futures import ThreadPoolExecutor, as_completed

            applied: list[str] = []
            failed: list[dict[str, str]] = []
            total_items = len(ids)
            total_steps = max(1, total_items * 3)
            progress_lock = threading.Lock()
            started_count = 0
            completed_count = 0
            step_units = 0
            report(
                0,
                total_steps,
                f"선택 {total_items:,}벌 AI 재분석 준비 중 (태그 OCR · AI 요청 전송…)",
            )
            try:
                max_workers = max(
                    1, min(20, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "12")))
                )
            except ValueError:
                max_workers = 12

            def _analyze_one(sku_id: str) -> tuple[str, str | None]:
                nonlocal started_count, step_units
                item_label = display_labels.get(sku_id, sku_id)
                with progress_lock:
                    started_count += 1
                    step_units = min(total_steps, step_units + 1)
                    report(
                        step_units,
                        total_steps,
                        f"AI 분석 중 ({started_count:,}/{total_items:,}벌) · {item_label}",
                    )
                try:
                    command((sku_id,), force_refresh=True)
                    return sku_id, None
                except Exception as exc:
                    return sku_id, str(exc)

            with ThreadPoolExecutor(
                max_workers=min(max_workers, max(1, total_items)),
                thread_name_prefix="nnos-matrix-ai",
            ) as pool:
                futures = [pool.submit(_analyze_one, sid) for sid in ids]
                for future in as_completed(futures):
                    sku_id, err = future.result()
                    if err is None:
                        applied.append(sku_id)
                    else:
                        failed.append({"sku_id": sku_id, "error": err})
                    with progress_lock:
                        completed_count += 1
                        step_units = min(total_steps, step_units + 2)
                        label = display_labels.get(sku_id, f"상품 #{completed_count}")
                        report(
                            step_units,
                            total_steps,
                            f"AI 재분석 완료 ({completed_count:,}/{total_items:,}벌) · {label}",
                        )
            return {
                "applied_count": len(applied),
                "failed_count": len(failed),
                "skipped_count": 0,
                "changed_sku_ids": applied,
                "failed": failed,
            }

        self._launch(f"선택 {len(ids):,}벌 AI 재분석 중…", operation)


    def _run_strip_phrases(self, ids: tuple[str, ...]) -> None:
        command = self._command("strip_phrases_from_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "문구 일괄 정리 서비스가 연결되지 않았습니다."
            )
            return
        from PyQt6.QtWidgets import QDialogButtonBox, QLineEdit

        scope_label = f"선택한 {len(ids):,}벌" if ids else "전체 활성 재고"
        dialog = QDialog(self)
        dialog.setWindowTitle(f"문구 일괄 정리 · {scope_label}")
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            QLabel(
                f"{scope_label}에서 삭제할 문구를 쉼표(,)로 구분해 입력하세요.\n"
                "정리된 상품은 번개장터 수정대기(bunjang_dirty_fields)로 자동 마킹됩니다."
            )
        )
        phrases_input = QLineEdit("당일배송, 급매, 당일발송")
        layout.addWidget(phrases_input)
        clean_os_cb = QCheckBox("OS 원장 (제목 · 본문)")
        clean_os_cb.setChecked(True)
        clean_bj_cb = QCheckBox("번개장터 전용 문구")
        clean_bj_cb.setChecked(True)
        clean_band_cb = QCheckBox("네이버밴드 전용 문구")
        clean_band_cb.setChecked(True)
        push_now_cb = QCheckBox("정리 직후 번개장터 수정 즉시 반영")
        push_now_cb.setChecked(False)
        for cb in (clean_os_cb, clean_bj_cb, clean_band_cb, push_now_cb):
            layout.addWidget(cb)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        phrases = [
            part.strip()
            for part in phrases_input.text().replace("\n", ",").split(",")
            if part.strip()
        ]
        if not phrases:
            self.status_message.emit("삭제할 문구를 1개 이상 입력해 주세요.")
            return
        target_ids = list(ids) if ids else None
        clean_os = bool(clean_os_cb.isChecked())
        clean_bunjang = bool(clean_bj_cb.isChecked())
        clean_band = bool(clean_band_cb.isChecked())
        push_now = bool(push_now_cb.isChecked())
        push_command = self._command("push_bunjang_updates") if push_now else None

        def operation(report: Callable[[int, int, str], None]) -> object:
            result = command(
                target_ids,
                phrases,
                clean_os=clean_os,
                clean_bunjang=clean_bunjang,
                clean_band=clean_band,
                mark_bunjang_dirty=True,
                progress_callback=report,
            )
            if (
                push_command is not None
                and isinstance(result, Mapping)
                and result.get("bunjang_ready_sku_ids")
            ):
                ready_ids = list(result["bunjang_ready_sku_ids"])
                push_result = push_command(ready_ids, progress_callback=report)
                return {
                    **dict(result),
                    "bunjang_push": push_result,
                }
            return result

        self._launch(
            f"{scope_label} 문구 일괄 정리 중…",
            operation,
            session_context=("bunjang", "default") if push_command is not None else None,
        )


    def _sync_bunjang_list(self) -> None:
        command = self._command("sync_bunjang_live_listings")
        if command is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개 리스트 동기화 서비스가 연결되지 않았습니다.",
            )
            return
        def operation(report: Callable[[int, int, str], None]) -> object:
            try:
                return command(progress_callback=report)
            except TypeError:
                return command()

        self._launch(
            "번개 리스트 동기화 중…",
            operation,
            session_context=("bunjang", "default"),
        )


    def _run_hidden(self, ids: tuple[str, ...], hidden: bool) -> None:
        if not self._selected(ids):
            return
        command = self._command("set_bunjang_hidden_batch")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 숨김 파이프라인이 연결되지 않았습니다."
            )
            return
        self._launch(
            "숨김 상태 처리 중…",
            lambda report: command(list(ids), hidden=hidden, progress_callback=report),
            session_context=("bunjang", "default"),
        )


    def _run_push(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("push_bunjang_updates")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "번개장터 수정 파이프라인이 연결되지 않았습니다."
            )
            return
        self._launch(
            "번개장터 수정 반영 중…",
            lambda report: command(list(ids), progress_callback=report),
            session_context=("bunjang", "default"),
        )


    def _run_analysis(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        command = self._command("analyze_studio_skus")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "상품 AI 재분석 서비스가 연결되지 않았습니다."
            )
            return

        def operation(report: Callable[[int, int, str], None]) -> dict[str, object]:
            import os
            from concurrent.futures import ThreadPoolExecutor, as_completed

            analyzed: list[str] = []
            failed: list[dict[str, str]] = []
            report(0, len(ids), f"선택 {len(ids):,}벌 재분석 시작 (병렬)")
            try:
                max_workers = max(
                    1, min(20, int(os.environ.get("NNOS_AI_ANALYSIS_WORKERS", "12")))
                )
            except ValueError:
                max_workers = 12

            def _one(sku_id: str) -> tuple[str, str | None]:
                try:
                    command((sku_id,))
                    return sku_id, None
                except Exception as exc:
                    return sku_id, f"{type(exc).__name__}: {exc}"

            with ThreadPoolExecutor(
                max_workers=min(max_workers, max(1, len(ids))),
                thread_name_prefix="nnos-matrix-reanalyze",
            ) as pool:
                futures = [pool.submit(_one, sid) for sid in ids]
                for index, future in enumerate(as_completed(futures), start=1):
                    sku_id, err = future.result()
                    if err is None:
                        analyzed.append(sku_id)
                    else:
                        failed.append({"sku_id": sku_id, "error": err})
                    report(index, len(ids), f"상품 재분석 · {sku_id}")
            return {
                "applied_count": len(analyzed),
                "failed_count": len(failed),
                "skipped_count": 0,
                "applied_sku_ids": analyzed,
                "failed": failed,
            }

        self._launch("선택 상품 재분석 중…", operation)


    def _run_price_adjustment(self, ids: tuple[str, ...]) -> None:
        if not self._selected(ids):
            return
        from PyQt6.QtWidgets import QDialogButtonBox

        dialog = QDialog(self)
        dialog.setWindowTitle("선택 상품 가격 일괄 조정")
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        amount_mode = QRadioButton("금액 조정")
        amount_mode.setChecked(True)
        percent_mode = QRadioButton("비율 조정")
        form.addRow(amount_mode)
        form.addRow(percent_mode)
        amount = QSpinBox()
        amount.setRange(-10_000_000, 10_000_000)
        amount.setSingleStep(1_000)
        amount.setSuffix("원")
        percent = QDoubleSpinBox()
        percent.setRange(-90.0, 500.0)
        percent.setDecimals(1)
        percent.setSuffix("%")
        form.addRow("조정 금액", amount)
        form.addRow("조정 비율", percent)
        layout.addLayout(form)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        command = self._command("adjust_bunjang_prices")
        if command is None:
            QMessageBox.warning(
                self, "서비스 미연결", "가격 조정 파이프라인이 연결되지 않았습니다."
            )
            return

        adjustment: dict[str, int | float] = (
            {"amount_krw": int(amount.value())}
            if amount_mode.isChecked()
            else {"percent": float(percent.value())}
        )
        target_ids = list(ids)

        def operation(_report: Callable[[int, int, str], None]) -> object:
            return command(target_ids, progress_callback=_report, **adjustment)

        self._launch("가격 변경 원장 반영 중…", operation)


    def _run_delete(self, ids: tuple[str, ...]) -> None:
        del ids
        self.status_message.emit("번개장터 원격 삭제는 금지되어 있습니다. 선택 숨김을 사용하세요.")


    @staticmethod
    def _result_summary(result: object) -> str:
        if isinstance(result, dict):
            if result.get("cross_channel_reconcile") is True:
                return (
                    "교차 정리 완료 · 예약 취소 "
                    f"{int(result.get('cancelled_queue_count', 0) or 0):,}건 · "
                    "댓글 0개 삭제 "
                    f"{int(result.get('deleted_zero_comment_post_count', 0) or 0):,}건 · "
                    "⚠️ 이중판매 경고 "
                    f"{int(result.get('flagged_double_sale_warning_count', 0) or 0):,}건 · "
                    f"미노출 {int(result.get('no_band_exposure_count', 0) or 0):,}건 · "
                    f"실패 {int(result.get('failed_count', 0) or 0):,}건"
                )
            if result.get("sale_recovery") is True:
                return (
                    "판매 복구 "
                    f"{int(result.get('recovered_count', 0) or 0):,}건 · "
                    "번개장터 재노출 "
                    f"{int(result.get('bunjang_unhidden_count', 0) or 0):,}건 · "
                    "밴드 재등록 가능 "
                    f"{int(result.get('band_relisting_ready_count', 0) or 0):,}건 · "
                    f"실패 {int(result.get('failed_count', 0) or 0):,}건 · "
                    "번장 재노출 실패 "
                    f"{int(result.get('unhide_failed_count', 0) or 0):,}건"
                )
            matched_count = result.get("matched_count")
            scanned_rows = result.get("scanned_rows")
            if isinstance(matched_count, int) and isinstance(scanned_rows, int):
                visible_count = result.get("visible_count")
                hidden_count = result.get("hidden_count")
                summary = (
                    f"스캔 {scanned_rows}건 · 동기화 {matched_count}건 "
                    f"(노출 {visible_count if isinstance(visible_count, int) else 0} · "
                    f"숨김 {hidden_count if isinstance(hidden_count, int) else 0})"
                )
                for key, label in (
                    ("auto_linked_count", "자동연결"),
                    ("unregistered_count", "미등록"),
                    ("unconfirmed_count", "미확인"),
                    ("failed_count", "실패"),
                ):
                    count = result.get(key)
                    if isinstance(count, int) and count > 0:
                        summary += f" · {label} {count}건"
            else:
                changed = next(
                    (
                        result[key]
                        for key in (
                            "applied_count",
                            "changed_count",
                            "hidden_count",
                            "deleted_count",
                        )
                        if isinstance(result.get(key), int)
                    ),
                    0,
                )
                if not changed:
                    for key in ("os_marked_sold", "bunjang_hidden"):
                        value = result.get(key)
                        if isinstance(value, (list, tuple, set, frozenset)):
                            changed = max(changed, len(value))
                failed = result.get("failed_count", 0)
                skipped = result.get("skipped_count", 0)
                protected = int(result.get("sold_protected_count", 0) or 0)
                summary = f"완료 {changed}건 · 실패 {failed}건 · 건너뜀 {skipped}건"
                if protected > 0:
                    summary += f" · 판매완료 보호(숨김 유지) {protected}건"
            details = result.get("skipped_details", ())
            if isinstance(details, (tuple, list)) and details:
                reasons = list(
                    dict.fromkeys(
                        str(item.get("reason"))
                        for item in details
                        if isinstance(item, dict) and item.get("reason")
                    )
                )
                if reasons:
                    summary += "\n" + "\n".join(reasons)
            failures = result.get("failed", ())
            if isinstance(failures, (tuple, list)) and failures:
                errors = list(
                    dict.fromkeys(
                        str(item.get("error")).strip()
                        for item in failures
                        if isinstance(item, dict) and item.get("error")
                    )
                )
                if errors:
                    summary += "\n실패 사유:\n" + "\n".join(f"- {error}" for error in errors[:5])
            return summary
        if isinstance(result, (list, tuple, set)):
            return f"완료 · 결과 {len(result)}건"
        return f"작업 완료 · {result}"

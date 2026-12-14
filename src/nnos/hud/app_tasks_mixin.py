"""Runtime command dispatch and result handlers for MissionControlWindow (PR-79)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QTimer
from PyQt6.QtWidgets import (
    QMessageBox,
)

from nnos.domain.entities import SoldTransitionCommand
from nnos.domain.enums import ChannelCode
from nnos.hud.session_error_prompt import prompt_open_failed_session
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

from .app_workers import _RuntimeTask, _sku_ids_from_payload

CatchupCommand = Callable[[], object]
IntakeCommand = Callable[[dict[str, Any]], object]
ProgressReporter = Callable[[int, int, str], None]
logger = logging.getLogger(__name__)




class MissionControlTasksMixin:
    """Dispatches Bunjang/Band/Market/Exception tasks and formats outcomes."""

    def _handle_exception_action(self, item_id: str, action: str, payload: object) -> None:
        if action == "release_all_unlisted":
            released = 0
            failures: list[str] = []
            bulk_entries = tuple(self._exception_items.values())
            # Process outbox jobs first: releasing one can also remove its
            # reconciled channel listing. Remaining independent listings follow.
            ordered_entries = sorted(
                bulk_entries,
                key=lambda item: 0 if item.kind == "outbox" else 1,
            )
            for bulk_entry in ordered_entries:
                if (
                    not bulk_entry.reconcile_required
                    or bulk_entry.kind not in {"listing", "outbox"}
                    or bulk_entry.channel_code is None
                ):
                    continue
                if bulk_entry.kind == "outbox" and bulk_entry.job_id is None:
                    continue
                if bulk_entry.kind == "listing" and bulk_entry.listing_id is None:
                    continue
                if (
                    bulk_entry.kind == "listing"
                    and ListingRepository(self._db).get_listing(bulk_entry.listing_id or "") is None
                ):
                    continue
                try:
                    SkuRepository(self._db).release_unlisted_reconcile(
                        bulk_entry.sku_id,
                        ChannelCode(bulk_entry.channel_code),
                        listing_id=(
                            bulk_entry.listing_id if bulk_entry.kind == "listing" else None
                        ),
                        job_id=(bulk_entry.job_id if bulk_entry.kind == "outbox" else None),
                        actor="mission_control_hud_bulk_release",
                    )
                    released += 1
                except ValueError as exc:
                    failures.append(str(exc))
            self.studio.refresh()
            suffix = f" · 미처리 {len(failures)}건" if failures else ""
            self._show_error(f"미등록 출고 보류 전체 해제 · {released}건{suffix}")
            self._refresh_after_command()
            return
        entry = self._exception_items.get(item_id)
        if entry is None:
            self._refresh_after_command()
            return
        try:
            if action in {"confirm_sold", "confirm_bid"}:
                price: int | None
                if action == "confirm_bid":
                    if isinstance(payload, bool) or not isinstance(payload, int):
                        raise ValueError("낙찰가는 정수 KRW여야 합니다.")
                    price = payload
                else:
                    price = entry.price_krw
                if price is None:
                    raise ValueError("확정 가능한 판매가가 없습니다.")
                channel = ChannelCode(entry.channel_code or "band")
                self._uow.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=entry.sku_id,
                        sold_channel=channel,
                        final_sold_price=price,
                        actor="mission_control_hud",
                        sold_account_id="default",
                        winning_listing_id=entry.listing_id,
                        sold_reference_url=(
                            next(
                                (
                                    part
                                    for part in entry.evidence.splitlines()
                                    if part.startswith("http")
                                ),
                                None,
                            )
                        ),
                        price_source="HUD_MANUAL_CONFIRMATION",
                        winning_bidder_name=(
                            entry.evidence.splitlines()[0]
                            if entry.kind == "bid" and entry.evidence
                            else ""
                        ),
                        winning_comment_text=(
                            entry.evidence.splitlines()[1]
                            if entry.kind == "bid" and len(entry.evidence.splitlines()) > 1
                            else ""
                        ),
                    )
                )
            elif action == "requeue":
                if entry.job_id is None:
                    raise ValueError("복구할 outbox job이 없습니다.")
                self._outbox.requeue_for_reconcile(entry.job_id)
            elif action == "release_unlisted":
                if not entry.reconcile_required or entry.channel_code is None:
                    raise ValueError("미등록 확인이 가능한 출고 보류 항목이 아닙니다.")
                SkuRepository(self._db).release_unlisted_reconcile(
                    entry.sku_id,
                    ChannelCode(entry.channel_code),
                    listing_id=entry.listing_id,
                    job_id=entry.job_id,
                    actor="mission_control_hud",
                )
                self.studio.refresh()
            else:
                raise ValueError(f"지원하지 않는 명령: {action}")
        except (ValueError, InventoryAlreadyLockedError, RuntimeError) as exc:
            self._show_error(f"{type(exc).__name__}: {exc}")
        finally:
            self._refresh_after_command()

    def _run_catchup(self) -> None:
        if self._catchup_command is None:
            self._show_error("Catch-up orchestrator가 연결되지 않았습니다.")
            return
        try:
            self._catchup_command()
        except Exception as exc:
            self._show_error(f"{type(exc).__name__}: {exc}")
        finally:
            self._refresh_after_command()

    def _start_bunjang_task(
        self,
        label: str,
        operation: Callable[[], object],
        handler: Callable[[object], None],
        *,
        progress_operation: Callable[[ProgressReporter], object] | None = None,
    ) -> None:
        if self._bunjang_task is not None:
            QMessageBox.information(
                self,
                "작업 진행 중",
                "현재 번개장터 작업이 끝난 뒤 다시 시도해 주세요.",
            )
            return
        if self._runtime is None:
            QMessageBox.warning(
                self,
                "서비스 미연결",
                "번개장터 운영 서비스가 연결되지 않았습니다.",
            )
            return
        for button in self.dashboard.operation_buttons:
            button.setEnabled(False)
        self._show_error(label)
        def execute(report: ProgressReporter) -> object:
            if progress_operation is not None:
                return progress_operation(report)
            return operation()

        scope = "both" if ("밴드" in label and "번장" in label) else (
            "band" if "밴드" in label else "bunjang"
        )
        task = _RuntimeTask(
            execute,
            self,
            label,
            session_coordinator=self._session_coordinator,
            channel_scope=scope,
        )
        self._bunjang_task = task
        self._bunjang_task_handler = handler
        self._bunjang_task_label = label
        task.progress.connect(self.dashboard.show_command_progress)
        task.progress.connect(self._update_mini_hud_progress)
        task.completed.connect(self._finish_bunjang_task)
        task.finished.connect(task.deleteLater)
        self._sync_force_stop_button(force_enabled=True)
        task.start()

    def _finish_bunjang_task(self, succeeded: bool, result: object) -> None:
        self._bunjang_task = None
        self._active_task_progress = None
        self.dashboard.clear_command_progress()
        self.mini_hud.update_state(
            progress_label="대기 중",
            task_detail="실행 중인 백그라운드 작업이 없습니다.",
            progress_value=0,
            progress_total=0,
        )
        for button in self.dashboard.operation_buttons:
            button.setEnabled(True)
        self.settings.bunjang_recovery_button.setEnabled(True)
        self.settings.bunjang_live_crawl_button.setEnabled(True)
        self.settings.band_ledger_import_button.setEnabled(True)
        if not succeeded:
            self._bunjang_task_handler = None
            self._bunjang_task_label = ""
            prompt_open_failed_session(
                self,
                self._runtime,
                channel="bunjang",
                title="번개 운영 작업 실패",
                error_text=str(result),
            )
            return
        handler = self._bunjang_task_handler
        self._bunjang_task_handler = None
        payload = result if isinstance(result, dict) else {}
        failed_count = int(payload.get("failed_count", 0) or 0)
        if failed_count > 0:
            prompt_open_failed_session(
                self,
                self._runtime,
                channel="bunjang",
                title="번개 운영 작업 일부 실패",
                error_text=f"실패 {failed_count}건",
            )
        elif any(
            token in self._bunjang_task_label
            for token in ("동기화", "미반영", "반영")
        ):
            self._mark_session_verified("bunjang", "default")
        self._bunjang_task_label = ""
        if handler is not None:
            try:
                handler(result)
            except Exception as exc:
                self._show_error(f"{type(exc).__name__}: {exc}")
        self._refresh_after_command()

    def _refresh_skus_incrementally(self, payload: object) -> None:
        """Propagate local ledger changes cleanly across all 3 core views."""
        requested = _sku_ids_from_payload(payload)
        if requested:
            self.inventory_matrix.refresh_sku_ids(requested)
            self.optimization.refresh_for_skus(requested)
        self.inventory_matrix._reload_bunjang_session()
        self.inventory_matrix._refresh_band_sold_table()
        if getattr(self.bunjang_studio, "_initial_load_done", False):
            self.bunjang_studio.refresh()
        if getattr(self.band_intake_studio, "_initial_load_done", False):
            self.band_intake_studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)

    def _run_bunjang_sync_sold(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "번개장터 전체 페이지 판매 동기화 중...",
            runtime.run_bunjang_sync_sold,
            self._show_bunjang_sync_result,
            progress_operation=lambda report: runtime.run_bunjang_sync_sold(
                progress_callback=report
            ),
        )

    def _run_bunjang_sync_list(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "번개장터 전체 리스트 동기화 중...",
            runtime.sync_bunjang_live_listings,
            self._show_bunjang_list_sync_result,
            progress_operation=lambda report: runtime.sync_bunjang_live_listings(
                progress_callback=report
            ),
        )

    def _run_bunjang_recovery_import(self, folder: str) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 원장 인입 서비스가 연결되지 않았습니다.")
            return
        self.settings.bunjang_recovery_button.setEnabled(False)
        self._start_bunjang_task(
            "번개장터 복구 원장 인입 중...",
            lambda: runtime.import_bunjang_recovery_folder(Path(folder)),
            self._show_bunjang_recovery_result,
        )

    def _run_bunjang_live_crawl(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 원장 수집 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "번장 프로샵 전체 원장 새로 긁어오기",
            "현재 번개장터 프로샵(판매중·숨김)의 전체 상품 정보와 이미지를 수집해\n"
            "새 백업 폴더를 만들고 OS 원장에 1:1 등록합니다.\n"
            "(이미 연결된 PID는 건너뛰므로 중단 후 재실행해도 안전합니다.)\n\n"
            "진행할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.settings.bunjang_live_crawl_button.setEnabled(False)
        self._start_bunjang_task(
            "번장 프로샵 전체 원장 수집 및 백업 중...",
            runtime.crawl_and_rebuild_bunjang_ledger,
            self._show_bunjang_live_crawl_result,
            progress_operation=lambda report: runtime.crawl_and_rebuild_bunjang_ledger(
                progress_callback=report
            ),
        )

    def _show_bunjang_live_crawl_result(self, payload: object) -> None:
        self.settings.bunjang_live_crawl_button.setEnabled(True)
        result = payload if isinstance(payload, dict) else {}
        imported = int(result.get("imported_count", 0))
        visible = int(result.get("visible_count", 0))
        hidden = int(result.get("hidden_count", 0))
        skipped = int(result.get("skipped_existing", 0))
        failed = int(result.get("failed_count", 0))
        total_photos = int(result.get("total_photos", 0))
        empty_photo_count = int(result.get("empty_photo_count", 0))
        backup_dir = str(result.get("backup_dir") or "")
        message = (
            f"번장 프로샵 원장 재구축 완료\n"
            f"신규 등록 {imported:,}벌 (판매중 {visible:,} · 숨김 {hidden:,})\n"
            f"사진 {total_photos:,}장 저장"
            + (f" · 사진 0장 상품 {empty_photo_count:,}개" if empty_photo_count else "")
            + "\n"
            f"기존 중복 건너뜀 {skipped:,}벌 · 실패 {failed:,}건"
        )
        if backup_dir:
            message += f"\n\n새 백업 폴더:\n{backup_dir}"
        QMessageBox.information(self, "번장 프로샵 전체 원장 긁어오기", message)

    def _run_band_ledger_import(self) -> None:
        runtime = self._runtime
        if runtime is None or not callable(getattr(runtime, "import_band_30d_ledger", None)):
            self._show_error("네이버밴드 원장 불러오기 서비스가 연결되지 않았습니다.")
            return
        answer = QMessageBox.question(
            self,
            "네이버밴드 30일 원장 불러오기",
            "최근 30일간 네이버밴드 내 게시글·댓글·낙찰 내역을 수집해\n"
            "OS 원장 상품과 1급 채널 연결을 구축합니다.\n"
            "(읽기 전용 수집이며 밴드 게시글을 삭제하거나 수정하지 않습니다.)\n\n"
            "진행할까요?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self.settings.band_ledger_import_button.setEnabled(False)
        self._start_bunjang_task(
            "네이버밴드 30일 원장 수집 및 연결 중...",
            runtime.import_band_30d_ledger,
            self._show_band_ledger_import_result,
            progress_operation=lambda report: runtime.import_band_30d_ledger(
                days=30,
                progress_callback=report,
            ),
        )

    def _show_band_ledger_import_result(self, payload: object) -> None:
        self.settings.band_ledger_import_button.setEnabled(True)
        result = payload if isinstance(payload, dict) else {}
        total_posts = int(result.get("total_posts", 0))
        matched_skus = int(result.get("matched_skus", 0))
        linked_listings = int(result.get("linked_listings", 0))
        confirmed_sold = int(result.get("confirmed_sold", 0))
        bid_candidates = int(result.get("bid_candidates", 0))
        QMessageBox.information(
            self,
            "네이버밴드 30일 원장 불러오기 완료",
            f"최근 30일 밴드 게시글 {total_posts:,}건을 스캔했습니다.\n"
            f"• OS 원장 매칭 상품: {matched_skus:,}벌\n"
            f"• 신규 1급 채널 연결: {linked_listings:,}건\n"
            f"• 낙찰 확정 감지: {confirmed_sold:,}건 · 입찰 후보: {bid_candidates:,}건",
        )

    def _show_bunjang_list_sync_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        QMessageBox.information(
            self,
            "번개 리스트 동기화",
            "전체 리스트 동기화 완료\n"
            f"확인 {result.get('matched_count', 0)}건 · "
            f"신규 자동 연결 {result.get('auto_linked_count', 0)}건 · "
            f"노출 {result.get('visible_count', 0)}건 · "
            f"숨김 {result.get('hidden_count', 0)}건 · "
            f"미등록 PID {result.get('unregistered_count', 0)}건 · "
            f"미확인 {result.get('unconfirmed_count', 0)}건 · "
            f"계정 오류 {result.get('failed_count', 0)}건",
        )

    def _run_bunjang_diagnosis(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "전체 상품 가격·노출 진단 중...",
            runtime.diagnose_bunjang_optimizations,
            self._show_bunjang_diagnosis_result,
            progress_operation=lambda report: runtime.diagnose_bunjang_optimizations(
                progress_callback=report
            ),
        )

    def _show_bunjang_diagnosis_result(self, payload: object) -> None:
        count = len(payload) if isinstance(payload, (list, tuple)) else 0
        QMessageBox.information(
            self,
            "가격·노출 진단",
            f"진단 완료 · 신규/갱신 제안 {count:,}건\n가격 · 노출 관리 화면에서 확인해 주세요.",
        )
        self.optimization.refresh()
        self._set_optimization_pending_count(self.optimization.optimization_pending_count)

    def _run_bunjang_apply_dirty(self) -> None:
        runtime = self._runtime
        if runtime is None:
            self._show_error("번개장터 운영 서비스가 연결되지 않았습니다.")
            return
        self._start_bunjang_task(
            "미반영 번개 상품 확인 및 반영 중...",
            runtime.push_all_dirty_bunjang_updates,
            self._show_bunjang_apply_dirty_result,
            progress_operation=lambda report: runtime.push_all_dirty_bunjang_updates(
                progress_callback=report
            ),
        )

    def _run_market_harvest(self) -> None:
        runtime = self._runtime
        harvester = (
            getattr(runtime, "market_warehouse_harvester", None)
            if runtime is not None
            else None
        )
        if harvester is None:
            self._show_error("시세 웨어하우스 수집 서비스가 연결되지 않았습니다.")
            return
        if self._bunjang_task is not None:
            self._show_error("다른 백그라운드 마켓 작업이 끝난 뒤 다시 시도해 주세요.")
            return
        self.dashboard.market_harvest_button.setEnabled(False)
        self.dashboard.show_market_harvest_progress(0, 0, "대상 시세 버킷 확인 중")

        def operation(report: ProgressReporter) -> object:
            return harvester.harvest(progress_callback=report)

        task = _RuntimeTask(
            operation,
            self,
            "우리 상점 브랜드 시세 DB 보강 중...",
            session_coordinator=self._session_coordinator,
            channel_scope="bunjang",
        )
        self._bunjang_task = task
        task.progress.connect(self.dashboard.show_market_harvest_progress)
        task.completed.connect(self._finish_market_harvest)
        task.finished.connect(task.deleteLater)
        self._sync_force_stop_button(force_enabled=True)
        task.start()

    def _finish_market_harvest(self, succeeded: bool, result: object) -> None:
        self._bunjang_task = None
        self._clear_mini_hud_task()
        self.dashboard.market_harvest_button.setEnabled(True)
        self.dashboard.clear_market_harvest_progress()
        if not succeeded:
            self._show_error(f"시세 DB 보강 실패: {result}")
            return
        payload = result if isinstance(result, dict) else {}
        self.dashboard.set_market_warehouse_summary(
            int(payload.get("warehouse_count", 0)),
            int(payload.get("sold_count", 0)),
        )
        self._show_error(
            f"우리 상점 브랜드 시세 DB 보강 완료 · "
            f"{int(payload.get('observed_count', 0)):,}건 수집"
        )

    def _show_bunjang_sync_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        titles = result.get("newly_sold_titles", [])
        title_text = "\n".join(f"• {title}" for title in titles[:8])
        if len(titles) > 8:
            title_text += f"\n외 {len(titles) - 8}건"
        message = (
            f"전체 페이지 판매 동기화 완료\n"
            f"스캔 페이지 {result.get('scanned_pages', 0)}개 · "
            f"스캔 행 {result.get('scanned_rows', 0)}개 · "
            f"신규 판매 {result.get('newly_sold_count', 0)}건 · "
            f"계정 오류 {result.get('failed_count', 0)}건"
        )
        if title_text:
            message += f"\n\n{title_text}"
        QMessageBox.information(self, "번개 판매 동기화", message)

    def _show_bunjang_recovery_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        imported = int(result.get("imported_count", 0))
        skipped_existing = int(result.get("skipped_existing", 0))
        skipped_invalid = int(result.get("skipped_invalid", 0))
        message = (
            f"번개 원장 인입 완료 · 신규 연결 {imported}벌 / "
            f"기존 중복 {skipped_existing}벌"
        )
        if skipped_invalid:
            message += f" · 유효하지 않아 건너뜀 {skipped_invalid}벌"
        QMessageBox.information(self, "번개 원장 1:1 불러오기", message)

    def _show_bunjang_apply_dirty_result(self, payload: object) -> None:
        result = payload if isinstance(payload, dict) else {}
        message = (
            "수정 반영 작업 완료 · "
            f"적용 {result.get('applied_count', 0)}건 · "
            f"확인 필요 {result.get('failed_count', 0)}건 · "
            f"건너뜀 {result.get('skipped_count', 0)}건"
        )
        details = result.get("skipped_details", ())
        if isinstance(details, (list, tuple)) and details:
            reasons = [
                str(item.get("reason", ""))
                for item in details[:10]
                if isinstance(item, dict) and item.get("reason")
            ]
            if reasons:
                message += "\n\n" + "\n".join(dict.fromkeys(reasons))
        QMessageBox.information(
            self,
            "미반영 상품 번개 반영 결과",
            message,
        )

    def _run_intake(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        if self._intake_command is None:
            self.intake.status_label.setText("Intake orchestrator 미연결")
            return
        self.intake.run_button.setEnabled(False)
        try:
            result = self._intake_command(payload)
            if isinstance(result, dict):
                intake_result = result.get("intake")
                reports = result.get("dispatch_reports", ())
                created = len(getattr(intake_result, "created_sku_ids", ()))
                completed = sum(len(getattr(report, "completed", ())) for report in reports)
                quarantined = sum(len(getattr(report, "quarantined", ())) for report in reports)
                self.intake.status_label.setText(
                    f"사입 {created}벌 · 채널 출고 {completed}건 · 확인 필요 {quarantined}건"
                )
            else:
                self.intake.status_label.setText("완료")
        except Exception as exc:
            self.intake.status_label.setText(f"{type(exc).__name__}: {exc}")
        finally:
            self.intake.run_button.setEnabled(True)
            self._refresh_after_command()

    def _refresh_after_command(self) -> None:
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        self._refresh_matrix_if_idle()
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix._reload_bunjang_session()

    def _refresh_after_ledger_reset(self, _counts: object) -> None:
        self.bunjang_intake_studio.refresh()
        self.band_intake_studio.refresh()
        self.view_model.refresh()
        QTimer.singleShot(1_200, self._prewarm_inventory_matrix)
        if not self.inventory_matrix.has_running_task():
            self.inventory_matrix._reload_bunjang_session()

    def _show_error(self, message: str) -> None:
        status_bar = self.statusBar()
        if status_bar is not None:
            status_bar.showMessage(message, 8_000)

    def _mark_session_verified(self, channel: str, account: str) -> None:
        marker = getattr(self._runtime, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker(channel, account)
            except Exception as exc:
                self._show_error(f"로그인 확인 시각 저장 실패: {exc}")

    def get_active_hud_tasks(self) -> list[dict[str, object]]:
        """Return currently executing tasks for this store (empty when idle)."""
        store_id = "damine" if self.store_profile_id == "damine" else "ninety_nine"
        store_name = "다미네" if store_id == "damine" else "나인티나인"
        tasks: list[dict[str, object]] = []
        progress = self._active_task_progress
        val = progress[0] if progress else 0
        tot = progress[1] if progress else 0
        prog_label = progress[2] if progress and progress[2] else ""

        def _entry(label: str, v: int = 0, t: int = 0) -> dict[str, object]:
            return {
                "store_id": store_id,
                "store_name": store_name,
                "label": label,
                "value": v,
                "total": t,
            }

        if self._bunjang_task is not None and self._bunjang_task.isRunning():
            label = (
                prog_label
                or str(self._bunjang_task_label or "").strip()
                or "번장/밴드 작업 중"
            )
            tasks.append(_entry(label, val, tot))

        if self._band_permission_task is not None and self._band_permission_task.isRunning():
            matrix = getattr(self, "inventory_matrix", None)
            perm_lbl = getattr(matrix, "band_permission_status_label", None)
            perm_raw = perm_lbl.text().strip() if perm_lbl is not None else ""
            tasks.append(_entry(perm_raw or "21:00 마감 장전 중"))

        if self._clockwork_worker is not None and self._clockwork_worker.isRunning():
            cw_label = str(getattr(self, "_clockwork_status_text", "") or "").strip()
            tasks.append(_entry(cw_label or "자율 동기화 실행 중"))

        for fallback_label, view in (
            ("번장 작업실 처리 중", self.bunjang_intake_studio),
            ("밴드 작업실 처리 중", self.band_intake_studio),
            ("통합 재고 작업 중", self.inventory_matrix),
            ("예약·로테이션 작업 중", self.cashflow),
            ("최적화 작업 중", self.optimization),
            ("번장 상세 스튜디오 작업 중", self.bunjang_studio),
            ("번장 대기열 작업 중", self.bunjang_queue),
        ):
            checker = getattr(view, "has_running_task", None)
            if callable(checker) and checker():
                tasks.append(_entry(prog_label or fallback_label, val, tot))
        return tasks

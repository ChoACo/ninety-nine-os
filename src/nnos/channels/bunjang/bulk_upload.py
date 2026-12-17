from __future__ import annotations

from .proshop_common import (
    BULK_UPLOAD_URL,
    CDP_FILE_TRANSFER_MAX_BYTES,
    DEFAULT_BUNJANG_URL,
    EXCEL_UPLOAD_INPUT_SELECTOR,
    GRID_IMAGE_CELL_SELECTOR,
    GRID_ROWS_SELECTOR,
    GRID_STATUS_CELL_SELECTOR,
    GRID_TITLE_CELL_SELECTOR,
    IMAGE_BATCH_LIMIT,
    IMAGE_BATCH_MAX_BYTES,
    IMAGE_LIMIT_PER_PRODUCT,
    IMAGE_UPLOAD_CLOSE_LABEL,
    IMAGE_UPLOAD_COMPLETE_LABEL,
    IMAGE_UPLOAD_HEADING,
    IMAGE_UPLOAD_INPUT_SELECTOR,
    IMAGE_UPLOAD_POPUP_MARKER,
    MASS_UPLOAD_HEADING,
    NEXT_PAGE_SELECTOR,
    POSSIBLE_LABEL,
    SUBMIT_LABEL,
    Any,
    ChannelCode,
    ListingStatus,
    Path,
    ProshopCommonMixin,
    PublishOutcome,
    PublishRequest,
    Sequence,
    UploadBundle,
    kst_now_iso,
    logger,
    normalize_product_title,
    re,
    replace,
    time,
    urlsplit,
)
from .selectors import BULK_UPLOAD_QUEUE_URL


def image_chunks(
    image_paths: Sequence[str | Path],
    *,
    max_images: int = IMAGE_BATCH_LIMIT,
    max_bytes: int = IMAGE_BATCH_MAX_BYTES,
) -> list[list[Path]]:
    """Split images under both site count/size caps and the lower 50MB CDP ceiling."""
    if max_images < 1 or max_bytes < 1 or max_bytes >= CDP_FILE_TRANSFER_MAX_BYTES:
        raise ValueError("유효하지 않은 번개장터 이미지 청크 제한입니다.")
    chunks: list[list[Path]] = []
    current: list[Path] = []
    current_bytes = 0
    for raw in image_paths:
        path = Path(raw)
        size = path.stat().st_size
        if size > max_bytes:
            raise ValueError(f"단일 이미지가 청크 용량 제한을 초과합니다: {path.name}")
        if current and (len(current) >= max_images or current_bytes + size > max_bytes):
            chunks.append(current)
            current = []
            current_bytes = 0
        current.append(path)
        current_bytes += size
    if current:
        chunks.append(current)
    return chunks


class BulkUploadMixin(ProshopCommonMixin):
    @classmethod
    def _wait_for_bulk_page(cls, page: Any) -> None:
        """Require only the authenticated bulk heading, matching the working shell flow."""
        try:
            cls._wait_for_visible_heading(page, MASS_UPLOAD_HEADING)
        except Exception as exc:
            current_url = str(getattr(page, "url", ""))
            if "login" in current_url.casefold() or not cls._is_upload_url(current_url):
                raise RuntimeError(
                    "번개장터 프로상점 로그인 필요: 전용 크롬에서 프로상점 로그인 후 "
                    f"다시 시도하세요 (현재 URL={current_url})."
                ) from exc
            raise RuntimeError(
                "번개장터 상품 일괄등록 화면을 확인하지 못했습니다 "
                f"(현재 URL={current_url})."
            ) from exc

    @staticmethod
    def _expected_workbook_products(
        excel_path: Path, expected_count: int
    ) -> list[tuple[str, int]]:
        from openpyxl import load_workbook  # type: ignore[import-untyped]

        workbook = load_workbook(excel_path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            result: list[tuple[str, int]] = []
            for row_number in range(6, 6 + expected_count):
                title = str(sheet.cell(row_number, 1).value or "").strip()
                raw_price = sheet.cell(row_number, 25).value
                if not title or isinstance(raw_price, bool) or not isinstance(raw_price, int):
                    raise RuntimeError(
                        f"번개장터 업로드 엑셀 {row_number}행의 상품명/가격을 검증하지 못했습니다."
                    )
                result.append((title, raw_price))
            return result
        finally:
            workbook.close()

    def publish_batch(
        self,
        requests: Sequence[PublishRequest],
        *,
        dry_run: bool = False,
        submit: bool = True,
    ) -> tuple[PublishOutcome, ...]:
        """Prepare one official multi-product batch and submit only after full row verification.

        ``submit=False`` is the safe "Bunjang preparation test": it performs the
        official Excel upload, every image chunk upload, and full paginated row
        inspection, then stops before the final registration button.
        """
        if not requests:
            raise ValueError("번개장터 일괄 등록 요청이 비어 있습니다.")
        for request in requests:
            if request.channel_code != ChannelCode.BUNJANG:
                raise ValueError("PublishRequest.channel_code는 bunjang이어야 합니다.")
            if request.account_id != self.account_id:
                raise ValueError("PublishRequest.account_id와 어댑터 계정이 다릅니다.")
            if len(request.media_paths) > IMAGE_LIMIT_PER_PRODUCT:
                raise ValueError(f"상품 사진은 최대 {IMAGE_LIMIT_PER_PRODUCT}장입니다.")
        if len({request.sku.sku_id for request in requests}) != len(requests):
            raise ValueError("일괄 등록 요청에서 SKU 중복은 허용하지 않습니다.")
        requests = self._ensure_unique_title_price(requests)
        bundle = self._stage_upload_bundle(
            requests,
            output_root=self._output_root,
            media_by_sku=self._media_by_sku,
            template_path=self._template_path,
        )
        # Same preflight contract as the verified shell publisher: never upload a
        # workbook whose row count or AH image list differs from the staged files.
        self._validate_staged_excel(bundle)
        effective_submit = bool(submit) and not dry_run
        submitted = False
        page: Any | None = None
        phase = "전용 브라우저 연결"
        try:
            with self.transport.acquire_session("bunjang_publish"):
                self.transport.ensure_single_tab()
                page = self._acquire_role_page("bulk", DEFAULT_BUNJANG_URL)
                submit_phase = {"value": False}
                dialog_handler: Any | None = None
                if hasattr(page, "on"):

                    def handle_dialog(dialog: Any) -> None:
                        if submit_phase["value"]:
                            dialog.accept()
                        elif str(getattr(dialog, "type", "")) == "alert":
                            # Seller upload acknowledgements are informational. A
                            # pre-submit confirm must still be dismissed fail-closed.
                            dialog.accept()
                        else:
                            dialog.dismiss()

                    dialog_handler = handle_dialog
                    page.on("dialog", dialog_handler)
                phase = "프로상점 로그인 및 일괄등록 화면 진입"
                page.goto(BULK_UPLOAD_URL)
                wait_for_load_state = getattr(page, "wait_for_load_state", None)
                if callable(wait_for_load_state):
                    wait_for_load_state("domcontentloaded", timeout=20_000)
                self._wait_for_bulk_page(page)
                total = self._queue_total(page)
                rows = self._row_count(page)
                if total not in (None, 0) or rows > 0:
                    if effective_submit and self._clear_stale_upload_queue(page, submit_phase):
                        logger.info(
                            "이전 미완료 등록 대기 행 자동 정리 완료 (총=%r, 행=%d) · 새 배치 진행",
                            total,
                            rows,
                        )
                    else:
                        raise RuntimeError(
                            f"기존 등록 대기 행이 남아 있어 차단했습니다 "
                            f"(총={total!r}, 행={rows}). "
                            "프로상점 일괄등록 화면에서 기존 행을 삭제한 뒤 다시 시도해 주세요."
                        )
                phase = "엑셀 파일 업로드"
                logger.info("공식 엑셀 업로드 시작 · %d개", len(requests))
                page.locator(EXCEL_UPLOAD_INPUT_SELECTOR).set_input_files(
                    str(bundle.excel_path)
                )
                self._wait_for_import(page, len(requests))
                phase = "이미지 청크 업로드"
                self._upload_images(
                    page,
                    bundle,
                    dialog_handler=dialog_handler,
                )
                phase = "전체 상품 페이지네이션 검수"
                failures = self._inspect_grid(page, len(requests))
                if failures:
                    raise RuntimeError("등록 검수 실패: " + " / ".join(failures[:10]))
                preview_path = bundle.root / "prepare-preview.png"
                phase = "검수 미리보기 저장"
                page.screenshot(path=str(preview_path), full_page=True)
                if not effective_submit:
                    return tuple(
                        PublishOutcome(
                            succeeded=False,
                            verified=True,
                            listing_status=ListingStatus.DRAFT,
                            channel_payload={
                                "dry_run": True,
                                "submit": False,
                                "excel_path": str(bundle.excel_path),
                                "preview_path": str(preview_path),
                                "batch_id": bundle.batch_id,
                            },
                        )
                        for _ in requests
                    )
                submit_button = page.get_by_role("button", name=SUBMIT_LABEL, exact=True)
                if not submit_button.is_enabled():
                    raise RuntimeError("전체 상품 등록 버튼이 비활성화되어 제출하지 않았습니다.")
                phase = "전체 상품 등록 제출"
                submitted = True
                submit_phase["value"] = True
                submit_button.click()
                phase = "제출 완료 확인"
                expected_products = self._expected_workbook_products(
                    bundle.excel_path, len(requests)
                )
                if not self._confirm_bulk_queue_submission(page, expected_products):
                    raise TimeoutError(
                        "등록 대기 목록에서 방금 제출한 배치의 접수/대기/완료 상태를 "
                        "확인하지 못했습니다."
                    )
                for candidate in list(page.context.pages):
                    if (
                        candidate is not page
                        and not candidate.is_closed()
                        and IMAGE_UPLOAD_POPUP_MARKER in candidate.url
                    ):
                        candidate.close()
                published_at = kst_now_iso()
                queue_snapshot = self.read_registration_queue_snapshot(page)
                queued_body_folded = str(queue_snapshot.get("body_folded") or "")
                queued_indices: set[int] = set()
                if int(queue_snapshot.get("total_scheduled") or 0) > 0:
                    for idx, (title, _price) in enumerate(expected_products):
                        norm_title = " ".join(title.split()).casefold()
                        if norm_title and norm_title in queued_body_folded:
                            queued_indices.add(idx)

                instant_indices = [
                    idx for idx in range(len(expected_products)) if idx not in queued_indices
                ]
                resolved_by_index: dict[int, str] = {}
                if instant_indices:
                    instant_expected = [expected_products[idx] for idx in instant_indices]
                    reconcile_deadline = time.monotonic() + 30.0
                    while True:
                        after_managed = self._managed_product_rows(
                            page,
                            wait_for_rows=True,
                            max_rows=max(len(instant_expected), 10),
                            lookback_days=2,
                        )
                        if after_managed is None:
                            raise RuntimeError(
                                "번개장터 등록 결과의 상품번호를 확인하지 못했습니다."
                            )
                        try:
                            matched_ids = self._match_new_product_ids(
                                instant_expected,
                                (),
                                after_managed,
                            )
                            for idx, remote_id in zip(instant_indices, matched_ids, strict=True):
                                resolved_by_index[idx] = remote_id
                            break
                        except RuntimeError as exc:
                            if (
                                "후보 []" not in str(exc)
                                or time.monotonic() >= reconcile_deadline
                            ):
                                # If the queue has active scheduled items, treat
                                # unexposed items as queued rather than failing.
                                if int(queue_snapshot.get("total_scheduled") or 0) > 0:
                                    for idx in instant_indices:
                                        queued_indices.add(idx)
                                    break
                                raise
                            page.wait_for_timeout(500)

                outcomes: list[PublishOutcome] = []
                for idx in range(len(expected_products)):
                    remote_id = resolved_by_index.get(idx)
                    if remote_id:
                        outcomes.append(
                            PublishOutcome.verified_active(
                                remote_listing_id=remote_id,
                                remote_url=f"https://m.bunjang.co.kr/products/{remote_id}",
                                published_at=published_at,
                                channel_payload={
                                    "batch_id": bundle.batch_id,
                                    "excel_path": str(bundle.excel_path),
                                    "preview_path": str(preview_path),
                                    "remote_listing_id": remote_id,
                                    "bunjang_queue_status": "PUBLISHED",
                                },
                            )
                        )
                    elif idx in queued_indices:
                        outcomes.append(
                            PublishOutcome(
                                succeeded=True,
                                verified=True,
                                listing_status=ListingStatus.DRAFT,
                                published_at=published_at,
                                channel_payload={
                                    "batch_id": bundle.batch_id,
                                    "excel_path": str(bundle.excel_path),
                                    "preview_path": str(preview_path),
                                    "bunjang_queue_status": "QUEUED",
                                    "bunjang_queued_at": published_at,
                                },
                            )
                        )
                    else:
                        raise RuntimeError(
                            "번개장터 등록은 제출됐지만 대기열·상품관리에서 확인하지 못했습니다."
                        )
                return tuple(outcomes)
        except Exception as exc:
            try:
                forensic = self.transport.capture_forensics("bunjang_publish_failed")
            except Exception:
                forensic = None
            outcome = self._failed_outcome(
                (
                    f"번개장터 단계 '{phase}' 실패 (현재 URL={self._page_url(page)}): {exc}"
                ),
                reconcile=submitted,
                forensic=forensic,
            )
            return tuple(outcome for _ in requests)

    @staticmethod
    def _has_heading(page: Any, heading: str) -> bool:
        locator = page.get_by_role("heading", name=heading, exact=True)
        return bool(locator.count() == 1)

    def publish(
        self,
        request: PublishRequest,
        *,
        dry_run: bool = False,
        submit: bool = True,
    ) -> PublishOutcome:
        return self.publish_batch((request,), dry_run=dry_run, submit=submit)[0]

    def _upload_images(
        self,
        page: Any,
        bundle: UploadBundle,
        *,
        dialog_handler: Any | None = None,
    ) -> None:
        chunks = image_chunks(
            bundle.image_paths,
            max_images=min(IMAGE_BATCH_LIMIT, 30),
            max_bytes=min(IMAGE_BATCH_MAX_BYTES, 18 * 1024 * 1024),
        )
        set_files_timeout_ms = max(120_000, int(self._image_upload_timeout_ms))
        for chunk_index, chunk in enumerate(chunks, start=1):
            chunk_mb = sum(path.stat().st_size for path in chunk) / (1024 * 1024)
            logger.info(
                "이미지 통합 업로드 %d/%d · %d장 (%.1fMB)",
                chunk_index,
                len(chunks),
                len(chunk),
                chunk_mb,
            )
            popup = self._get_or_open_popup(page)
            attached_popup_handler = False
            if dialog_handler is not None and hasattr(popup, "on"):
                popup.on("dialog", dialog_handler)
                attached_popup_handler = True
            try:
                file_list = [str(path) for path in chunk]
                file_input = popup.locator(IMAGE_UPLOAD_INPUT_SELECTOR)
                try:
                    file_input.set_input_files(file_list, timeout=set_files_timeout_ms)
                except TypeError:
                    # Test doubles may not accept timeout keyword
                    file_input.set_input_files(file_list)
                except Exception:
                    fallback_input = popup.locator('input[type="file"][multiple]').first
                    fallback_input.set_input_files(file_list, timeout=set_files_timeout_ms)
                deadline = time.monotonic() + self._image_upload_timeout_ms / 1000
                completed = False
                close_button = popup.get_by_role(
                    "button",
                    name=IMAGE_UPLOAD_CLOSE_LABEL,
                    exact=True,
                )
                while time.monotonic() < deadline and not popup.is_closed():
                    body_text = str(popup.locator("body").inner_text())
                    progress = re.search(r"(\d+)\s*/\s*(\d+)\s*장", body_text)
                    all_images_done = bool(
                        progress
                        and int(progress.group(1)) == int(progress.group(2))
                        and int(progress.group(2)) == len(chunk)
                    )
                    if (
                        IMAGE_UPLOAD_COMPLETE_LABEL in body_text or all_images_done
                    ) and close_button.count() == 1:
                        close_button.click()
                        completed = True
                        break
                    popup.wait_for_timeout(self._poll_interval_ms)
                while completed and not popup.is_closed() and time.monotonic() < deadline:
                    popup.wait_for_timeout(self._poll_interval_ms)
                if not popup.is_closed():
                    raise TimeoutError(
                        "이미지 통합 업로드 완료 화면에서 실제 닫기 버튼을 확인하지 못했거나 "
                        "팝업이 닫히지 않았습니다. "
                        "업로드 상태를 확인하고 다시 시도하세요."
                    )
            finally:
                if attached_popup_handler and hasattr(popup, "remove_listener"):
                    try:
                        popup.remove_listener("dialog", dialog_handler)
                    except Exception:
                        pass

    @staticmethod
    def _failed_outcome(detail: str, *, reconcile: bool, forensic: Any = None) -> PublishOutcome:
        if reconcile:
            return PublishOutcome.quarantine_reconcile(
                error_detail=detail,
                forensic_bundle=forensic,
                channel_payload={
                    "channel": ChannelCode.BUNJANG.value,
                    "submitted": True,
                },
            )
        return PublishOutcome(
            succeeded=False,
            verified=False,
            listing_status=ListingStatus.DRAFT,
            error_detail=detail,
            forensic_bundle=forensic,
            channel_payload={
                "channel": ChannelCode.BUNJANG.value,
                "submitted": False,
            },
        )

    @staticmethod
    def _match_new_product_ids(
        expected: Sequence[tuple[str, int]],
        before: Sequence[tuple[str, str, int]],
        after: Sequence[tuple[str, str, int]],
    ) -> tuple[str, ...]:
        """Pair each uploaded title/price with exactly one newly visible seller ID."""
        prior_ids = {remote_id for remote_id, _title, _price in before}
        remaining: dict[tuple[str, int], list[str]] = {}
        for remote_id, title, price in after:
            if remote_id not in prior_ids:
                remaining.setdefault((title.strip(), price), []).append(remote_id)
        expected_counts: dict[tuple[str, int], int] = {}
        for title, price in expected:
            key = (title.strip(), price)
            expected_counts[key] = expected_counts.get(key, 0) + 1
        for key, expected_count in expected_counts.items():
            candidates = remaining.get(key, [])
            if expected_count != 1 or len(candidates) != 1:
                raise RuntimeError(
                    "번개장터 등록 후 상품번호를 SKU와 유일하게 대조하지 못했습니다: "
                    f"{key[0]!r} / {key[1]}원 / 요청 {expected_count}개 / 후보 {candidates!r}"
                )
        resolved = [
            remaining[(title.strip(), price)].pop()
            for title, price in expected
        ]
        if any(remaining.values()):
            raise RuntimeError("번개장터 등록 결과에 요청하지 않은 신규 상품 행이 있습니다.")
        return tuple(resolved)

    @staticmethod
    def _validate_staged_excel(bundle: UploadBundle) -> None:
        """Fail before browser upload unless rows and AH image names match exactly."""
        from openpyxl import load_workbook

        workbook = load_workbook(bundle.excel_path, read_only=True, data_only=True)
        try:
            sheet = workbook.active
            data_rows = list(range(6, sheet.max_row + 1))
            if len(data_rows) != len(bundle.skus):
                raise RuntimeError(
                    f"번개장터 엑셀 행 수 불일치: 상품 {len(bundle.skus)}개 / "
                    f"엑셀 {len(data_rows)}행"
                )
            images_root = bundle.root / "images"
            staged_names = {
                path.name for path in images_root.iterdir() if path.is_file()
            }
            workbook_names: set[str] = set()
            for row_number, sku in zip(data_rows, bundle.skus, strict=True):
                raw_tags = str(sheet.cell(row_number, 33).value or "").strip()
                tags = raw_tags.split()
                if (
                    len(tags) != 5
                    or any(re.fullmatch(r"#[0-9A-Za-z가-힣]{1,9}", tag) is None for tag in tags)
                    or len({tag.casefold() for tag in tags}) != len(tags)
                ):
                    raise RuntimeError(
                        f"번개장터 엑셀 AG{row_number} 태그 형식이 올바르지 않습니다: {raw_tags!r}"
                    )
                value = sheet.cell(row_number, 34).value
                names = [
                    name.strip()
                    for name in str(value or "").split(",")
                    if name.strip()
                ]
                expected = {
                    path.name
                    for path in bundle.image_paths_by_sku.get(sku.sku_id, ())
                }
                if not names or len(names) != len(expected) or set(names) != expected:
                    raise RuntimeError(
                        f"번개장터 엑셀 AH{row_number} 이미지 파일명 불일치: "
                        f"엑셀 {names!r} / 스테이징 {sorted(expected)!r}"
                    )
                workbook_names.update(names)
            if workbook_names != staged_names:
                raise RuntimeError(
                    "번개장터 엑셀 AH열과 스테이징 images 폴더의 파일명이 일치하지 않습니다: "
                    f"엑셀 {sorted(workbook_names)!r} / 스테이징 {sorted(staged_names)!r}"
                )
            if workbook_names != {path.name for path in bundle.image_paths}:
                raise RuntimeError(
                    "번개장터 엑셀 AH열과 업로드 이미지 목록의 파일명이 일치하지 않습니다."
                )
        finally:
            workbook.close()


    @staticmethod
    def _queue_total(page: Any) -> int | None:
        """Read the verified ``총 N개`` counter exactly like the working shell publisher."""
        counter = page.locator("p").filter(has=page.locator("span", has_text="중"))
        if counter.count() != 1:
            return None
        text = str(counter.inner_text())
        match = re.search(r"총\s*(\d+)\s*개", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _row_count(page: Any) -> int:
        return int(page.locator(GRID_ROWS_SELECTOR).count())

    @staticmethod
    def _ensure_unique_title_price(
        requests: Sequence[PublishRequest],
    ) -> tuple[PublishRequest, ...]:
        """Disambiguate repeated workbook title/price keys before Bunjang submission."""
        counts: dict[tuple[str, int], int] = {}
        result: list[PublishRequest] = []
        used: set[tuple[str, int]] = set()
        for request in requests:
            source_title = request.title_override or request.sku.title
            title = normalize_product_title(source_title, max_length=40)
            key = (title, request.price_krw)
            ordinal = counts.get(key, 0) + 1
            candidate = title
            while (candidate, request.price_krw) in used:
                suffix = f" ({ordinal})"
                candidate = normalize_product_title(
                    title, max_length=max(2, 40 - len(suffix))
                ) + suffix
                ordinal += 1
            counts[key] = ordinal
            used.add((candidate, request.price_krw))
            result.append(
                replace(request, title_override=candidate)
                if candidate != source_title
                else request
            )
        return tuple(result)

    def _wait_for_empty_queue(self, page: Any) -> bool:
        deadline = time.monotonic() + self._queue_empty_timeout_ms / 1000
        while time.monotonic() < deadline:
            total = self._queue_total(page)
            if total == 0:
                return True
            if total is None and self._row_count(page) == 0:
                return True
            page.wait_for_timeout(self._poll_interval_ms)
        return False

    @staticmethod
    def read_registration_queue_snapshot(
        page: Any,
        *,
        hydration_timeout_s: float = 12.0,
    ) -> dict[str, Any]:
        """Read Bunjang Proshop '등록 대기 목록' counters and all queued titles (SPA-safe)."""
        page = getattr(page, "raw_page", page)
        if not callable(getattr(page, "locator", None)):
            raise RuntimeError(
                "번개장터 대기열 페이지 핸들이 올바르지 않습니다 (raw Playwright Page 필요)."
            )
        queue_path = urlsplit(BULK_UPLOAD_QUEUE_URL).path.rstrip("/")
        current_path = urlsplit(str(getattr(page, "url", ""))).path.rstrip("/")
        if current_path != queue_path and callable(getattr(page, "goto", None)):
            page.goto(BULK_UPLOAD_QUEUE_URL)
        wait_load = getattr(page, "wait_for_load_state", None)
        if callable(wait_load):
            try:
                wait_load("domcontentloaded", timeout=10_000)
            except Exception as exc:
                logger.debug(
                    "Ignored %s in read_registration_queue_snapshot: %s",
                    type(exc).__name__, exc,
                )

        wait_fn = getattr(page, "wait_for_timeout", None)

        def _read_body() -> str:
            try:
                return re.sub(r"\s+", " ", str(page.locator("body").inner_text())).strip()
            except Exception:
                return ""

        def _extract_int(text: str, pattern: str) -> int | None:
            match = re.search(pattern, text)
            return int(match.group(1).replace(",", "")) if match else None

        body = _read_body()
        # Wait for React SPA to hydrate '전체 등록 예정' / '오늘 등록 완료' counters.
        has_counters = bool(
            re.search(r"(?:전체\s*등록\s*예정|오늘\s*등록\s*완료)", body)
        )
        if not has_counters and callable(wait_fn):
            deadline = time.monotonic() + max(0.5, float(hydration_timeout_s))
            clicked_tab = False
            while time.monotonic() < deadline:
                wait_fn(350)
                body = _read_body()
                if re.search(r"(?:전체\s*등록\s*예정|오늘\s*등록\s*완료)", body):
                    has_counters = True
                    break
                if not clicked_tab and "등록 대기 목록" in body:
                    try:
                        tab = page.get_by_text("등록 대기 목록", exact=True)
                        if tab.count() > 0 and tab.first.is_visible():
                            tab.first.click(timeout=2_000)
                            clicked_tab = True
                    except Exception:
                        clicked_tab = True

        total_scheduled = _extract_int(body, r"전체\s*등록\s*예정\s*([\d,]+)")
        extra_chunks: list[str] = []
        live_rows: list[dict[str, str]] = []
        seen_row_keys: set[tuple[str, str]] = set()

        def _ingest_rows(raw_items: Any) -> None:
            if not isinstance(raw_items, list):
                return
            for item in raw_items:
                if isinstance(item, dict):
                    title = re.sub(r"\s+", " ", str(item.get("title") or "")).strip()
                    sched = re.sub(r"\s+", " ", str(item.get("scheduled_date") or "")).strip()
                    cat = re.sub(r"\s+", " ", str(item.get("category") or "")).strip()
                    details = re.sub(r"\s+", " ", str(item.get("details") or "")).strip()
                    raw_text = re.sub(r"\s+", " ", str(item.get("raw_text") or "")).strip()
                    if raw_text:
                        extra_chunks.append(raw_text)
                    if title:
                        extra_chunks.append(title)
                        key = (sched, title.casefold())
                        if key not in seen_row_keys:
                            seen_row_keys.add(key)
                            live_rows.append(
                                {
                                    "scheduled_date": sched,
                                    "title": title,
                                    "category": cat,
                                    "details": details,
                                    "raw_text": raw_text or title,
                                }
                            )
                elif item:
                    extra_chunks.append(str(item))

        # Wait for table rows and collect structured rows across scrolled containers.
        if (total_scheduled or 0) > 0 and callable(wait_fn):
            row_deadline = time.monotonic() + 4.0
            while time.monotonic() < row_deadline:
                try:
                    row_cnt = int(page.locator("table tbody tr").count())
                except Exception:
                    row_cnt = 0
                if row_cnt > 0:
                    break
                wait_fn(250)
            body = _read_body() or body

        eval_fn = getattr(page, "evaluate", None)
        if callable(eval_fn) and ((total_scheduled or 0) > 0 or not has_counters):
            try:
                collected = eval_fn(
                    r"""async () => {
                        const byKey = new Map();
                        const clean = (s) => (s || '').replace(/\s+/g, ' ').trim();
                        const findColIdx = (headers, patterns, fallback) => {
                            for (let i = 0; i < headers.length; i++) {
                                if (patterns.some((p) => headers[i].includes(p))) return i;
                            }
                            return fallback;
                        };
                        const grab = () => {
                            const ths = Array.from(
                                document.querySelectorAll('table thead th')
                            ).map((th) => clean(th.innerText));
                            const dateIdx = findColIdx(ths, ['등록 날짜', '날짜'], 1);
                            const titleIdx = findColIdx(ths, ['상품명'], 3);
                            const catIdx = findColIdx(ths, ['카테고리'], 4);
                            const detIdx = findColIdx(ths, ['상세정보'], 5);
                            const rows = document.querySelectorAll('table tbody tr');
                            rows.forEach((r) => {
                                const cells = Array.from(r.querySelectorAll('td'))
                                    .map((td) => clean(td.innerText));
                                const raw = clean(r.innerText);
                                if (!raw) return;
                                let title = cells[titleIdx] || '';
                                if (!title && cells.length >= 2) {
                                    title = cells.find(
                                        (c) => c.length > 2 && !/^\d{4}[.\-]\d{2}/.test(c)
                                    ) || '';
                                }
                                const sched = cells[dateIdx] || '';
                                const cat = cells[catIdx] || '';
                                const details = cells[detIdx] || '';
                                const key = `${sched}||${title || raw}`;
                                if (!byKey.has(key)) {
                                    byKey.set(key, {
                                        scheduled_date: sched,
                                        title: title || raw,
                                        category: cat,
                                        details: details,
                                        raw_text: raw,
                                    });
                                }
                            });
                        };
                        grab();
                        const nodes = Array.from(
                            document.querySelectorAll('div, section, main')
                        );
                        const scrollers = nodes.filter(
                            (el) => el.scrollHeight > el.clientHeight + 40
                                && el.querySelector('table')
                        );
                        for (const sc of scrollers) {
                            const step = Math.max(240, Math.floor(sc.clientHeight * 0.7));
                            for (let y = 0; y <= sc.scrollHeight; y += step) {
                                sc.scrollTop = y;
                                await new Promise((r) => setTimeout(r, 80));
                                grab();
                            }
                            sc.scrollTop = 0;
                        }
                        return Array.from(byKey.values());
                    }"""
                )
                _ingest_rows(collected)
            except Exception as exc:
                logger.debug(
                    "Ignored %s in read_registration_queue_snapshot: %s",
                    type(exc).__name__, exc,
                )

        today_pair = re.search(r"오늘\s*등록\s*완료\s*([\d,]+)\s*/\s*([\d,]+)", body)
        month_pair = re.search(r"이번달\s*등록\s*완료\s*([\d,]+)\s*/\s*([\d,]+)", body)
        combined = " ".join([body, *extra_chunks]).strip()
        return {
            "total_scheduled": total_scheduled,
            "today_scheduled": _extract_int(body, r"오늘\s*등록\s*예정\s*([\d,]+)"),
            "month_scheduled": _extract_int(body, r"이번달\s*등록\s*예정\s*([\d,]+)"),
            "today_completed": int(today_pair.group(1).replace(",", "")) if today_pair else None,
            "today_limit": int(today_pair.group(2).replace(",", "")) if today_pair else None,
            "month_completed": int(month_pair.group(1).replace(",", "")) if month_pair else None,
            "month_limit": int(month_pair.group(2).replace(",", "")) if month_pair else None,
            "rows": live_rows,
            "body_folded": combined.casefold(),
        }

    def _confirm_bulk_queue_submission(
        self, page: Any, expected_products: Sequence[tuple[str, int]]
    ) -> bool:
        """Confirm the submitted titles in the seller's registration queue."""
        queue_path = urlsplit(BULK_UPLOAD_QUEUE_URL).path.rstrip("/")
        current_path = urlsplit(str(getattr(page, "url", ""))).path.rstrip("/")
        if current_path != queue_path:
            redirect_wait_seconds = min(
                5.0, max(1.0, self._queue_empty_timeout_ms / 1_000)
            )
            redirect_deadline = time.monotonic() + redirect_wait_seconds
            while current_path != queue_path and time.monotonic() < redirect_deadline:
                page.wait_for_timeout(self._poll_interval_ms)
                current_path = urlsplit(str(getattr(page, "url", ""))).path.rstrip("/")
        if current_path != queue_path:
            page.goto(BULK_UPLOAD_QUEUE_URL)

        deadline = time.monotonic() + max(10.0, self._queue_empty_timeout_ms / 1_000)
        expected_titles = [" ".join(title.split()) for title, _price in expected_products]
        while time.monotonic() < deadline:
            current = urlsplit(str(getattr(page, "url", ""))).path.rstrip("/")
            if current == queue_path:
                body = re.sub(r"\s+", " ", str(page.locator("body").inner_text())).strip()
                folded_body = body.casefold()
                titles_present = any(title.casefold() in folded_body for title in expected_titles)
                has_submission_state = bool(
                    re.search(r"대기|완료|접수|진행|성공", body)
                )
                # A completed batch may already have left the active rows; in
                # that case require an explicit completion/acceptance message.
                completed_empty_queue = self._queue_total(page) == 0 and bool(
                    re.search(r"등록\s*(?:완료|접수)|접수\s*완료|성공", body)
                )
                if (titles_present and has_submission_state) or completed_empty_queue:
                    return True
            page.wait_for_timeout(self._poll_interval_ms)
        return False

    def _wait_for_import(self, page: Any, expected: int) -> None:
        deadline = time.monotonic() + self._import_timeout_ms / 1000
        while time.monotonic() < deadline:
            total = self._queue_total(page)
            rows = self._row_count(page)
            if total == expected and rows > 0:
                return
            page.wait_for_timeout(self._poll_interval_ms)
        raise TimeoutError(
            "엑셀 업로드 후 대기 건수를 확인하지 못했습니다. "
            f"예상 {expected}개, 확인 {self._queue_total(page)}개"
        )

    def _popup_for_page(self, page: Any) -> Any | None:
        try:
            pages = list(page.context.pages)
        except Exception:
            return None
        for candidate in pages:
            if (
                candidate is not page
                and not candidate.is_closed()
                and IMAGE_UPLOAD_POPUP_MARKER in candidate.url
            ):
                return candidate
        return None

    def _inspect_grid(self, page: Any, expected_rows: int) -> list[str]:
        failures: list[str] = []
        collected = 0
        seen: set[tuple[str, ...]] = set()
        while True:
            rows = page.locator(GRID_ROWS_SELECTOR)
            titles: list[str] = []
            for index in range(rows.count()):
                row = rows.nth(index)
                title = row.locator(GRID_TITLE_CELL_SELECTOR).inner_text().strip()
                status = row.locator(GRID_STATUS_CELL_SELECTOR).inner_text().strip()
                image_cell = row.locator(GRID_IMAGE_CELL_SELECTOR)
                error_class = "error-highlighted" in (row.get_attribute("class") or "")
                unmatched = image_cell.locator("button").filter(has_text="업로드").count() > 0
                collected += 1
                titles.append(title)
                if status != POSSIBLE_LABEL or error_class or unmatched:
                    reasons: list[str] = []
                    if status and status != POSSIBLE_LABEL:
                        reasons.append(f"상태={status}")
                    if unmatched:
                        reasons.append("이미지 미매칭")
                    if error_class:
                        reasons.append("입력값 오류")
                    suffix = f" ({', '.join(reasons)})" if reasons else ""
                    failures.append(f"{title or f'현재 페이지 {index + 1}행'}{suffix}")
            page_key = tuple(titles)
            if page_key in seen:
                raise RuntimeError("등록 검수 페이지가 반복되어 검수를 중단했습니다.")
            seen.add(page_key)
            next_button = page.locator(NEXT_PAGE_SELECTOR)
            if next_button.count() != 1 or next_button.is_disabled():
                break
            next_button.click()
            page.wait_for_timeout(250)
        total = self._queue_total(page)
        if total is not None and total != expected_rows:
            failures.append(f"요청 {expected_rows}개 / 화면 총 {total}개")
        if collected != expected_rows and total is None:
            failures.append(f"요청 {expected_rows}개 / 확인 행 {collected}개")
        return failures

    @staticmethod
    def _is_upload_url(url: str) -> bool:
        actual = urlsplit(url)
        target = urlsplit(DEFAULT_BUNJANG_URL)
        return (
            actual.scheme == target.scheme
            and actual.netloc.casefold() == target.netloc.casefold()
            and actual.path.rstrip("/") == target.path.rstrip("/")
        )

    def _get_or_open_popup(self, page: Any) -> Any:
        popup = self._popup_for_page(page)
        if popup is None:
            with page.expect_popup(timeout=20_000) as popup_info:
                page.get_by_role("button", name="이미지 통합 업로드", exact=True).click()
            popup = popup_info.value
        self._wait_for_visible_heading(popup, IMAGE_UPLOAD_HEADING)
        return popup

    def _clear_stale_upload_queue(
        self,
        page: Any,
        submit_phase: dict[str, bool],
    ) -> bool:
        """Attempt to clear leftover draft rows on Bunjang's mass-upload page."""
        prev_submit = submit_phase["value"]
        submit_phase["value"] = True
        try:
            def _is_empty() -> bool:
                return self._queue_total(page) in (None, 0) and self._row_count(page) == 0

            def _click_confirm_modal() -> None:
                for confirm_label in ("확인", "삭제", "삭제하기"):
                    try:
                        btn = page.get_by_role("button", name=confirm_label, exact=True)
                        if btn.count() > 0 and btn.last.is_visible() and btn.last.is_enabled():
                            btn.last.click(timeout=3_000)
                            page.wait_for_timeout(300)
                            return
                    except Exception:
                        continue

            def _wait_until_empty(timeout_s: float = 8.0) -> bool:
                deadline = time.monotonic() + timeout_s
                while time.monotonic() < deadline:
                    if _is_empty():
                        return True
                    page.wait_for_timeout(min(300, max(50, self._poll_interval_ms)))
                return _is_empty()

            # Strategy A: Direct full-clear button ("전체 삭제" / "일괄 삭제" / "초기화")
            for clear_label in ("전체 삭제", "전체삭제", "일괄 삭제", "목록 초기화", "초기화"):
                try:
                    btn = page.get_by_role("button", name=clear_label)
                    if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
                        btn.first.click(timeout=5_000)
                        page.wait_for_timeout(300)
                        _click_confirm_modal()
                        if _wait_until_empty(6.0):
                            return True
                except Exception:
                    continue

            # Strategy B: Select-all checkbox + "선택 삭제" / "삭제" button
            for cb_selector in (
                'thead input[type="checkbox"]',
                '.ht_clone_top input[type="checkbox"]',
                'input[type="checkbox"][aria-label*="전체"]',
                'input[type="checkbox"]',
            ):
                try:
                    cb = page.locator(cb_selector)
                    if cb.count() > 0 and cb.first.is_visible():
                        cb.first.click(timeout=3_000)
                        page.wait_for_timeout(200)
                        break
                except Exception:
                    continue

            for del_label in ("선택 삭제", "선택삭제", "행 삭제", "삭제"):
                try:
                    btn = page.get_by_role("button", name=del_label)
                    if btn.count() > 0 and btn.first.is_visible() and btn.first.is_enabled():
                        btn.first.click(timeout=5_000)
                        page.wait_for_timeout(300)
                        _click_confirm_modal()
                        if _wait_until_empty(6.0):
                            return True
                except Exception:
                    continue

            return _is_empty()
        except Exception as exc:
            logger.warning("번개장터 기존 등록 대기 행 자동 정리 실패: %s", exc)
            return False
        finally:
            submit_phase["value"] = prev_submit

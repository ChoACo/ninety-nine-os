"""Fail-closed Bunjang bulk publisher over the official seller WebCDP UI."""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.bunjang.exporter import (
    IMAGE_LIMIT_PER_PRODUCT,
    UploadBundle,
    stage_upload_bundle,
)
from nnos.channels.bunjang.selectors import (
    ALL_HIDDEN_STATUS_LABEL,
    BULK_DELETE_PRODUCT_SELECTOR,
    BULK_HIDE_PRODUCT_SELECTOR,
    BULK_UPLOAD_URL,
    BUNJANG_MANAGE_URL,
    BUNJANG_ORDERING_API_ORIGIN,
    BUNJANG_ORDERING_API_PATH,
    BUNJANG_ORDERING_API_SORT,
    BUNJANG_ORDERING_AUTH_HEADER,
    BUNJANG_ORDERING_SOLD_STATUSES,
    BUNJANG_ORDERING_URL,
    DEFAULT_BUNJANG_URL,
    EDIT_MODE_EXIT_LABEL,
    EDIT_MODE_LABEL,
    EXCEL_UPLOAD_INPUT_SELECTOR,
    GRID_IMAGE_CELL_SELECTOR,
    GRID_ROWS_SELECTOR,
    GRID_STATUS_CELL_SELECTOR,
    GRID_TITLE_CELL_SELECTOR,
    HIDDEN_STATUS_FILTER_SELECTOR,
    HIDDEN_STATUS_LABEL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    IMAGE_UPLOAD_CLOSE_LABEL,
    IMAGE_UPLOAD_COMPLETE_LABEL,
    IMAGE_UPLOAD_HEADING,
    IMAGE_UPLOAD_INPUT_SELECTOR,
    IMAGE_UPLOAD_POPUP_MARKER,
    MANAGE_CELLS_SELECTOR,
    MANAGE_HEADERS_SELECTOR,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    MANAGE_PRODUCT_ID_BUTTON_SELECTOR,
    MANAGE_PRODUCT_TABLE_SELECTOR,
    MANAGE_ROW_CHECKBOX_LABEL_SELECTOR,
    MANAGE_ROW_CHECKBOX_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    MASS_UPLOAD_HEADING,
    NEXT_PAGE_SELECTOR,
    POSSIBLE_LABEL,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
    PROSHOP_BULK_SAVE_API_PATH,
    PROSHOP_DELETE_API_METHOD,
    PROSHOP_DELETE_API_PATH,
    PROSHOP_DELETE_BACKDROP_SELECTOR,
    PROSHOP_DELETE_CONFIRM_LABEL,
    PROSHOP_DESCRIPTION_DONE_LABEL,
    PROSHOP_DESCRIPTION_MODAL_HEADING,
    PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR,
    PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
    PROSHOP_HIDDEN_STATE_API_PATH,
    PROSHOP_HIDE_CONFIRM_LABEL,
    PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR,
    PROSHOP_IMAGE_DONE_LABEL,
    PROSHOP_IMAGE_FILE_INPUT_SELECTOR,
    PROSHOP_IMAGE_MODAL_HEADING,
    PROSHOP_MODAL_CLOSE_SELECTOR,
    PROSHOP_PRODUCTS_API_PATH,
    PROSHOP_SAVE_DONE_LABEL,
    PROSHOP_SIZE_DONE_LABEL,
    PROSHOP_SIZE_EDIT_LABEL,
    PROSHOP_SIZE_EMPTY_LABEL,
    PROSHOP_SIZE_LISTBOX_SELECTOR,
    PROSHOP_SIZE_MODAL_HEADING,
    PROSHOP_SIZE_OPTIONS_SELECTOR,
    PROSHOP_SIZE_PICK_DONE_LABEL,
    PROSHOP_SIZE_TRIGGER_SELECTOR,
    PROSHOP_SIZE_UNSUPPORTED_NOTICE,
    PROSHOP_TAG_BUTTON_SELECTOR,
    PROSHOP_TAG_INPUT_SELECTOR,
    PROSHOP_TITLE_SEARCH_INPUT_SELECTOR,
    PROSHOP_TITLE_SEARCH_MAX_ITEMS,
    SAVE_SELECTED_LABEL,
    SUBMIT_LABEL,
    UNHIDDEN_STATUS_LABEL,
    VISIBLE_PRODUCT_HIDE_BUTTON_LABEL,
)
from nnos.config.paths import default_app_root
from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import KST, ChannelListing, Sku, kst_now_iso
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.domain.normalization import (
    fold_latin_diacritics,
    normalize_exact_match_title,
    normalize_product_title,
)
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.web_cdp import CdpPageHandle, WebCDPTransport

IMAGE_BATCH_LIMIT = 500
IMAGE_BATCH_MAX_BYTES = 35 * 1024 * 1024
CDP_FILE_TRANSFER_MAX_BYTES = 50 * 1024 * 1024
MAX_MANAGE_PAGES = 1_000
MAX_PAGE_SAVE_RESTARTS = 3
IMPORT_TIMEOUT_MS = 90_000
IMAGE_UPLOAD_TIMEOUT_MS = 90_000
QUEUE_EMPTY_TIMEOUT_MS = 120_000
IMPORT_POLL_INTERVAL_MS = 200

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BunjangEditItem:
    """One ledger SKU and its already ordered media for a PC Proshop edit batch."""

    listing: ChannelListing
    sku: Sku
    media_paths: tuple[Path, ...] = ()
    update_images: bool = False


@dataclass(frozen=True, slots=True)
class _PreparedBunjangEdit:
    item: BunjangEditItem
    remote_id: str
    title: str
    price_krw: int
    description: str
    tags: tuple[str, ...]
    image_paths: tuple[Path, ...]
    update_images: bool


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


class BunjangAdapter(ChannelAdapter[WebCDPTransport]):
    """Official bulk-upload adapter; uncertain submit results are quarantined, never retried."""

    def __init__(
        self,
        *,
        transport: WebCDPTransport,
        account_id: str = "default",
        output_root: str | Path | None = None,
        media_by_sku: Mapping[str, Sequence[Any]] | None = None,
        template_path: str | Path | None = None,
        verify_timeout_ms: float = 30_000,
        poll_interval_ms: float = 200,
        import_timeout_ms: float = IMPORT_TIMEOUT_MS,
        image_upload_timeout_ms: float = IMAGE_UPLOAD_TIMEOUT_MS,
        queue_empty_timeout_ms: float = QUEUE_EMPTY_TIMEOUT_MS,
    ) -> None:
        super().__init__(
            channel_code=ChannelCode.BUNJANG,
            account_id=account_id,
            transport=transport,
        )
        self._output_root = (
            Path(output_root)
            if output_root is not None
            else default_app_root() / "bunjang" / "prepared"
        )
        self._media_by_sku = media_by_sku or {}
        self._template_path = Path(template_path) if template_path else None
        self._verify_timeout_ms = max(100.0, float(verify_timeout_ms))
        self._poll_interval_ms = max(10.0, float(poll_interval_ms))
        self._import_timeout_ms = max(100.0, float(import_timeout_ms))
        self._image_upload_timeout_ms = max(100.0, float(image_upload_timeout_ms))
        self._queue_empty_timeout_ms = max(100.0, float(queue_empty_timeout_ms))
        self._last_sync_sold_stats: dict[str, int] = {
            "scanned_pages": 0,
            "scanned_rows": 0,
        }

    @property
    def last_sync_sold_stats(self) -> dict[str, int]:
        """Return row/page counts from the most recent complete sold scan."""
        return dict(self._last_sync_sold_stats)

    @staticmethod
    def _raw_page(handle: CdpPageHandle) -> Any:
        raw = getattr(handle, "raw_page", handle)
        if not hasattr(raw, "locator") or not hasattr(raw, "get_by_role"):
            raise TypeError("CDP 페이지가 검증된 Playwright locator API를 제공하지 않습니다.")
        return raw

    def _acquire_page(self) -> Any:
        handle = self.transport.acquire_primary_page()
        page = self._raw_page(handle)
        if hasattr(page, "set_default_timeout"):
            page.set_default_timeout(20_000)
        return page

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
    def _is_upload_url(url: str) -> bool:
        actual = urlsplit(url)
        target = urlsplit(DEFAULT_BUNJANG_URL)
        return (
            actual.scheme == target.scheme
            and actual.netloc.casefold() == target.netloc.casefold()
            and actual.path.rstrip("/") == target.path.rstrip("/")
        )

    @staticmethod
    def _validate_staged_excel(bundle: UploadBundle) -> None:
        """Fail before browser upload unless rows and AH image names match exactly."""
        from openpyxl import load_workbook  # type: ignore[import-untyped]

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
    def _has_heading(page: Any, heading: str) -> bool:
        locator = page.get_by_role("heading", name=heading, exact=True)
        return bool(locator.count() == 1)

    @staticmethod
    def _wait_for_visible_heading(page: Any, heading: str, *, timeout_ms: int = 20_000) -> None:
        locator = page.get_by_role("heading", name=heading, exact=True)
        wait_for = getattr(locator, "wait_for", None)
        if callable(wait_for):
            wait_for(state="visible", timeout=timeout_ms)
        elif locator.count() != 1:
            raise RuntimeError(f"공식 화면 제목을 확인하지 못했습니다: {heading}")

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

    def _page_url(self, page: Any | None) -> str:
        try:
            if page is not None:
                return str(page.url)
            return str(getattr(self.transport, "target_url", DEFAULT_BUNJANG_URL))
        except Exception:
            return DEFAULT_BUNJANG_URL

    def health_check(self) -> TransportHealth:
        base = self.transport.check_transport()
        if not base.connected:
            return base
        try:
            with self.transport.acquire_session("bunjang_health_check"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                if not self._is_upload_url(page.url):
                    page.goto(DEFAULT_BUNJANG_URL)
                ready = self._has_heading(page, MASS_UPLOAD_HEADING)
                return TransportHealth(
                    kind=TransportKind.WEB_CDP,
                    transport_id=self.transport.transport_id,
                    connected=True,
                    target_ready=ready,
                    endpoint=base.endpoint,
                    detail=(
                        "번개장터 상품 일괄등록 화면 확인"
                        if ready
                        else "검증된 상품 일괄등록 화면이 아닙니다."
                    ),
                    metadata={**base.metadata, "account_id": self.account_id},
                )
        except Exception as exc:
            return TransportHealth(
                kind=TransportKind.WEB_CDP,
                transport_id=self.transport.transport_id,
                connected=True,
                target_ready=False,
                endpoint=base.endpoint,
                detail=f"번개장터 판매자 화면 확인 실패: {exc}",
                metadata={**base.metadata, "account_id": self.account_id},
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

    def _get_or_open_popup(self, page: Any) -> Any:
        popup = self._popup_for_page(page)
        if popup is None:
            with page.expect_popup(timeout=20_000) as popup_info:
                page.get_by_role("button", name="이미지 통합 업로드", exact=True).click()
            popup = popup_info.value
        self._wait_for_visible_heading(popup, IMAGE_UPLOAD_HEADING)
        return popup

    def _upload_images(
        self,
        page: Any,
        bundle: UploadBundle,
        *,
        dialog_handler: Any | None = None,
    ) -> None:
        chunks = image_chunks(bundle.image_paths)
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
            if dialog_handler is not None and hasattr(popup, "on"):
                popup.on("dialog", dialog_handler)
            popup.locator(IMAGE_UPLOAD_INPUT_SELECTOR).set_input_files(
                [str(path) for path in chunk]
            )
            deadline = time.monotonic() + self._image_upload_timeout_ms / 1000
            completed = False
            close_button = popup.get_by_role("button", name=IMAGE_UPLOAD_CLOSE_LABEL, exact=True)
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
                    failures.append(title or f"현재 페이지 {index + 1}행")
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

    def publish(
        self,
        request: PublishRequest,
        *,
        dry_run: bool = False,
        submit: bool = True,
    ) -> PublishOutcome:
        return self.publish_batch((request,), dry_run=dry_run, submit=submit)[0]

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
        bundle = stage_upload_bundle(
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
                page = self._acquire_page()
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
                    raise RuntimeError(
                        f"기존 등록 대기 행이 남아 있어 차단했습니다 (총={total!r}, 행={rows})."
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
                if not self._wait_for_empty_queue(page):
                    raise TimeoutError("제출 후 대기 행 0개를 확인하지 못했습니다.")
                for candidate in list(page.context.pages):
                    if (
                        candidate is not page
                        and not candidate.is_closed()
                        and IMAGE_UPLOAD_POPUP_MARKER in candidate.url
                    ):
                        candidate.close()
                published_at = kst_now_iso()
                remote_ids: tuple[str, ...] | None = None
                if effective_submit:
                    # Product IDs are read only after the bulk queue has been
                    # submitted and confirmed empty. This intentionally fails
                    # closed if a pre-existing identical listing makes matching
                    # ambiguous; never leave the upload screen before submit.
                    expected_products = self._expected_workbook_products(
                        bundle.excel_path, len(requests)
                    )
                    reconcile_deadline = time.monotonic() + 30.0
                    while True:
                        after_managed = self._managed_product_rows(
                            page, wait_for_rows=True, max_rows=len(requests)
                        )
                        if after_managed is None:
                            raise RuntimeError(
                                "번개장터 등록 결과의 상품번호를 확인하지 못했습니다."
                            )
                        try:
                            remote_ids = self._match_new_product_ids(
                                expected_products,
                                (),
                                after_managed,
                            )
                            break
                        except RuntimeError as exc:
                            # The seller may expose a registered row just after
                            # its queue empties. Retry only missing newest-prefix
                            # candidates; ambiguity remains fail-closed.
                            if (
                                "후보 []" not in str(exc)
                                or time.monotonic() >= reconcile_deadline
                            ):
                                raise
                            page.wait_for_timeout(500)
                if remote_ids is None:
                    raise RuntimeError(
                        "번개장터 등록은 제출됐지만 상품번호를 확인하지 못했습니다."
                    )
                return tuple(
                    PublishOutcome.verified_active(
                        remote_listing_id=remote_id,
                        remote_url=f"https://m.bunjang.co.kr/products/{remote_id}",
                        published_at=published_at,
                        channel_payload={
                            "batch_id": bundle.batch_id,
                            "excel_path": str(bundle.excel_path),
                            "preview_path": str(preview_path),
                            "remote_listing_id": remote_id,
                        },
                    )
                    for remote_id in remote_ids
                )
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

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        if (
            isinstance(new_price_krw, bool)
            or not isinstance(new_price_krw, int)
            or new_price_krw < 0
        ):
            raise ValueError("new_price_krw must be a non-negative integer KRW amount")
        remote_id = listing.remote_listing_id
        if not remote_id:
            return MutationOutcome.quarantine_reconcile(
                error_detail="번개장터 원격 상품번호가 없어 가격을 변경하지 않았습니다.",
            )
        attempted = False
        try:
            with self.transport.acquire_session("bunjang_update_price_proshop"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                columns = self._open_proshop_edit_mode(page, ALL_HIDDEN_STATUS_LABEL)
                if columns is None:
                    raise RuntimeError("숨김상태 전체 프로상점 목록이 비어 있습니다.")

                previous_signature: tuple[str, ...] | None = None
                found_hidden_state: str | None = None
                for page_number in range(MAX_MANAGE_PAGES):
                    counter = self._manage_page_counter(page)
                    if counter is None:
                        raise RuntimeError("편집모드 페이지 범위를 확인하지 못했습니다.")
                    self._wait_for_manage_page_rows(page, counter)
                    total, _start, end, counter_text = counter
                    rows = page.locator(MANAGE_ROWS_SELECTOR)
                    page_ids = tuple(
                        self._manage_row_id(rows.nth(index), columns)
                        for index in range(rows.count())
                    )
                    if not page_ids or page_ids == previous_signature:
                        raise RuntimeError("편집모드 페이지가 반복되어 PID 탐색을 중단했습니다.")
                    previous_signature = page_ids
                    if remote_id in page_ids:
                        row = self._find_manage_row(page, remote_id, columns)
                        if row is None:
                            raise RuntimeError(f"상품번호 {remote_id} 행을 찾지 못했습니다.")
                        found_hidden_state = self._row_hidden_action(row, columns)
                        price_input = row.locator(MANAGE_PRICE_INPUT_SELECTOR)
                        if (
                            price_input.count() != 1
                            or price_input.get_attribute("readonly") is not None
                        ):
                            raise RuntimeError(
                                "편집 가능한 대상 행 가격 입력란을 확인하지 못했습니다."
                            )
                        price_input.fill(str(new_price_krw))
                        if (
                            str(price_input.input_value()).replace(",", "")
                            != str(new_price_krw)
                        ):
                            raise RuntimeError("대상 행 가격 입력값 검증에 실패했습니다.")

                        self._select_only_state_rows(page, columns, {remote_id})
                        attempted = True
                        self._save_proshop_price(page, remote_id, new_price_krw)

                        # Re-open the authoritative all-status/all-date list and confirm
                        # the server-rendered price without depending on a page-1 row.
                        verified_columns = self._open_proshop_edit_mode(
                            page, ALL_HIDDEN_STATUS_LABEL
                        )
                        if verified_columns is None:
                            raise RuntimeError("가격 저장 후 전체 프로상점 목록을 열지 못했습니다.")
                        verified_row = self._find_pid_by_scanning_pages(
                            page, verified_columns, remote_id
                        )
                        if verified_row is None:
                            raise RuntimeError("저장 후 대상 상품 행을 다시 확인하지 못했습니다.")
                        saved_price = self._row_input_value(
                            verified_row, MANAGE_PRICE_INPUT_SELECTOR
                        )
                        if self._parse_krw(saved_price) != new_price_krw:
                            raise RuntimeError(
                                f"저장 가격 불일치: 요청 {new_price_krw}원 / 화면 {saved_price!r}"
                            )
                        if (
                            self._row_hidden_action(verified_row, verified_columns)
                            != found_hidden_state
                        ):
                            raise RuntimeError("가격 수정 중 상품 숨김 상태가 변경되었습니다.")
                        return MutationOutcome.verified_ok(
                            remote_listing_id=remote_id,
                            updated_price_krw=new_price_krw,
                            detail=(
                                "번개장터 전체 프로상점 편집모드에서 PATCH 응답과 "
                                "저장 가격/숨김 상태를 확인했습니다."
                            ),
                            metadata={"hidden_action": found_hidden_state, "api_verified": True},
                        )
                    if end >= total:
                        break
                    self._advance_manage_page(page, counter_text)
                    if page_number == MAX_MANAGE_PAGES - 1:
                        raise RuntimeError("가격 수정 PID 탐색이 페이지 안전 한도에 도달했습니다.")
                raise RuntimeError(f"전체 프로상점에서 상품번호 {remote_id} 행을 찾지 못했습니다.")
        except Exception as exc:
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=remote_id,
                error_detail=(f"번개장터 가격 변경 {'후' if attempted else '전'} 검증 실패: {exc}"),
                forensic_bundle=self._mutation_forensics("bunjang_update_price_failed"),
                metadata={"requested_price_krw": new_price_krw},
            )

    def update_listing_full(
        self,
        listing: ChannelListing,
        sku: Sku,
        media_paths: Sequence[str | Path],
        *,
        update_images: bool = True,
    ) -> MutationOutcome:
        """Keep the legacy single-item API on the verified page-save workflow."""
        item = BunjangEditItem(
            listing=listing,
            sku=sku,
            media_paths=tuple(Path(path) for path in media_paths),
            update_images=update_images,
        )
        return self.update_listings_in_proshop_edit_mode((item,)).get(
            sku.sku_id,
            MutationOutcome.quarantine_reconcile(
                remote_listing_id=listing.remote_listing_id,
                error_detail="번개장터 편집 결과를 SKU와 연결하지 못했습니다.",
            ),
        )

    def update_listings_in_proshop_edit_mode(
        self,
        items: Sequence[BunjangEditItem],
        *,
        page_saved_callback: Callable[
            [Sequence[BunjangEditItem], Mapping[str, MutationOutcome]],
            Mapping[str, MutationOutcome] | None,
        ]
        | None = None,
    ) -> dict[str, MutationOutcome]:
        """Edit exact PID rows in PC Proshop and save each affected page once.

        The status column is read only for a before/after invariant. This method
        never clicks either row-level ``상품숨김`` or ``숨김해제`` controls.
        """
        if not items:
            return {}
        outcomes: dict[str, MutationOutcome] = {}
        prepared_by_pid: dict[str, _PreparedBunjangEdit] = {}
        for item in items:
            sku_id = item.sku.sku_id
            remote_id = item.listing.remote_listing_id
            if not remote_id or not remote_id.isdigit():
                outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                    remote_listing_id=remote_id,
                    error_detail="번개장터 원격 상품번호가 없어 전체 수정을 진행하지 않았습니다.",
                )
                continue
            if sku_id != item.listing.sku_id:
                outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                    remote_listing_id=remote_id,
                    error_detail="상품 원장 SKU와 번개장터 등록 SKU가 일치하지 않습니다.",
                )
                continue
            if remote_id in prepared_by_pid:
                outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                    remote_listing_id=remote_id,
                    error_detail="한 번개장터 페이지 배치에 중복 PID가 있습니다.",
                )
                continue
            title = fold_latin_diacritics(
                normalize_product_title(item.sku.title, max_length=40)
            )
            description = fold_latin_diacritics(str(item.sku.description))
            price = item.sku.base_list_price_krw
            feature_values = item.sku.attributes.get("features", ())
            hashtag_values = item.sku.attributes.get("hashtags", ())
            features = (
                fold_latin_diacritics(feature_values)
                if isinstance(feature_values, str)
                else tuple(
                    fold_latin_diacritics(str(feature))
                    for feature in feature_values or ()
                )
            )
            hashtags = (
                fold_latin_diacritics(hashtag_values)
                if isinstance(hashtag_values, str)
                else tuple(
                    fold_latin_diacritics(str(tag)) for tag in hashtag_values or ()
                )
            )
            tags = tuple(
                fold_latin_diacritics(tag)
                for tag in build_bunjang_hashtags(
                    brand=fold_latin_diacritics(item.sku.brand),
                    category=item.sku.category,
                    title=title,
                    material=fold_latin_diacritics(item.sku.material),
                    features=features,
                    gender_target=item.sku.gender_target,
                    hashtags=hashtags,
                )[:5]
            )
            image_paths = tuple(Path(path) for path in item.media_paths)
            if item.update_images and not image_paths:
                outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                    remote_listing_id=remote_id,
                    error_detail="사진 수정이 요청됐지만 업로드할 원장 사진이 없습니다.",
                )
                continue
            if item.update_images and image_paths:
                if len(image_paths) > IMAGE_LIMIT_PER_PRODUCT:
                    outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                        remote_listing_id=remote_id,
                        error_detail=(
                            f"번개장터 상품 사진은 최대 {IMAGE_LIMIT_PER_PRODUCT}장까지 "
                            "수정할 수 있습니다."
                        ),
                    )
                    continue
                missing = [path for path in image_paths if not path.is_file()]
                if missing:
                    outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                        remote_listing_id=remote_id,
                        error_detail=f"업로드할 상품 사진을 찾을 수 없습니다: {missing[0]}",
                    )
                    continue
                unsupported = [
                    path
                    for path in image_paths
                    if path.suffix.casefold() not in {".jpg", ".jpeg", ".png", ".gif"}
                ]
                if unsupported:
                    outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                        remote_listing_id=remote_id,
                        error_detail=(
                            "번개장터 수정 화면에서 지원되지 않는 사진 형식입니다: "
                            f"{unsupported[0]}"
                        ),
                    )
                    continue
            if (
                len(title) < 2
                or price < 500
                or not 10 <= len(description.strip()) <= 2_500
                or len(tags) > 5
                or any(not tag or len(tag) > 9 for tag in tags)
            ):
                outcomes[sku_id] = MutationOutcome.quarantine_reconcile(
                    remote_listing_id=remote_id,
                    error_detail=(
                        "번개장터 상품명·가격·설명·태그 원장 값이 편집모드 입력 기준에 "
                        "맞지 않습니다."
                    ),
                )
                continue
            prepared_by_pid[remote_id] = _PreparedBunjangEdit(
                item=item,
                remote_id=remote_id,
                title=title,
                price_krw=price,
                description=description,
                tags=tags,
                image_paths=image_paths,
                update_images=bool(item.update_images),
            )

        # Never partition edits by ledger visibility hints: the remote page's
        # "전체" result is authoritative for both hidden and visible products.
        pending_by_pass = {"all": dict(prepared_by_pid)}
        if not pending_by_pass["all"]:
            return outcomes

        page: Any | None = None
        try:
            with self.transport.acquire_session("bunjang_update_proshop_edit_mode"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                pass_specs = (("all", ALL_HIDDEN_STATUS_LABEL),)
                for pass_name, status_label in pass_specs:
                    pending = pending_by_pass[pass_name]
                    if not pending:
                        continue
                    page_save_attempted = False
                    try:
                        # Select the actual all-status option exactly once. It
                        # exposes hidden and visible products in one PID scan.
                        columns = self._open_proshop_edit_mode(page, status_label)
                        if columns is None:
                            continue

                        previous_signature: tuple[str, ...] | None = None
                        title_search_pids: dict[str, set[str]] = {}
                        if len(pending) <= PROSHOP_TITLE_SEARCH_MAX_ITEMS:
                            for remote_id, prepared in pending.items():
                                remote_title = str(
                                    prepared.item.sku.attributes.get(
                                        "bunjang_remote_title", ""
                                    )
                                ).strip()
                                if remote_title:
                                    title_search_pids.setdefault(
                                        remote_title, set()
                                    ).add(remote_id)
                            for remote_id, prepared in pending.items():
                                current_title = prepared.title.strip()
                                if current_title:
                                    title_search_pids.setdefault(
                                        current_title, set()
                                    ).add(remote_id)
                        title_searches = list(title_search_pids)
                        title_search_index = 0
                        title_search_active = bool(title_searches)
                        pagination_steps = 0
                        page_save_restarts = 0
                        if len(pending) > PROSHOP_TITLE_SEARCH_MAX_ITEMS:
                            self._clear_manage_product_title_search(page)
                        max_scan_iterations = (
                            MAX_MANAGE_PAGES * (MAX_PAGE_SAVE_RESTARTS + 1)
                            + len(title_searches)
                            + 1
                        )
                        for _iteration in range(max_scan_iterations):
                            used_title_search = False
                            search_title: str | None = None
                            if title_search_active:
                                if title_search_index >= len(title_searches):
                                    self._clear_manage_product_title_search(page)
                                    title_search_active = False
                                    previous_signature = None
                                    continue
                                search_title = title_searches[title_search_index]
                                title_search_index += 1
                                has_small_result = self._search_manage_product_title(
                                    page, search_title
                                )
                                visible_ids: list[str] = []
                                if has_small_result:
                                    search_counter = self._manage_page_counter(page)
                                    if search_counter is None:
                                        raise RuntimeError(
                                            "제목 검색 후 페이지 범위를 읽지 못했습니다."
                                        )
                                    self._wait_for_manage_page_rows(page, search_counter)
                                    rows = page.locator(MANAGE_ROWS_SELECTOR)
                                    visible_ids = [
                                        self._manage_row_id(rows.nth(index), columns)
                                        for index in range(rows.count())
                                    ]
                                expected_title_pids = title_search_pids[
                                    search_title
                                ].intersection(pending)
                                if (
                                    not has_small_result
                                    or not expected_title_pids.issubset(visible_ids)
                                ):
                                    self._clear_manage_product_title_search(page)
                                    title_search_active = (
                                        title_search_index < len(title_searches)
                                    )
                                    previous_signature = None
                                    continue
                                used_title_search = True

                            counter = self._manage_page_counter(page)
                            if counter is None:
                                raise RuntimeError(
                                    "편집모드의 총 상품 수/현재 페이지 범위를 확인하지 못했습니다."
                                )
                            self._wait_for_manage_page_rows(page, counter)
                            total, _start, end, counter_text = counter
                            rows = page.locator(MANAGE_ROWS_SELECTOR)
                            visible_ids = [
                                self._manage_row_id(rows.nth(index), columns)
                                for index in range(rows.count())
                            ]
                            page_signature = tuple(visible_ids)
                            if not page_signature or page_signature == previous_signature:
                                raise RuntimeError(
                                    "편집모드 페이지가 반복되어 PID 탐색을 중단했습니다."
                                )
                            previous_signature = page_signature
                            page_items = [
                                pending[remote_id]
                                for remote_id in visible_ids
                                if remote_id in pending
                            ]
                            if page_items:
                                observed_hidden = {
                                    prepared.remote_id: self._row_hidden_action(
                                        self._find_manage_row(
                                            page, prepared.remote_id, columns
                                        ),
                                        columns,
                                    )
                                    for prepared in page_items
                                }
                                before_hidden = {
                                    prepared.remote_id: observed_hidden[prepared.remote_id]
                                    for prepared in page_items
                                }
                                changed_page_items: list[_PreparedBunjangEdit] = []
                                verified_page_items: list[_PreparedBunjangEdit] = []
                                failed_by_pid: dict[str, str] = {}
                                for prepared in page_items:
                                    try:
                                        row = self._find_manage_row(
                                            page, prepared.remote_id, columns
                                        )
                                        if row is None:
                                            raise RuntimeError(
                                                f"현재 페이지의 PID {prepared.remote_id} 행을 "
                                                "다시 찾지 못했습니다."
                                            )
                                        if self._edit_proshop_row(
                                            page, row, columns, prepared
                                        ):
                                            changed_page_items.append(prepared)
                                        verified_page_items.append(prepared)
                                    except Exception as row_exc:
                                        self._recover_after_proshop_row_failure(page)
                                        outcomes[prepared.item.sku.sku_id] = (
                                            MutationOutcome.quarantine_reconcile(
                                                remote_listing_id=prepared.remote_id,
                                                error_detail=(
                                                    "번개장터 프로상점 행 수정 실패 "
                                                    f"(PID {prepared.remote_id}): {row_exc}"
                                                ),
                                                forensic_bundle=self._mutation_forensics(
                                                    "bunjang_proshop_edit_row_failed"
                                                ),
                                                metadata={"save_attempted": False},
                                            )
                                        )
                                        pending.pop(prepared.remote_id, None)
                                self._select_only_edit_rows(
                                    page, columns, changed_page_items
                                )
                                try:
                                    if changed_page_items:
                                        page_save_attempted = True
                                        self._save_proshop_edit_page(
                                            page, changed_page_items
                                        )
                                        if used_title_search and search_title is not None:
                                            changed_titles = {
                                                prepared.title
                                                for prepared in changed_page_items
                                                if prepared.title != search_title
                                            }
                                            if changed_titles:
                                                page_titles = {
                                                    prepared.title
                                                    for prepared in verified_page_items
                                                }
                                                if len(changed_titles) == 1 and (
                                                    page_titles == changed_titles
                                                ):
                                                    updated_title = next(
                                                        iter(changed_titles)
                                                    )
                                                    if not self._search_manage_product_title(
                                                        page, updated_title
                                                    ):
                                                        self._clear_manage_product_title_search(
                                                            page
                                                        )
                                                else:
                                                    self._clear_manage_product_title_search(
                                                        page
                                                    )
                                        (
                                            verified_page_items,
                                            failed_by_pid,
                                        ) = self._verify_proshop_page(
                                            page,
                                            columns,
                                            verified_page_items,
                                            before_hidden,
                                        )
                                    else:
                                        self._verify_proshop_inline_rows(
                                            page,
                                            columns,
                                            verified_page_items,
                                            before_hidden,
                                        )
                                except Exception as save_exc:
                                    if not changed_page_items:
                                        raise
                                    page_save_restarts += 1
                                    self._dismiss_proshop_save_confirmation(page)
                                    failed_pids = ", ".join(
                                        prepared.remote_id
                                        for prepared in verified_page_items
                                    )
                                    error = (
                                        "번개장터 프로상점 페이지 일괄 저장 실패 "
                                        f"(PID {failed_pids}): "
                                        f"{save_exc}"
                                    )
                                    for failed in verified_page_items:
                                        outcomes[failed.item.sku.sku_id] = (
                                            MutationOutcome.quarantine_reconcile(
                                                remote_listing_id=failed.remote_id,
                                                error_detail=error,
                                                forensic_bundle=self._mutation_forensics(
                                                    "bunjang_proshop_page_save_failed"
                                                ),
                                                metadata={
                                                    "save_attempted": page_save_attempted
                                                },
                                            )
                                        )
                                        pending.pop(failed.remote_id, None)
                                    if page_save_restarts > MAX_PAGE_SAVE_RESTARTS:
                                        raise RuntimeError(
                                            "프로상점 페이지 저장 복구 재시도 한도 초과 "
                                            f"(마지막 원인: {save_exc})"
                                        ) from save_exc
                                    if not pending:
                                        page_save_attempted = False
                                        break
                                    page.goto(BUNJANG_MANAGE_URL)
                                    columns = self._open_proshop_edit_mode(
                                        page, status_label
                                    )
                                    if columns is None:
                                        raise RuntimeError(
                                            "페이지 저장 실패 후 목록 복구 결과가 비어 있습니다."
                                        ) from save_exc
                                    previous_signature = None
                                    title_search_pids = {}
                                    title_searches = []
                                    title_search_index = 0
                                    title_search_active = False
                                    pagination_steps = 0
                                    page_save_attempted = False
                                    continue
                                changed_remote_ids = {
                                    prepared.remote_id
                                    for prepared in changed_page_items
                                }
                                for failed_pid, detail in failed_by_pid.items():
                                    failed_prepared = pending.get(failed_pid)
                                    if failed_prepared is None:
                                        continue
                                    outcomes[failed_prepared.item.sku.sku_id] = (
                                        MutationOutcome.quarantine_reconcile(
                                            remote_listing_id=failed_prepared.remote_id,
                                            error_detail=detail,
                                            forensic_bundle=self._mutation_forensics(
                                                "bunjang_proshop_page_verify_failed"
                                            ),
                                            metadata={"save_attempted": page_save_attempted},
                                        )
                                    )
                                    pending.pop(failed_pid, None)
                                page_outcomes = {
                                    prepared.item.sku.sku_id: MutationOutcome.verified_ok(
                                        remote_listing_id=prepared.remote_id,
                                        updated_price_krw=prepared.price_krw,
                                        detail=(
                                            "PC 프로상점 편집모드 페이지 저장 및 숨김 상태 유지를 "
                                            "확인했습니다."
                                            if prepared.remote_id in changed_remote_ids
                                            else "PC 프로상점 원격 값이 이미 일치하고 숨김 상태가 "
                                            "유지됨을 확인했습니다."
                                        ),
                                        metadata={
                                            "updated_images": prepared.update_images,
                                            "updated_tag_count": len(prepared.tags),
                                            "page_range": counter_text,
                                            "hidden_action": before_hidden[
                                                prepared.remote_id
                                            ],
                                            "actual_hidden": (
                                                before_hidden[prepared.remote_id]
                                                == "hidden"
                                            ),
                                            "no_op": prepared.remote_id
                                            not in changed_remote_ids,
                                        },
                                    )
                                    for prepared in verified_page_items
                                }
                                if page_saved_callback is not None:
                                    callback_result = page_saved_callback(
                                        tuple(
                                            prepared.item
                                            for prepared in verified_page_items
                                        ),
                                        page_outcomes,
                                    )
                                    if callback_result is not None:
                                        page_outcomes = dict(callback_result)
                                outcomes.update(page_outcomes)
                                for prepared in verified_page_items:
                                    pending.pop(prepared.remote_id, None)
                                if not pending:
                                    page_save_attempted = False
                                    break
                                if changed_page_items:
                                    columns = self._ensure_proshop_edit_mode(page)
                                page_save_attempted = False

                            if not pending:
                                break
                            if used_title_search:
                                continue
                            if end >= total:
                                break
                            self._advance_manage_page(page, counter_text)
                            pagination_steps += 1
                            if pagination_steps >= MAX_MANAGE_PAGES:
                                raise RuntimeError(
                                    "편집모드 페이지 순회 안전 한도에 도달했습니다."
                                )
                    except Exception as exc:
                        if page is not None:
                            self._dismiss_proshop_save_confirmation(page)
                            try:
                                page.goto(BUNJANG_MANAGE_URL)
                            except Exception:
                                pass
                        attempted_text = "저장 후" if page_save_attempted else "저장 전"
                        error = (
                            f"번개장터 '{status_label}' 프로상점 페이지 일괄 수정 "
                            f"{attempted_text} 검증 실패 (현재 URL={self._page_url(page)}): {exc}"
                        )
                        for prepared in pending.values():
                            existing = outcomes.get(prepared.item.sku.sku_id)
                            if not (existing and existing.succeeded and existing.verified):
                                outcomes[prepared.item.sku.sku_id] = (
                                    MutationOutcome.quarantine_reconcile(
                                        remote_listing_id=prepared.remote_id,
                                        error_detail=error,
                                        forensic_bundle=self._mutation_forensics(
                                            "bunjang_proshop_edit_mode_failed"
                                        ),
                                        metadata={"save_attempted": page_save_attempted},
                                    )
                                )
                        pending.clear()
                for pending in pending_by_pass.values():
                    for prepared in pending.values():
                        outcomes[prepared.item.sku.sku_id] = (
                            MutationOutcome.quarantine_reconcile(
                                remote_listing_id=prepared.remote_id,
                                error_detail=(
                                    "숨김상태 전체 프로상점 목록에서 PID를 찾지 못했습니다."
                                ),
                                forensic_bundle=self._mutation_forensics(
                                    "bunjang_proshop_pid_not_found"
                                ),
                            )
                        )
                    pending.clear()
        except Exception as exc:
            if page is not None:
                self._dismiss_proshop_save_confirmation(page)
                # Navigation is a GET and discards only unsaved browser-local edits.
                # It never invokes the final 저장완료 action.
                try:
                    page.goto(BUNJANG_MANAGE_URL)
                except Exception:
                    pass
            error = (
                "번개장터 프로상점 연결 실패 "
                f"(현재 URL={self._page_url(page)}): {exc}"
            )
            for pending in pending_by_pass.values():
                for prepared in pending.values():
                    existing = outcomes.get(prepared.item.sku.sku_id)
                    if not (existing and existing.succeeded and existing.verified):
                        outcomes[prepared.item.sku.sku_id] = (
                            MutationOutcome.quarantine_reconcile(
                                remote_listing_id=prepared.remote_id,
                                error_detail=error,
                                forensic_bundle=self._mutation_forensics(
                                    "bunjang_proshop_edit_mode_failed"
                                ),
                            )
                        )
                pending.clear()
        return outcomes

    def _open_proshop_edit_mode(
        self, page: Any, status_label: str
    ) -> dict[str, int] | None:
        """Open a filtered manage list in edit mode and verify its columns."""
        page.goto(BUNJANG_MANAGE_URL)
        self._wait_for_hidden_status_filter(page)
        date_range_all = page.locator(PROSHOP_ALL_DATE_RANGE_SELECTOR)
        if date_range_all.count() != 1:
            raise RuntimeError("프로상점 조회기간 전체 옵션을 확인하지 못했습니다.")
        date_range_all.click()
        if not self._select_manage_hidden_filter(page, status_label):
            return None
        edit_button = page.get_by_role("button", name=EDIT_MODE_LABEL, exact=True)
        exit_button = page.get_by_role("button", name=EDIT_MODE_EXIT_LABEL, exact=True)
        if edit_button.count() == 1:
            edit_button.click()
        elif exit_button.count() != 1:
            raise RuntimeError("편집모드 진입 상태를 확인하지 못했습니다.")
        self._wait_for_visible_heading(page, "상품 등록/조회/수정")
        self._wait_for_edit_mode(page)
        return self._manage_edit_columns(page)

    def _save_proshop_price(self, page: Any, remote_id: str, price_krw: int) -> None:
        """Save one price through the same explicit confirmation and bulk PATCH API."""
        save_button = page.get_by_role("button", name=SAVE_SELECTED_LABEL, exact=True)
        if save_button.count() != 1 or not save_button.is_enabled():
            raise RuntimeError("선택한 상품 저장하기 버튼을 사용할 수 없습니다.")
        save_button.click()
        save_done = page.get_by_role("button", name=PROSHOP_SAVE_DONE_LABEL, exact=True)
        if save_done.count() != 1 or not save_done.is_enabled():
            self._dismiss_proshop_save_confirmation(page)
            raise RuntimeError("저장 확인 모달의 저장완료 버튼을 확인하지 못했습니다.")
        body = re.sub(r"\s+", " ", str(page.locator("body").inner_text())).strip()
        if "선택하신 상품 1개의 수정/편집내용을 저장하시겠습니까?" not in body:
            self._dismiss_proshop_save_confirmation(page)
            raise RuntimeError("대상 단건과 일치하는 저장 확인 모달을 확인하지 못했습니다.")
        expect_response = getattr(page, "expect_response", None)
        if not callable(expect_response):
            raise RuntimeError("상품 일괄 저장 PATCH 응답을 검증할 수 없습니다.")
        with expect_response(self._is_proshop_bulk_save_response, timeout=90_000) as response_info:
            save_done.click()
        response = response_info.value
        if not bool(getattr(response, "ok", False)):
            raise RuntimeError(
                "상품 일괄 저장 요청이 성공 응답을 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )
        request = getattr(response, "request", None)
        if request is None:
            raise RuntimeError("가격 저장 PATCH 응답에서 요청 객체를 확인하지 못했습니다.")
        try:
            payload = request.post_data_json
        except Exception as exc:
            raise RuntimeError(f"가격 저장 PATCH payload를 읽지 못했습니다: {exc}") from exc
        records = payload if isinstance(payload, list) else [payload]
        record = next(
            (
                item
                for item in records
                if isinstance(item, Mapping) and str(item.get("pid")) == remote_id
            ),
            None,
        )
        if record is None or "price" not in record:
            raise RuntimeError(
                f"저장 PATCH payload에서 PID {remote_id} 가격을 확인하지 못했습니다."
            )
        if self._parse_krw(str(record["price"])) != price_krw:
            raise RuntimeError(
                f"저장 PATCH payload 가격 불일치: 요청 {price_krw}원 / "
                f"응답 요청값 {record['price']!r}"
            )
        wait_for = getattr(save_done, "wait_for", None)
        if callable(wait_for):
            wait_for(state="detached", timeout=90_000)
        elif save_done.count():
            raise RuntimeError("저장완료 클릭 후 확인 모달이 닫히지 않았습니다.")

    def _find_pid_by_scanning_pages(
        self, page: Any, columns: Mapping[str, int], remote_id: str
    ) -> Any | None:
        previous_signature: tuple[str, ...] | None = None
        for page_number in range(MAX_MANAGE_PAGES):
            counter = self._manage_page_counter(page)
            if counter is None:
                raise RuntimeError("저장 검증 화면의 페이지 범위를 확인하지 못했습니다.")
            self._wait_for_manage_page_rows(page, counter)
            total, _start, end, counter_text = counter
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            signature = tuple(
                self._manage_row_id(rows.nth(index), columns)
                for index in range(rows.count())
            )
            if not signature or signature == previous_signature:
                raise RuntimeError("저장 검증 중 페이지가 반복되었습니다.")
            previous_signature = signature
            if remote_id in signature:
                return self._find_manage_row(page, remote_id, columns)
            if end >= total:
                return None
            self._advance_manage_page(page, counter_text)
            if page_number == MAX_MANAGE_PAGES - 1:
                raise RuntimeError("저장 가격 검증이 페이지 안전 한도에 도달했습니다.")
        return None

    def _ensure_proshop_edit_mode(self, page: Any) -> dict[str, int]:
        """Re-enter edit mode after a save returns the manage list to read-only view."""
        exit_button = page.get_by_role(
            "button", name=EDIT_MODE_EXIT_LABEL, exact=True
        )
        if exit_button.count() == 1 and exit_button.is_visible():
            return self._manage_edit_columns(page)
        edit_button = page.get_by_role("button", name=EDIT_MODE_LABEL, exact=True)
        if edit_button.count() != 1 or not edit_button.is_visible():
            raise RuntimeError("페이지 저장 후 편집모드 재진입 버튼을 확인하지 못했습니다.")
        if not edit_button.is_enabled():
            self._clear_manage_product_title_search(page)
            exit_button = page.get_by_role(
                "button", name=EDIT_MODE_EXIT_LABEL, exact=True
            )
            if exit_button.count() == 1 and exit_button.is_visible():
                return self._manage_edit_columns(page)
            edit_button = page.get_by_role("button", name=EDIT_MODE_LABEL, exact=True)
            if (
                edit_button.count() != 1
                or not edit_button.is_visible()
                or not edit_button.is_enabled()
            ):
                raise RuntimeError(
                    "검색어 초기화 후에도 편집모드 재진입 버튼이 활성화되지 않았습니다."
                )
        edit_button.click()
        self._wait_for_visible_heading(page, "상품 등록/조회/수정")
        self._wait_for_edit_mode(page)
        refreshed_columns = self._manage_edit_columns(page)
        if not refreshed_columns:
            raise RuntimeError("편집모드 재진입 후 상품 열 정보를 갱신하지 못했습니다.")
        return refreshed_columns

    @staticmethod
    def _manage_edit_columns(page: Any) -> dict[str, int]:
        all_headers = page.locator(MANAGE_HEADERS_SELECTOR)
        first_header = getattr(all_headers, "first", all_headers)
        wait_for = getattr(first_header, "wait_for", None)
        try:
            if callable(wait_for):
                wait_for(state="visible", timeout=15_000)
            elif all_headers.count() == 0:
                raise TimeoutError("상품 테이블 헤더가 없습니다.")
        except Exception as exc:
            try:
                initial_table_count = page.locator(MANAGE_TABLE_SELECTOR).count()
            except Exception:
                initial_table_count = -1
            raise RuntimeError(
                "편집모드 상품 헤더를 15초 안에 확인하지 못했습니다 "
                f"(table_count={initial_table_count}): {exc}"
            ) from exc

        table: Any | None = None
        preferred_count: int | None = None
        try:
            preferred = page.locator(MANAGE_PRODUCT_TABLE_SELECTOR)
            preferred_count = preferred.count()
            if preferred_count == 1:
                table = getattr(preferred, "first", preferred)
        except Exception:
            # Minimal mock pages may not implement Playwright's CSS :has().
            preferred_count = None
        if preferred_count is not None and preferred_count > 1:
            raise RuntimeError(
                "편집모드 상품 테이블이 여러 개입니다 "
                f"(table_count={preferred_count})."
            )

        table_count: int
        if table is None:
            generic_tables = page.locator(MANAGE_TABLE_SELECTOR)
            table_count = generic_tables.count()
            candidates: list[Any] = []
            for index in range(table_count):
                candidate = generic_tables.nth(index)
                candidate_headers = candidate.locator(
                    'thead th[role="columnheader"]'
                )
                if candidate_headers.count():
                    candidates.append(candidate)
            if len(candidates) == 1:
                table = candidates[0]
            else:
                raise RuntimeError(
                    "편집모드 상품 테이블을 정확히 하나 확인하지 못했습니다 "
                    f"(table_count={table_count}, "
                    f"product_selector_count={preferred_count}, "
                    f"header_tables={len(candidates)})."
                )
        else:
            table_count = preferred_count or 0

        headers = table.locator('thead th[role="columnheader"]')
        first_product_header = getattr(headers, "first", headers)
        header_wait = getattr(first_product_header, "wait_for", None)
        try:
            if callable(header_wait):
                header_wait(state="visible", timeout=15_000)
            elif headers.count() == 0:
                raise TimeoutError("상품 관리 테이블의 헤더 셀이 없습니다.")
        except Exception as exc:
            raise RuntimeError(
                "선택된 상품 테이블의 헤더를 15초 안에 확인하지 못했습니다 "
                f"(table_count={table_count}): {exc}"
            ) from exc
        labels = [
            headers.nth(index).inner_text().strip()
            for index in range(headers.count())
        ]
        required = (
            "상품번호",
            "상품명",
            "이미지",
            "가격",
            "상품 설명",
            "검색태그",
            PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
        )
        if any(labels.count(label) != 1 for label in required):
            raise RuntimeError(
                f"편집모드 관리 테이블 열이 확인된 DOM 계약과 다릅니다: {labels!r}"
            )
        columns = {label: labels.index(label) for label in required}
        if labels.count("상세정보") == 1:
            columns["상세정보"] = labels.index("상세정보")
        return columns

    @staticmethod
    def _manage_row_id(row: Any, columns: Mapping[str, int]) -> str:
        for attempt in range(3):
            try:
                cell = row.locator(MANAGE_CELLS_SELECTOR).nth(
                    columns["상품번호"]
                )
                return str(cell.inner_text()).strip()
            except Exception as exc:
                message = str(exc).casefold()
                detached = "not attached to the dom" in message or "detached" in message
                if not detached or attempt == 2:
                    raise
                time.sleep(0.05)
        raise RuntimeError("상품번호 셀을 읽지 못했습니다.")

    @staticmethod
    def _wait_for_hidden_status_filter(page: Any) -> None:
        filter_area = page.locator(HIDDEN_STATUS_FILTER_SELECTOR)
        wait_for = getattr(filter_area, "wait_for", None)
        if callable(wait_for):
            wait_for(state="visible", timeout=15_000)
            return
        is_visible = getattr(filter_area, "is_visible", None)
        if filter_area.count() != 1 or (callable(is_visible) and not is_visible()):
            raise RuntimeError("상품 관리 화면의 숨김상태 필터가 렌더링되지 않았습니다.")

    @staticmethod
    def _row_hidden_action(row: Any, columns: Mapping[str, int]) -> str:
        if row is None:
            raise RuntimeError("숨김 상태를 기록할 PID 행이 없습니다.")
        cell = BunjangAdapter._scroll_manage_cell(
            row, columns[PROSHOP_HIDDEN_ACTION_COLUMN_LABEL]
        )
        hidden_text = cell.get_by_role(
            "button", name=UNHIDDEN_STATUS_LABEL, exact=True
        )
        visible_text = cell.get_by_role(
            "button", name=VISIBLE_PRODUCT_HIDE_BUTTON_LABEL, exact=True
        )
        fallback_visible_text = cell.get_by_role(
            "button", name=HIDDEN_STATUS_LABEL, exact=True
        )
        hidden_present = hidden_text.count() == 1
        visible_present = (
            visible_text.count() == 1 or fallback_visible_text.count() == 1
        )
        if hidden_present and not visible_present:
            return "hidden"
        if visible_present and not hidden_present:
            return "visible"
        try:
            button_texts = cell.locator("button").all_text_contents()
        except Exception:
            button_texts = []
        raise RuntimeError(
            "대상 행의 기존 숨김 상태 컨트롤을 명확히 읽지 못했습니다. "
            f"상품숨김 셀 텍스트={cell.inner_text()!r}, 버튼 텍스트={button_texts!r}"
        )

    @staticmethod
    def _wait_for_edit_mode(page: Any) -> None:
        exit_button = page.get_by_role("button", name=EDIT_MODE_EXIT_LABEL, exact=True)
        wait_for = getattr(exit_button, "wait_for", None)
        if callable(wait_for):
            wait_for(state="visible", timeout=15_000)
        elif exit_button.count() != 1:
            raise RuntimeError("편집모드 활성 상태를 확인하지 못했습니다.")

    @staticmethod
    def _tag_button_values(tag_cell: Any) -> list[str]:
        scroll_into_view = getattr(tag_cell, "scroll_into_view_if_needed", None)
        if callable(scroll_into_view):
            scroll_into_view()
        buttons = tag_cell.locator(PROSHOP_TAG_BUTTON_SELECTOR)
        tag_input = tag_cell.locator(PROSHOP_TAG_INPUT_SELECTOR)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if buttons.count():
                first_button = getattr(buttons, "first", buttons)
                wait_for = getattr(first_button, "wait_for", None)
                if callable(wait_for):
                    try:
                        wait_for(state="visible", timeout=750)
                    except Exception:
                        pass
                values = [
                    value
                    for raw_text in buttons.all_text_contents()
                    if (
                        value := raw_text.strip()
                        .lstrip("#")
                        .strip()
                        .rstrip("×✕")
                        .strip()
                    )
                ]
                if values:
                    return values
            if tag_input.count() == 1:
                return []
            time.sleep(0.1)
        return []

    @staticmethod
    def _wait_for_modal_close(page: Any, heading: str) -> None:
        locator = page.get_by_role("heading", name=heading, exact=True)
        wait_for = getattr(locator, "wait_for", None)
        if callable(wait_for):
            wait_for(state="detached", timeout=20_000)
        elif locator.count():
            raise RuntimeError(f"{heading} 모달이 닫히지 않았습니다.")

    def _edit_proshop_row(
        self,
        page: Any,
        row: Any,
        columns: Mapping[str, int],
        prepared: _PreparedBunjangEdit,
    ) -> bool:
        changed = False
        cells = row.locator(MANAGE_CELLS_SELECTOR)
        title_cell = cells.nth(columns["상품명"])
        price_cell = cells.nth(columns["가격"])
        title_input = title_cell.locator(MANAGE_NAME_INPUT_SELECTOR)
        price_input = price_cell.locator(MANAGE_PRICE_INPUT_SELECTOR)
        if title_input.count() != 1 or price_input.count() != 1:
            raise RuntimeError(
                f"PID {prepared.remote_id}의 인라인 상품명/가격 입력칸을 확인하지 못했습니다."
            )
        if title_input.input_value() != prepared.title:
            title_input.fill(prepared.title)
            changed = True
        try:
            current_price = self._parse_krw(price_input.input_value())
        except ValueError:
            current_price = None
        if current_price != prepared.price_krw:
            price_input.fill(f"{prepared.price_krw:,}")
            changed = True
        if (
            title_input.input_value() != prepared.title
            or self._parse_krw(price_input.input_value()) != prepared.price_krw
        ):
            raise RuntimeError(f"PID {prepared.remote_id}의 상품명/가격 입력 검증 실패")

        description_cell = cells.nth(columns["상품 설명"])
        description_edit = description_cell.get_by_role(
            "button", name="수정", exact=True
        )
        if description_edit.count() != 1:
            raise RuntimeError(f"PID {prepared.remote_id}의 상품 설명 수정 버튼을 찾지 못했습니다.")
        description_edit.click()
        self._wait_for_visible_heading(page, PROSHOP_DESCRIPTION_MODAL_HEADING)
        description = page.locator(PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR)
        if description.count() != 1:
            raise RuntimeError("상품 설명 수정 모달의 textarea를 찾지 못했습니다.")
        description_before = description.input_value()
        if description_before.strip() == prepared.description.strip():
            self._close_proshop_modal(page, PROSHOP_DESCRIPTION_MODAL_HEADING)
        else:
            description.fill(prepared.description)
            description_after = description.input_value()
            if description_after.strip() != prepared.description.strip():
                raise RuntimeError(f"PID {prepared.remote_id}의 설명 입력 검증 실패")
            description_done = page.get_by_role(
                "button", name=PROSHOP_DESCRIPTION_DONE_LABEL, exact=True
            )
            if description_done.count() != 1:
                raise RuntimeError("상품 설명 수정 완료하기 버튼을 찾지 못했습니다.")
            if not description_done.is_enabled():
                self._close_proshop_modal(page, PROSHOP_DESCRIPTION_MODAL_HEADING)
            else:
                description_done.click()
                self._wait_for_modal_close(page, PROSHOP_DESCRIPTION_MODAL_HEADING)
                changed = True

        if "상세정보" in columns:
            raw_size = str(prepared.item.sku.size).strip()
            if raw_size:
                size_cell = self._scroll_manage_cell(row, columns["상세정보"])
                current_size = self._displayed_proshop_size(size_cell.inner_text())
                expected_size = self._normalize_proshop_size(raw_size)
                if current_size != expected_size:
                    if self._edit_proshop_size(page, size_cell, expected_size):
                        changed = True

        tag_cell = cells.nth(columns["검색태그"])
        current_tags = self._tag_button_values(tag_cell)
        if {tag.casefold() for tag in current_tags} != {
            tag.casefold() for tag in prepared.tags
        }:
            tag_buttons = tag_cell.locator(PROSHOP_TAG_BUTTON_SELECTOR)
            while tag_buttons.count():
                before = tag_buttons.count()
                tag_buttons.first.click()
                if tag_buttons.count() >= before:
                    raise RuntimeError(f"PID {prepared.remote_id}의 기존 검색태그 삭제 실패")
            if tag_buttons.count() != 0:
                raise RuntimeError(f"PID {prepared.remote_id}의 기존 검색태그가 남아 있습니다.")
            for tag_index, tag in enumerate(prepared.tags):
                if len(tag) > 9:
                    raise RuntimeError("번개장터 검색태그는 9자 이하여야 합니다.")
                tag_input = tag_cell.locator(PROSHOP_TAG_INPUT_SELECTOR)
                if tag_input.count() != 1:
                    raise RuntimeError(
                        f"PID {prepared.remote_id}의 태그 입력란을 찾지 못했습니다."
                    )
                tag_input.fill(tag)
                tag_input.press("Enter")
                expected_prefix = list(prepared.tags[: tag_index + 1])
                if self._tag_button_values(tag_cell) != expected_prefix:
                    raise RuntimeError(f"PID {prepared.remote_id}의 검색태그 Enter 확정 실패")
            if self._tag_button_values(tag_cell) != list(prepared.tags):
                raise RuntimeError(f"PID {prepared.remote_id}의 최종 검색태그 검증 실패")
            changed = True

        if prepared.update_images:
            image_cell = cells.nth(columns["이미지"])
            image_edit = image_cell.get_by_role("button", name="수정", exact=True)
            if image_edit.count() != 1:
                raise RuntimeError(
                    f"PID {prepared.remote_id}의 이미지 수정 버튼을 찾지 못했습니다."
                )
            image_edit.click()
            self._wait_for_visible_heading(page, PROSHOP_IMAGE_MODAL_HEADING)
            image_delete = page.locator(PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR)
            if image_delete.count() == 0:
                first_image_delete = getattr(image_delete, "first", image_delete)
                wait_for = getattr(first_image_delete, "wait_for", None)
                if callable(wait_for):
                    try:
                        wait_for(state="visible", timeout=3_000)
                    except Exception:
                        # Empty-image products are valid; otherwise the poll below
                        # catches a late render that lands at the timeout boundary.
                        pass
            self._delete_proshop_modal_images(page, image_delete, prepared.remote_id)
            page.wait_for_timeout(300)
            # The modal can render late thumbnails after the initial deletion loop.
            self._delete_proshop_modal_images(page, image_delete, prepared.remote_id)
            if image_delete.count() != 0:
                raise RuntimeError(
                    f"PID {prepared.remote_id}의 기존 사진 삭제 후에도 "
                    f"image_delete.count()={image_delete.count()}입니다."
                )
            upload_input = page.locator(PROSHOP_IMAGE_FILE_INPUT_SELECTOR)
            if upload_input.count() != 1:
                raise RuntimeError("상품 이미지 수정 모달의 파일 입력을 찾지 못했습니다.")
            for expected_count, path in enumerate(prepared.image_paths, start=1):
                upload_input.set_input_files(str(path))
                deadline = time.monotonic() + 20.0
                while (
                    image_delete.count() != expected_count
                    and time.monotonic() < deadline
                ):
                    page.wait_for_timeout(self._poll_interval_ms)
                actual = image_delete.count()
                if actual != expected_count:
                    raise RuntimeError(
                        f"PID {prepared.remote_id}의 사진 업로드 반영 대기 시간 초과: "
                        f"expected={expected_count}, actual={actual}"
                    )
            image_done = page.get_by_role(
                "button", name=PROSHOP_IMAGE_DONE_LABEL, exact=True
            )
            if image_done.count() != 1:
                raise RuntimeError("업로드 완료하기 버튼을 찾지 못했습니다.")
            deadline = time.monotonic() + 15.0
            while not image_done.is_enabled() and time.monotonic() < deadline:
                page.wait_for_timeout(self._poll_interval_ms)
            if not image_done.is_enabled():
                raise RuntimeError("업로드 완료하기 버튼이 15초 안에 활성화되지 않았습니다.")
            image_done.click()
            self._wait_for_modal_close(page, PROSHOP_IMAGE_MODAL_HEADING)
            changed = True
        return changed

    @staticmethod
    def _normalize_proshop_size(value: str) -> str:
        """Map ledger size labels to the exact PC Proshop option label."""
        normalized = " ".join(str(value).split())
        aliases = {
            "xxl": "2XL",
            "xxxl": "3XL",
            "xxs": "2XS",
            "free": "Free",
        }
        fallback = "기타 (상품설명에 작성)"
        if normalized.casefold() == "확인 필요" or not normalized:
            return fallback
        return aliases.get(normalized.casefold(), normalized)

    @classmethod
    def _displayed_proshop_size(cls, value: str) -> str:
        """Read the size summary, accounting for its clipped fallback label."""
        summary = " ".join(str(value).split())
        match = re.search(r"사이즈\s*[:：]\s*(.+)$", summary)
        if match is None:
            return ""
        displayed = match.group(1).strip()
        if displayed.casefold().startswith("기타 (상품설명"):
            return "기타 (상품설명에 작성)"
        if displayed.endswith("..."):
            displayed = displayed[:-3].rstrip()
        elif displayed.endswith("…"):
            displayed = displayed[:-1].rstrip()
        return cls._normalize_proshop_size(displayed)

    @staticmethod
    def _match_proshop_size_option(
        option_labels: Sequence[str], expected_size: str
    ) -> int | None:
        """Find the closest measured dropdown option without guessing unrelated sizes."""
        expected = " ".join(str(expected_size).split())
        expected_folded = expected.casefold()

        # Prefer the exact text regardless of any broader token equivalence.
        for index, label in enumerate(option_labels):
            if label.casefold() == expected_folded:
                return index

        free_aliases = {"f", "fr", "fr (f)", "free", "프리"}
        if expected_folded in free_aliases:
            for index, label in enumerate(option_labels):
                if " ".join(label.split()).casefold() in {"free", "프리"}:
                    return index

        # Korean apparel size and common numeric label equivalences. Matching
        # individual tokens supports labels such as ``S (55)`` and ``55(S)``.
        equivalent_groups = (
            {"44", "xs"},
            {"55", "s", "90"},
            {"66", "m", "95"},
            {"77", "l", "100"},
            {"88", "xl", "105"},
            {"110", "2xl"},
        )

        # Pants may be recorded as ``25(64)`` where the leading number is the
        # inch size; waist values can likewise appear with unit/context text.
        leading_number = re.match(r"\s*(\d+)", expected)
        if leading_number is not None:
            number = int(leading_number.group(1))
            for index, label in enumerate(option_labels):
                label_numbers = [int(token) for token in re.findall(r"\d+", label)]
                if number in label_numbers:
                    return index
                for range_match in re.finditer(r"(\d+)\s*[-~～]\s*(\d+)", label):
                    low, high = map(int, range_match.groups())
                    if low <= number <= high:
                        return index

        def tokens(value: str) -> set[str]:
            return {token.casefold() for token in re.findall(r"[A-Za-z]+|\d+", value)}

        expected_tokens = tokens(expected)
        for index, label in enumerate(option_labels):
            label_tokens = tokens(label)
            if expected_tokens & label_tokens:
                return index
            if any(
                expected_tokens.intersection(group)
                and label_tokens.intersection(group)
                for group in equivalent_groups
            ):
                return index

        # Categories phrase this fallback differently, including a bare
        # ``기타`` label or prompts to describe/enter the size manually.
        for index, label in enumerate(option_labels):
            folded = label.casefold()
            if folded.startswith("기타") or "상품설명에" in folded or "직접" in folded:
                return index
        return None

    def _edit_proshop_size(self, page: Any, size_cell: Any, expected_size: str) -> bool:
        if not str(expected_size).strip():
            return False

        # Live rows show ``수정`` when a size exists and ``입력`` when it does not.
        edit = size_cell.get_by_role(
            "button", name=PROSHOP_SIZE_EDIT_LABEL, exact=True
        )
        if edit.count() == 0:
            edit = size_cell.get_by_role(
                "button", name=PROSHOP_SIZE_EMPTY_LABEL, exact=True
            )
        if edit.count() == 0:
            # The category exposes no size control in its 상세정보 cell.
            return False
        if edit.count() != 1:
            raise RuntimeError("상세정보 열의 사이즈 열기 버튼을 정확히 하나 찾지 못했습니다.")
        edit.click()
        self._wait_for_visible_heading(page, PROSHOP_SIZE_MODAL_HEADING)

        trigger = page.locator(PROSHOP_SIZE_TRIGGER_SELECTOR)
        unsupported_notice = page.get_by_text(
            PROSHOP_SIZE_UNSUPPORTED_NOTICE, exact=True
        )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if trigger.count() == 1:
                break
            if unsupported_notice.count() == 1 and unsupported_notice.is_visible():
                # Verified live category response: the modal has no size controls.
                self._close_proshop_modal(page, PROSHOP_SIZE_MODAL_HEADING)
                return False
            page.wait_for_timeout(self._poll_interval_ms)
        if trigger.count() == 0:
            raise RuntimeError("상세 정보 입력 모달의 사이즈 드롭다운을 찾지 못했습니다.")
        if trigger.count() != 1:
            raise RuntimeError("상세 정보 입력 모달의 사이즈 드롭다운이 여러 개입니다.")

        listbox = page.locator(PROSHOP_SIZE_LISTBOX_SELECTOR)
        options = page.locator(PROSHOP_SIZE_OPTIONS_SELECTOR)
        if listbox.count() != 1 or not listbox.is_visible():
            trigger.click()
        options.first.wait_for(state="visible", timeout=5_000)
        if options.count() == 0:
            raise RuntimeError("사이즈 드롭다운의 옵션을 확인하지 못했습니다.")

        option_labels = [text.strip() for text in options.all_text_contents()]
        target_index = self._match_proshop_size_option(option_labels, expected_size)
        if target_index is None:
            self._close_proshop_modal(page, PROSHOP_SIZE_MODAL_HEADING)
            return False
        options.nth(target_index).click()

        pick_done = page.get_by_role(
            "button", name=PROSHOP_SIZE_PICK_DONE_LABEL, exact=True
        )
        if pick_done.count() != 1 or not pick_done.is_enabled():
            raise RuntimeError("사이즈 선택 완료 버튼을 사용할 수 없습니다.")
        pick_done.click()

        size_done = page.get_by_role(
            "button", name=PROSHOP_SIZE_DONE_LABEL, exact=True
        )
        if size_done.count() != 1:
            raise RuntimeError("상세 정보 입력 모달의 수정 완료 버튼을 찾지 못했습니다.")
        if not size_done.is_enabled():
            self._close_proshop_modal(page, PROSHOP_SIZE_MODAL_HEADING)
            return False
        size_done.click()
        self._wait_for_modal_close(page, PROSHOP_SIZE_MODAL_HEADING)
        return True

    def _delete_proshop_modal_images(
        self, page: Any, image_delete: Any, remote_id: str
    ) -> None:
        while image_delete.count():
            before = image_delete.count()
            image_delete.first.click()
            deadline = time.monotonic() + 5.0
            while image_delete.count() >= before and time.monotonic() < deadline:
                page.wait_for_timeout(self._poll_interval_ms)
            actual = image_delete.count()
            if actual >= before:
                raise RuntimeError(
                    f"PID {remote_id}의 기존 사진 삭제 대기 시간 초과: "
                    f"before={before}, actual={actual}"
                )

    def _close_proshop_modal(self, page: Any, heading: str) -> None:
        close = page.locator(PROSHOP_MODAL_CLOSE_SELECTOR)
        if close.count() != 1:
            raise RuntimeError(f"{heading} 모달의 닫기 버튼을 찾지 못했습니다.")
        close.click()
        warning_text = page.get_by_text(
            "이대로 나가면 입력한 정보가 모두 사라져요.", exact=True
        )
        leave_button = page.get_by_role("button", name="나가기", exact=True)
        for attempt in range(31):
            if leave_button.count() == 1 and leave_button.is_visible():
                leave_button.click()
                self._wait_for_modal_close(page, heading)
                return
            warning_visible = warning_text.count() == 1 and warning_text.is_visible()
            modal_heading = page.get_by_role("heading", name=heading, exact=True)
            if not warning_visible and modal_heading.count() == 0:
                break
            if attempt < 30:
                page.wait_for_timeout(50)
        self._wait_for_modal_close(page, heading)

    def _select_only_edit_rows(
        self,
        page: Any,
        columns: Mapping[str, int],
        page_items: Sequence[_PreparedBunjangEdit],
    ) -> None:
        target_ids = {item.remote_id for item in page_items}
        self._select_only_state_rows(page, columns, target_ids)

    def _select_only_state_rows(
        self,
        page: Any,
        columns: Mapping[str, int],
        target_ids: set[str],
    ) -> None:
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        selected = 0
        for index in range(rows.count()):
            row = rows.nth(index)
            remote_id = self._manage_row_id(row, columns)
            checkbox = row.locator(MANAGE_ROW_CHECKBOX_SELECTOR)
            checkbox_label = row.locator(MANAGE_ROW_CHECKBOX_LABEL_SELECTOR)
            if checkbox.count() != 1 or checkbox_label.count() != 1:
                raise RuntimeError(f"PID {remote_id} 행의 체크박스를 확인하지 못했습니다.")
            should_select = remote_id in target_ids
            if checkbox.is_checked() != should_select:
                checkbox_label.click()
            if checkbox.is_checked() != should_select:
                raise RuntimeError(f"PID {remote_id} 행의 체크 선택 상태가 맞지 않습니다.")
            selected += int(checkbox.is_checked())
        if selected != len(target_ids):
            raise RuntimeError(
                "현재 페이지 선택 행 수가 대상과 다릅니다: "
                f"선택 {selected} / 대상 {len(target_ids)}"
            )

    @staticmethod
    def _wait_for_proshop_action_enabled(page: Any, action: Any) -> None:
        deadline = time.monotonic() + 5.0
        while action.count() == 1 and not action.is_enabled():
            remaining_ms = int((deadline - time.monotonic()) * 1_000)
            if remaining_ms <= 0:
                break
            page.wait_for_timeout(min(100, remaining_ms))
        if action.count() != 1 or not action.is_enabled():
            raise RuntimeError("실제 프로상점 화면의 선택 작업 버튼을 사용할 수 없습니다.")

    def _save_proshop_edit_page(
        self, page: Any, page_items: Sequence[_PreparedBunjangEdit]
    ) -> None:
        save_button = page.get_by_role("button", name=SAVE_SELECTED_LABEL, exact=True)
        if save_button.count() != 1 or not save_button.is_enabled():
            raise RuntimeError("선택한 상품 저장하기 버튼을 사용할 수 없습니다.")
        save_button.click()
        save_done = page.get_by_role(
            "button", name=PROSHOP_SAVE_DONE_LABEL, exact=True
        )
        if save_done.count() != 1 or not save_done.is_enabled():
            self._dismiss_proshop_save_confirmation(page)
            raise RuntimeError("저장 확인 모달의 저장완료 버튼을 확인하지 못했습니다.")
        body = re.sub(r"\s+", " ", str(page.locator("body").inner_text())).strip()
        confirmation = (
            f"선택하신 상품 {len(page_items)}개의 수정/편집내용을 저장하시겠습니까?"
        )
        if confirmation not in body:
            self._dismiss_proshop_save_confirmation(page)
            raise RuntimeError("선택 행 수와 일치하는 저장 확인 모달 문구를 확인하지 못했습니다.")
        expect_response = getattr(page, "expect_response", None)
        if not callable(expect_response):
            raise RuntimeError("상품 일괄 저장 PATCH 응답을 검증할 수 없습니다.")
        with expect_response(
            self._is_proshop_bulk_save_response,
            timeout=90_000,
        ) as response_info:
            save_done.click()
        response = response_info.value
        if not bool(getattr(response, "ok", False)):
            raise RuntimeError(
                "상품 일괄 저장 요청이 성공 응답을 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )
        self._verify_proshop_save_payload(response, page_items)
        wait_for = getattr(save_done, "wait_for", None)
        if callable(wait_for):
            wait_for(state="detached", timeout=90_000)
        elif save_done.count():
            raise RuntimeError("저장완료 클릭 후 확인 모달이 닫히지 않았습니다.")

    @staticmethod
    def _is_proshop_bulk_save_response(response: Any) -> bool:
        request = getattr(response, "request", None)
        if request is None or str(getattr(request, "method", "")).upper() != "PATCH":
            return False
        return urlsplit(str(getattr(response, "url", ""))).path == (
            PROSHOP_BULK_SAVE_API_PATH
        )

    def _verify_proshop_save_payload(
        self,
        response: Any,
        page_items: Sequence[_PreparedBunjangEdit],
    ) -> None:
        request = getattr(response, "request", None)
        if request is None:
            raise RuntimeError("상품 일괄 저장 응답에서 PATCH 요청을 확인하지 못했습니다.")
        try:
            payload = request.post_data_json
        except Exception as exc:
            raise RuntimeError(f"상품 일괄 저장 PATCH payload를 읽지 못했습니다: {exc}") from exc
        records = payload if isinstance(payload, list) else [payload]
        by_pid = {
            str(record.get("pid")): record
            for record in records
            if isinstance(record, Mapping) and record.get("pid") is not None
        }
        for prepared in page_items:
            record = by_pid.get(prepared.remote_id)
            raw_keywords = record.get("keywords") if record is not None else None
            actual = (
                [str(tag) for tag in raw_keywords]
                if isinstance(raw_keywords, list | tuple)
                else []
            )
            expected_set = {tag.casefold() for tag in prepared.tags}
            actual_set = {tag.strip().lstrip("#").casefold() for tag in actual}
            if actual_set != expected_set:
                raise RuntimeError(
                    f"저장 PATCH payload 검색태그 불일치 PID {prepared.remote_id}: "
                    f"expected={list(prepared.tags)!r}, actual={actual!r}"
                )

    @staticmethod
    def _dismiss_proshop_save_confirmation(page: Any) -> None:
        cancel = page.get_by_role("button", name="취소", exact=True)
        try:
            if cancel.count() == 1 and cancel.is_visible():
                cancel.click()
        except Exception:
            pass

    def _recover_after_proshop_row_failure(self, page: Any) -> None:
        """Dismiss a row's open modal/leave prompt without disturbing other rows."""
        headings = (
            PROSHOP_DESCRIPTION_MODAL_HEADING,
            PROSHOP_IMAGE_MODAL_HEADING,
            PROSHOP_SIZE_MODAL_HEADING,
        )
        for heading in headings:
            try:
                modal_heading = page.get_by_role("heading", name=heading, exact=True)
                if modal_heading.count() == 1 and modal_heading.is_visible():
                    self._close_proshop_modal(page, heading)
            except Exception:
                # Continue to the direct close/leave fallback below.
                pass
        try:
            close = page.locator(PROSHOP_MODAL_CLOSE_SELECTOR)
            if close.count() == 1 and close.is_visible():
                close.click()
        except Exception:
            pass
        try:
            leave = page.get_by_role("button", name="나가기", exact=True)
            if leave.count() == 1 and leave.is_visible():
                leave.click()
        except Exception:
            pass
        self._dismiss_proshop_save_confirmation(page)

    def _verify_proshop_page(
        self,
        page: Any,
        columns: Mapping[str, int],
        page_items: Sequence[_PreparedBunjangEdit],
        before_hidden: Mapping[str, str],
    ) -> tuple[list[_PreparedBunjangEdit], dict[str, str]]:
        exit_button = page.get_by_role(
            "button", name=EDIT_MODE_EXIT_LABEL, exact=True
        )
        try:
            edit_mode_visible = exit_button.count() == 1 and bool(
                exit_button.is_visible()
            )
        except Exception:
            edit_mode_visible = False
        failed_by_pid: dict[str, str] = {}
        if not edit_mode_visible:
            failed_by_pid = self._verify_proshop_normal_view(page, page_items)
            return (
                [item for item in page_items if item.remote_id not in failed_by_pid],
                failed_by_pid,
            )

        verified_items: list[_PreparedBunjangEdit] = []
        for prepared in page_items:
            deadline = time.monotonic() + self._verify_timeout_ms / 1000
            last_error: Exception | None = None
            while time.monotonic() < deadline:
                try:
                    self._verify_proshop_inline_rows(
                        page,
                        columns,
                        (prepared,),
                        before_hidden,
                        verify_tags=False,
                    )
                    row = self._find_manage_row(page, prepared.remote_id, columns)
                    if row is None:
                        raise RuntimeError(
                            f"저장 후 PID {prepared.remote_id} 행을 현재 페이지에서 "
                            "찾지 못했습니다."
                        )
                    self._verify_saved_description(page, row, columns, prepared)
                    if prepared.update_images:
                        self._verify_saved_images(page, row, columns, prepared)
                    last_error = None
                    break
                except Exception as exc:
                    last_error = exc
                    self._recover_after_proshop_row_failure(page)
                    page.wait_for_timeout(self._poll_interval_ms)
            if last_error is None:
                verified_items.append(prepared)
            else:
                failed_by_pid[prepared.remote_id] = (
                    f"페이지 저장 완료 후 PID {prepared.remote_id} 검증 실패: {last_error}"
                )
        return verified_items, failed_by_pid

    def _verify_proshop_inline_rows(
        self,
        page: Any,
        columns: Mapping[str, int],
        page_items: Sequence[_PreparedBunjangEdit],
        before_hidden: Mapping[str, str],
        *,
        verify_tags: bool = True,
    ) -> None:
        for prepared in page_items:
            row = self._find_manage_row(page, prepared.remote_id, columns)
            if row is None:
                raise RuntimeError(
                    f"저장 후 PID {prepared.remote_id} 행을 현재 페이지에서 찾지 못했습니다."
                )
            title_cell = self._scroll_manage_cell(row, columns["상품명"])
            price_cell = self._scroll_manage_cell(row, columns["가격"])
            title = title_cell.locator(MANAGE_NAME_INPUT_SELECTOR)
            price = price_cell.locator(MANAGE_PRICE_INPUT_SELECTOR)
            if (
                title.count() != 1
                or title.input_value() != prepared.title
                or price.count() != 1
                or self._parse_krw(price.input_value()) != prepared.price_krw
            ):
                raise RuntimeError(
                    f"저장 후 PID {prepared.remote_id}의 상품명/가격 반영 검증 실패"
                )
            if verify_tags:
                tags = self._tag_button_values(
                    self._scroll_manage_cell(row, columns["검색태그"])
                )
                expected_tag_set = {tag.casefold() for tag in prepared.tags}
                actual_tag_set = {tag.casefold() for tag in tags}
                if actual_tag_set != expected_tag_set:
                    raise RuntimeError(
                        f"저장 후 PID {prepared.remote_id}의 검색태그 반영 검증 실패: "
                        f"expected={list(prepared.tags)!r}, actual={tags!r}"
                    )
            hidden_after = self._row_hidden_action(row, columns)
            if hidden_after != before_hidden[prepared.remote_id]:
                raise RuntimeError(
                    f"PID {prepared.remote_id} 저장 후 숨김 상태가 변경되었습니다."
                )

    def _verify_saved_description(
        self,
        page: Any,
        row: Any,
        columns: Mapping[str, int],
        prepared: _PreparedBunjangEdit,
    ) -> None:
        cell = self._scroll_manage_cell(row, columns["상품 설명"])
        edit = cell.get_by_role(
            "button", name="수정", exact=True
        )
        edit.click()
        self._wait_for_visible_heading(page, PROSHOP_DESCRIPTION_MODAL_HEADING)
        textarea = page.locator(PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR)
        if (
            textarea.count() != 1
            or textarea.input_value().strip() != prepared.description.strip()
        ):
            raise RuntimeError(f"저장 후 PID {prepared.remote_id}의 설명 검증 실패")
        close = page.locator(PROSHOP_MODAL_CLOSE_SELECTOR)
        if close.count() != 1:
            raise RuntimeError("상품 설명 확인 모달의 닫기 버튼을 찾지 못했습니다.")
        close.click()
        self._wait_for_modal_close(page, PROSHOP_DESCRIPTION_MODAL_HEADING)

    def _verify_saved_images(
        self,
        page: Any,
        row: Any,
        columns: Mapping[str, int],
        prepared: _PreparedBunjangEdit,
    ) -> None:
        cell = self._scroll_manage_cell(row, columns["이미지"])
        edit = cell.get_by_role(
            "button", name="수정", exact=True
        )
        edit.click()
        self._wait_for_visible_heading(page, PROSHOP_IMAGE_MODAL_HEADING)
        delete_buttons = page.locator(PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR)
        deadline = time.monotonic() + 15.0
        while (
            delete_buttons.count() != len(prepared.image_paths)
            and time.monotonic() < deadline
        ):
            page.wait_for_timeout(self._poll_interval_ms)
        if delete_buttons.count() != len(prepared.image_paths):
            raise RuntimeError(f"저장 후 PID {prepared.remote_id}의 사진 개수 검증 실패")
        close = page.locator(PROSHOP_MODAL_CLOSE_SELECTOR)
        if close.count() != 1:
            raise RuntimeError("상품 이미지 확인 모달의 닫기 버튼을 찾지 못했습니다.")
        close.click()
        self._wait_for_modal_close(page, PROSHOP_IMAGE_MODAL_HEADING)

    def _verify_proshop_normal_view(
        self, page: Any, page_items: Sequence[_PreparedBunjangEdit]
    ) -> dict[str, str]:
        """Return PID-scoped normal-view failures using one DOM snapshot per poll."""
        deadline = time.monotonic() + self._verify_timeout_ms / 1000
        unresolved = {item.remote_id: item for item in page_items}
        last_error_by_pid: dict[str, str] = {}
        snapshot_script = """() => {
          const required = ['상품번호', '상품명', '가격', '상품 설명'];
          const tables = Array.from(document.querySelectorAll('table'));
          const table = tables.find(candidate => {
            const labels = Array.from(candidate.querySelectorAll(
              'thead th[role="columnheader"]'
            )).map(header => header.innerText.trim());
            return required.every(label => labels.filter(value => value === label).length === 1);
          });
          if (!table) return {headers: [], rows: []};
          const headers = Array.from(table.querySelectorAll(
            'thead th[role="columnheader"]'
          )).map(header => header.innerText.trim());
          const indices = Object.fromEntries(required.map(label => [
            label, headers.indexOf(label)
          ]));
          const value = cell => {
            if (!cell) return '';
            const input = cell.querySelector('input');
            return input ? input.value : cell.innerText;
          };
          const rows = Array.from(table.querySelectorAll('tbody tr[role="row"]'))
            .map(row => {
              const cells = Array.from(row.querySelectorAll('td[role="cell"]'));
              return Object.fromEntries(required.map(label => [
                label, value(cells[indices[label]])
              ]));
            });
          return {headers, rows};
        }"""
        while time.monotonic() < deadline:
            try:
                snapshot = page.evaluate(snapshot_script)
                if not isinstance(snapshot, Mapping):
                    raise RuntimeError("일반 보기 테이블 스냅샷 형식이 올바르지 않습니다.")
                labels = [str(label).strip() for label in snapshot.get("headers", ())]
                required = ("상품번호", "상품명", "가격", "상품 설명")
                if any(labels.count(label) != 1 for label in required):
                    raise RuntimeError(
                        f"일반 보기 테이블의 검증 열을 확인하지 못했습니다: {labels!r}"
                    )
                rows = snapshot.get("rows", ())
                if not isinstance(rows, Sequence) or isinstance(rows, str | bytes):
                    raise RuntimeError("일반 보기 테이블 행 스냅샷 형식이 올바르지 않습니다.")
                rows_by_pid: dict[str, list[Mapping[str, Any]]] = {}
                for row in rows:
                    if isinstance(row, Mapping):
                        rows_by_pid.setdefault(
                            str(row.get("상품번호", "")).strip(), []
                        ).append(row)
                for pid, prepared in tuple(unresolved.items()):
                    matches = rows_by_pid.get(pid, [])
                    if not matches:
                        last_error_by_pid[pid] = (
                            f"일반 보기에서 PID {pid} 행을 찾지 못했습니다."
                        )
                        continue
                    if len(matches) != 1:
                        last_error_by_pid[pid] = (
                            f"일반 보기에서 PID {pid} 행이 중복 확인되었습니다."
                        )
                        continue
                    try:
                        row = matches[0]
                        title_text = str(row.get("상품명", ""))
                        price_text = str(row.get("가격", ""))
                        description_text = str(row.get("상품 설명", ""))
                        actual_title = " ".join(title_text.split())
                        actual_price = self._parse_krw(price_text)
                        actual_description = " ".join(description_text.split())
                        expected_title = " ".join(prepared.title.split())
                        expected_description = " ".join(
                            prepared.description.split()
                        )
                        title_matches = self._matches_proshop_truncated_value(
                            actual_title, expected_title
                        )
                        description_matches = self._matches_proshop_truncated_value(
                            actual_description, expected_description
                        )
                        mismatch: list[str] = []
                        if not title_matches:
                            mismatch.append(
                                f"상품명 expected={expected_title!r}, actual={actual_title!r}"
                            )
                        if actual_price != prepared.price_krw:
                            mismatch.append(
                                f"가격 expected={prepared.price_krw}, actual={actual_price}"
                            )
                        if not description_matches:
                            mismatch.append(
                                "상품 설명 불일치 "
                                f"expected={expected_description!r}, "
                                f"actual={actual_description!r}"
                            )
                        if mismatch:
                            last_error_by_pid[pid] = (
                                f"일반 보기 저장값 불일치 PID {pid}: "
                                + "; ".join(mismatch)
                            )
                        else:
                            unresolved.pop(pid)
                            last_error_by_pid.pop(pid, None)
                    except Exception as exc:
                        last_error_by_pid[pid] = (
                            f"일반 보기 PID {pid} 값 비교 실패: {exc}"
                        )
                if not unresolved:
                    return {}
            except Exception as exc:
                for pid in unresolved:
                    last_error_by_pid[pid] = (
                        f"일반 보기 테이블 스냅샷 확인 실패 PID {pid}: {exc}"
                    )
            if unresolved:
                page.wait_for_timeout(self._poll_interval_ms)

        return {
            pid: last_error_by_pid.get(
                pid, f"저장 후 일반 보기에서 PID {pid} 값을 확인하지 못했습니다."
            )
            for pid in unresolved
        }

    @staticmethod
    def _matches_proshop_truncated_value(actual: str, expected: str) -> bool:
        """Ignore collapsed whitespace while validating clipped normal-view text."""
        actual_compact = re.sub(r"\s+", "", actual)
        expected_compact = re.sub(r"\s+", "", expected)
        if actual_compact == expected_compact:
            return True
        if actual_compact.endswith("..."):
            prefix = actual_compact[:-3]
        elif actual_compact.endswith("…"):
            prefix = actual_compact[:-1]
        else:
            return False
        return len(prefix) >= 6 and expected_compact.startswith(prefix)

    @staticmethod
    def _scroll_manage_cell(row: Any, index: int) -> Any:
        cell = row.locator(MANAGE_CELLS_SELECTOR).nth(index)
        scroll = getattr(cell, "scroll_into_view_if_needed", None)
        if callable(scroll):
            scroll()
        return cell

    def set_listing_hidden(
        self, listing: ChannelListing, *, hidden: bool
    ) -> MutationOutcome:
        """Hide through the existing verified flow or unhide through the captured hidden filter."""
        if hidden:
            return self.delist(listing, reason="번개장터 상품숨김")
        remote_id = listing.remote_listing_id
        if not remote_id or not remote_id.isdigit():
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=remote_id,
                error_detail="번개장터 원격 상품번호가 없어 숨김해제를 진행하지 않았습니다.",
            )
        return self._change_hidden_state(listing)

    def delete_listing_remote(self, listing: ChannelListing) -> MutationOutcome:
        """Delete one remote listing only after locating its exact row in the captured UI."""
        remote_id = listing.remote_listing_id
        if not remote_id or not remote_id.isdigit():
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=remote_id,
                error_detail="번개장터 원격 상품번호가 없어 삭제를 진행하지 않았습니다.",
            )
        return self._change_hidden_state(listing, delete=True)

    def set_listings_hidden_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        hidden: bool,
        page_callback: Callable[
            [Sequence[ChannelListing], Mapping[str, MutationOutcome]],
            Mapping[str, MutationOutcome] | None,
        ]
        | None = None,
    ) -> dict[str, MutationOutcome]:
        """Change hidden state for exact PIDs, issuing one selected action per page."""
        return self._change_listing_state_batch(
            listings, hidden=hidden, delete=False, page_callback=page_callback
        )

    def delete_listings_remote_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        page_callback: Callable[
            [Sequence[ChannelListing], Mapping[str, MutationOutcome]],
            Mapping[str, MutationOutcome] | None,
        ]
        | None = None,
    ) -> dict[str, MutationOutcome]:
        """Delete exact remote PIDs, issuing one selected action per page."""
        return self._change_listing_state_batch(
            listings, hidden=None, delete=True, page_callback=page_callback
        )

    @staticmethod
    def _is_proshop_hidden_state_response(
        response: Any, remote_ids: set[str], *, hidden: bool
    ) -> bool:
        request = getattr(response, "request", None)
        if (
            request is None
            or str(getattr(request, "method", "")).upper() != "PATCH"
            or urlsplit(str(getattr(response, "url", ""))).path
            != PROSHOP_HIDDEN_STATE_API_PATH
        ):
            return False
        try:
            payload = request.post_data_json
        except Exception:
            return False
        records = payload if isinstance(payload, list) else [payload]
        matched = {
            str(record.get("pid"))
            for record in records
            if isinstance(record, Mapping)
            and record.get("pid") is not None
            and record.get("isHidden") is hidden
        }
        return remote_ids.issubset(matched)

    @staticmethod
    def _verify_proshop_hidden_state_response(
        response: Any, remote_ids: set[str]
    ) -> None:
        if not bool(getattr(response, "ok", False)):
            raise RuntimeError(
                "프로상점 숨김 API가 성공 응답을 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )
        try:
            body = response.json()
        except Exception as exc:
            raise RuntimeError(f"프로상점 숨김 API 응답 JSON을 읽지 못했습니다: {exc}") from exc
        data = body.get("data") if isinstance(body, Mapping) else None
        updated = data.get("updatedProducts") if isinstance(data, Mapping) else None
        failed = data.get("failedUpdateProducts") if isinstance(data, Mapping) else None
        updated_ids = {
            str(item.get("pid"))
            for item in updated
            if isinstance(item, Mapping) and item.get("pid") is not None
        } if isinstance(updated, list) else set()
        failed_ids = {
            str(item.get("pid"))
            for item in failed
            if isinstance(item, Mapping) and item.get("pid") is not None
        } if isinstance(failed, list) else set()
        if not remote_ids.issubset(updated_ids) or remote_ids.intersection(failed_ids):
            raise RuntimeError(
                "프로상점 숨김 API 응답에서 대상 PID 갱신을 확인하지 못했습니다: "
                f"expected={sorted(remote_ids)!r}, updated={sorted(updated_ids)!r}, "
                f"failed={sorted(failed_ids)!r}"
            )

    @staticmethod
    def _is_proshop_delete_response(response: Any, remote_ids: set[str]) -> bool:
        request = getattr(response, "request", None)
        if (
            request is None
            or str(getattr(request, "method", "")).upper()
            != PROSHOP_DELETE_API_METHOD
            or urlsplit(str(getattr(response, "url", ""))).path
            != PROSHOP_DELETE_API_PATH
        ):
            return False
        requested_ids = {
            remote_id.strip()
            for value in parse_qs(urlsplit(str(response.url)).query).get("pids", [])
            for remote_id in value.split(",")
            if remote_id.strip()
        }
        return requested_ids == remote_ids

    @staticmethod
    def _verify_proshop_delete_response(response: Any) -> None:
        if getattr(response, "ok", False) is not True:
            raise RuntimeError(
                "프로상점 삭제 API가 성공 응답(ok == True)을 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )

    @staticmethod
    def _wait_for_proshop_delete_modal_closed(page: Any) -> None:
        page.locator(PROSHOP_DELETE_BACKDROP_SELECTOR).wait_for(
            state="detached", timeout=30_000
        )
        page.get_by_role(
            "button", name=PROSHOP_DELETE_CONFIRM_LABEL, exact=True
        ).wait_for(state="detached", timeout=30_000)

    @classmethod
    def _scan_proshop_pid_states(
        cls, page: Any, target_ids: set[str]
    ) -> tuple[dict[str, str], set[str]]:
        """Scan destination pages once and return hidden button state by exact PID."""
        states: dict[str, str] = {}
        found_ids: set[str] = set()
        previous_signature: tuple[str, ...] | None = None
        for page_number in range(MAX_MANAGE_PAGES):
            if page.locator(MANAGE_TABLE_SELECTOR).count() == 0:
                if cls._is_empty_manage_result(str(page.locator("body").inner_text())):
                    return states, found_ids
                raise RuntimeError("상품 관리 목록 테이블을 확인하지 못했습니다.")
            counter = cls._manage_page_counter(page)
            if counter is None:
                raise RuntimeError("상품 관리 화면의 페이지 범위를 확인하지 못했습니다.")
            cls._wait_for_manage_page_rows(page, counter)
            columns = cls._manage_columns(page)
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            signature: list[str] = []
            for index in range(rows.count()):
                row = rows.nth(index)
                snapshot = cls._read_proshop_listing_row(row, columns)
                pid = str(snapshot["remote_listing_id"])
                signature.append(pid)
                if pid in target_ids:
                    found_ids.add(pid)
                    states[pid] = (
                        "hidden" if snapshot["bunjang_hidden"] is True else "visible"
                    )
            if found_ids.issuperset(target_ids):
                return states, found_ids
            total, _start, end, counter_text = counter
            if end >= total:
                return states, found_ids
            current_signature = tuple(signature)
            if not current_signature or current_signature == previous_signature:
                raise RuntimeError("상품 관리 페이지가 반복되어 PID 검증을 중단했습니다.")
            previous_signature = current_signature
            cls._advance_manage_page(page, counter_text)
            if page_number == MAX_MANAGE_PAGES - 1:
                raise RuntimeError("PID 검증이 페이지 안전 한도에 도달했습니다.")
        return states, found_ids

    def _change_listing_state_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        hidden: bool | None,
        delete: bool,
        page_callback: Callable[
            [Sequence[ChannelListing], Mapping[str, MutationOutcome]],
            Mapping[str, MutationOutcome] | None,
        ]
        | None,
    ) -> dict[str, MutationOutcome]:
        by_pid: dict[str, ChannelListing] = {}
        outcomes: dict[str, MutationOutcome] = {}
        for listing in listings:
            remote_id = listing.remote_listing_id
            if not remote_id or not remote_id.isdigit():
                outcomes[listing.listing_id] = MutationOutcome(
                    succeeded=False,
                    verified=False,
                    remote_listing_id=remote_id,
                    error_detail="번개장터 원격 상품번호가 없어 일괄 작업을 진행하지 않았습니다.",
                    metadata={"mutation_attempted": False},
                )
                continue
            by_pid[remote_id] = listing

        if not by_pid:
            return outcomes

        source_filter = (
            ALL_HIDDEN_STATUS_LABEL
            if delete
            else UNHIDDEN_STATUS_LABEL
            if hidden
            else HIDDEN_STATUS_LABEL
        )
        action_selector = BULK_DELETE_PRODUCT_SELECTOR if delete else BULK_HIDE_PRODUCT_SELECTOR
        action_label = "삭제" if delete else "상품숨김" if hidden else "숨김해제"
        completed_pids: set[str] = set()
        previous_signature: tuple[str, ...] | None = None
        page_number = 0
        title_pids: dict[str, set[str]] = {}
        if len(by_pid) <= PROSHOP_TITLE_SEARCH_MAX_ITEMS:
            for pid, listing in by_pid.items():
                title = listing.channel_payload.get("bunjang_remote_title")
                if isinstance(title, str) and title.strip():
                    title_pids.setdefault(title.strip(), set()).add(pid)
        title_searches = list(title_pids)
        title_search_index = 0
        title_search_active = bool(title_searches)
        page: Any = None
        listener: Any = None
        dialog_accepted = False
        delete_confirmation_clicked = False
        try:
            with self.transport.acquire_session("bunjang_manage_batch_mutation"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                if not self._is_manage_url(page.url):
                    page.goto(BUNJANG_MANAGE_URL)
                self._wait_for_hidden_status_filter(page)
                if title_search_active:
                    self._select_manage_hidden_filter(page, source_filter)
                else:
                    title_input = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
                    if title_input.count() != 1:
                        raise RuntimeError("프로상점 상품명 검색 입력칸을 비우지 못했습니다.")
                    title_input.fill("")
                    self._select_manage_hidden_filter(page, source_filter)

                max_iterations = MAX_MANAGE_PAGES + 2 * len(title_searches) + 2
                for _iteration in range(max_iterations):
                    if completed_pids.issuperset(by_pid):
                        break
                    used_title_search = False
                    if title_search_active:
                        if title_search_index >= len(title_searches):
                            self._clear_manage_product_title_search(page)
                            title_search_active = False
                            previous_signature = None
                            continue
                        search_title = title_searches[title_search_index]
                        title_search_index += 1
                        has_small_result = self._search_manage_product_title(page, search_title)
                        search_rows = page.locator(MANAGE_ROWS_SELECTOR)
                        search_columns = self._manage_columns(page)
                        found_pids: set[str] = set()
                        if has_small_result:
                            search_counter = self._manage_page_counter(page)
                            if search_counter is None:
                                raise RuntimeError("제목 검색 후 페이지 범위를 읽지 못했습니다.")
                            self._wait_for_manage_page_rows(page, search_counter)
                            found_pids = {
                                self._manage_row_id(search_rows.nth(index), search_columns)
                                for index in range(search_rows.count())
                            }
                        if not has_small_result or not title_pids[search_title].issubset(
                            found_pids
                        ):
                            self._clear_manage_product_title_search(page)
                            title_search_active = title_search_index < len(title_searches)
                            previous_signature = None
                            continue
                        used_title_search = True
                        previous_signature = None

                    if page.locator(MANAGE_TABLE_SELECTOR).count() == 0:
                        body = str(page.locator("body").inner_text())
                        if self._is_empty_manage_result(body):
                            break
                        raise RuntimeError("상품 관리 목록 테이블을 확인하지 못했습니다.")

                    counter = self._manage_page_counter(page)
                    if counter is None:
                        raise RuntimeError(
                            "상품 관리 화면의 페이지 범위 정보를 확인하지 못했습니다."
                        )
                    self._wait_for_manage_page_rows(page, counter)
                    columns = self._manage_columns(page)
                    rows = page.locator(MANAGE_ROWS_SELECTOR)
                    current_rows: list[tuple[str, Any]] = []
                    signature: list[str] = []
                    for index in range(rows.count()):
                        row = rows.nth(index)
                        snapshot = self._read_proshop_listing_row(row, columns)
                        pid = str(snapshot["remote_listing_id"])
                        signature.append(pid)
                        if pid in by_pid and pid not in completed_pids:
                            current_rows.append((pid, row))

                    if current_rows:
                        if hidden is False:
                            # Each successful unhide removes its row from the
                            # hidden filter and reorders the live DOM. Re-read
                            # the page after every PID instead of retaining the
                            # original row/locator list.
                            while True:
                                live_rows = page.locator(MANAGE_ROWS_SELECTOR)
                                next_pid: str | None = None
                                for row_index in range(live_rows.count()):
                                    live_row = live_rows.nth(row_index)
                                    live_pid = self._manage_row_id(live_row, columns)
                                    if live_pid in by_pid and live_pid not in completed_pids:
                                        next_pid = live_pid
                                        break
                                if next_pid is None:
                                    break

                                listing = by_pid[next_pid]
                                attempted = False
                                row_outcome: MutationOutcome
                                row_listener: Any | None = None
                                try:
                                    fresh_row = self._find_manage_row(page, next_pid, columns)
                                    if fresh_row is None:
                                        raise RuntimeError(
                                            f"숨김 행 PID {next_pid}가 현재 페이지에서 "
                                            "사라졌습니다."
                                        )
                                    cell = self._scroll_manage_cell(
                                        fresh_row,
                                        columns[PROSHOP_HIDDEN_ACTION_COLUMN_LABEL],
                                    )
                                    unhide = cell.get_by_role(
                                        "button",
                                        name=UNHIDDEN_STATUS_LABEL,
                                        exact=True,
                                    )
                                    if unhide.count() != 1:
                                        raise RuntimeError(
                                            f"PID {next_pid} 행의 실제 숨김해제 버튼을 "
                                            "찾지 못했습니다."
                                        )
                                    expect_response = getattr(page, "expect_response", None)
                                    if not callable(expect_response):
                                        raise RuntimeError(
                                            "숨김해제 API 응답을 검증할 수 없습니다."
                                        )
                                    if hasattr(page, "on"):

                                        def accept_unhide_dialog(dialog: Any) -> None:
                                            nonlocal dialog_accepted
                                            if str(getattr(dialog, "type", "")) == "confirm":
                                                dialog.accept()
                                                dialog_accepted = True
                                            else:
                                                dialog.dismiss()

                                        row_listener = accept_unhide_dialog
                                        page.on("dialog", row_listener)
                                    attempted = True
                                    with expect_response(
                                        lambda response, pid=next_pid: (
                                            self._is_proshop_hidden_state_response(
                                                response, {pid}, hidden=False
                                            )
                                        ),
                                        timeout=30_000,
                                    ) as response_info:
                                        unhide.click()
                                    self._verify_proshop_hidden_state_response(
                                        response_info.value, {next_pid}
                                    )
                                    row_outcome = MutationOutcome.verified_ok(
                                        remote_listing_id=next_pid,
                                        detail=(
                                            "번개장터 숨김해제 응답의 ok 및 "
                                            "대상 PID를 확인했습니다."
                                        ),
                                        metadata={
                                            "dialog_accepted": dialog_accepted,
                                            "api_verified": True,
                                        },
                                    )
                                except Exception as exc:
                                    row_outcome = MutationOutcome.quarantine_reconcile(
                                        remote_listing_id=next_pid,
                                        error_detail=(
                                            "번개장터 숨김해제 "
                                            f"{'후' if attempted else '전'} 확인 실패: {exc}"
                                        ),
                                        forensic_bundle=self._mutation_forensics(
                                            "bunjang_manage_batch_mutation_failed"
                                        ),
                                        metadata={"mutation_attempted": attempted},
                                    )
                                finally:
                                    if row_listener is not None and hasattr(
                                        page, "remove_listener"
                                    ):
                                        page.remove_listener("dialog", row_listener)

                                completed_pids.add(next_pid)
                                page_outcome = {listing.listing_id: row_outcome}
                                if page_callback is not None:
                                    try:
                                        override = page_callback((listing,), page_outcome)
                                        if override is not None:
                                            page_outcome.update(override)
                                    except Exception as exc:
                                        page_outcome[listing.listing_id] = (
                                            MutationOutcome.quarantine_reconcile(
                                                remote_listing_id=next_pid,
                                                error_detail=(
                                                    "숨김해제 API는 확인했으나 "
                                                    "원장 커밋에 실패했습니다: "
                                                    f"{exc}"
                                                ),
                                                forensic_bundle=self._mutation_forensics(
                                                    "bunjang_manage_batch_mutation_failed"
                                                ),
                                                metadata={"mutation_attempted": True},
                                            )
                                        )
                                outcomes.update(page_outcome)
                            previous_signature = None
                            continue

                        page_listings = [by_pid[pid] for pid, _row in current_rows]
                        page_pids = [pid for pid, _row in current_rows]
                        page_outcomes: dict[str, MutationOutcome] = {}
                        attempted = False
                        try:
                            if hidden:
                                target_ids = set(page_pids)
                                self._select_only_state_rows(page, columns, target_ids)
                                action = page.locator(action_selector)
                                self._wait_for_proshop_action_enabled(page, action)
                                if hasattr(page, "on"):

                                    def accept_confirm(dialog: Any) -> None:
                                        nonlocal dialog_accepted
                                        if str(getattr(dialog, "type", "")) == "confirm":
                                            dialog.accept()
                                            dialog_accepted = True
                                        else:
                                            dialog.dismiss()

                                    listener = accept_confirm
                                    page.on("dialog", listener)
                                attempted = True
                                expect_response = getattr(page, "expect_response", None)
                                if not callable(expect_response):
                                    raise RuntimeError("상품숨김 API 응답을 검증할 수 없습니다.")

                                def matches_hide_response(
                                    response: Any, expected_ids: set[str] = target_ids
                                ) -> bool:
                                    return self._is_proshop_hidden_state_response(
                                        response, expected_ids, hidden=True
                                    )

                                with expect_response(
                                    matches_hide_response,
                                    timeout=30_000,
                                ) as response_info:
                                    action.click()
                                    confirm = page.get_by_role(
                                        "button",
                                        name=PROSHOP_HIDE_CONFIRM_LABEL,
                                        exact=True,
                                    )
                                    confirm.first.wait_for(state="visible", timeout=5_000)
                                    if confirm.count() != 1:
                                        raise RuntimeError(
                                            "상품숨김 확인 모달의 실제 숨기기 버튼을 "
                                            "정확히 하나 찾지 못했습니다."
                                        )
                                    confirm.click()
                                self._verify_proshop_hidden_state_response(
                                    response_info.value, target_ids
                                )
                            else:
                                target_ids = set(page_pids)
                                self._select_only_state_rows(page, columns, target_ids)
                                action = page.locator(action_selector)
                                self._wait_for_proshop_action_enabled(page, action)
                                expect_response = getattr(page, "expect_response", None)
                                if not callable(expect_response):
                                    raise RuntimeError("상품 삭제 API 응답을 검증할 수 없습니다.")
                                attempted = True
                                with expect_response(
                                    lambda response, expected_ids=target_ids: (
                                        self._is_proshop_delete_response(response, expected_ids)
                                    ),
                                    timeout=30_000,
                                ) as response_info:
                                    action.click()
                                    confirm = page.get_by_role(
                                        "button",
                                        name=PROSHOP_DELETE_CONFIRM_LABEL,
                                        exact=True,
                                    )
                                    confirm.first.wait_for(state="visible", timeout=5_000)
                                    if confirm.count() != 1:
                                        raise RuntimeError(
                                            "상품 삭제 확인 모달의 실제 확인 버튼을 "
                                            "정확히 하나 찾지 못했습니다."
                                        )
                                    confirm.click()
                                    delete_confirmation_clicked = True
                                self._verify_proshop_delete_response(response_info.value)
                                self._wait_for_proshop_delete_modal_closed(page)

                            destination_filter = (
                                ALL_HIDDEN_STATUS_LABEL
                                if delete
                                else HIDDEN_STATUS_LABEL
                                if hidden
                                else UNHIDDEN_STATUS_LABEL
                            )
                            self._select_manage_hidden_filter(page, destination_filter)
                            if delete:
                                _states, found_ids = self._scan_proshop_pid_states(page, target_ids)
                                verified_ids = target_ids.difference(found_ids)
                            else:
                                states, found_ids = self._scan_proshop_pid_states(page, target_ids)
                                expected_state = "hidden" if hidden else "visible"
                                verified_ids = {
                                    pid
                                    for pid in target_ids
                                    if pid in found_ids and states.get(pid) == expected_state
                                }
                            for listing in page_listings:
                                pid = listing.remote_listing_id or ""
                                if pid in verified_ids:
                                    page_outcomes[listing.listing_id] = MutationOutcome.verified_ok(
                                        remote_listing_id=pid,
                                        detail=(
                                            f"번개장터 일괄 {action_label} API 응답과 "
                                            "대상 PID 행 상태를 확인했습니다."
                                        ),
                                        metadata={
                                            "dialog_accepted": dialog_accepted,
                                            "confirmation_clicked": (delete_confirmation_clicked),
                                            "api_verified": hidden is not None or delete,
                                        },
                                    )
                                else:
                                    page_outcomes[listing.listing_id] = (
                                        MutationOutcome.quarantine_reconcile(
                                            remote_listing_id=pid,
                                            error_detail=(
                                                f"번개장터 일괄 {action_label} 후 "
                                                "API/DOM 상태를 확인하지 못했습니다."
                                            ),
                                            forensic_bundle=self._mutation_forensics(
                                                "bunjang_manage_batch_mutation_failed"
                                            ),
                                            metadata={"mutation_attempted": attempted},
                                        )
                                    )
                            self._select_manage_hidden_filter(page, source_filter)
                        except Exception as exc:
                            for listing in page_listings:
                                pid = listing.remote_listing_id or ""
                                page_outcomes[listing.listing_id] = (
                                    MutationOutcome.quarantine_reconcile(
                                        remote_listing_id=pid,
                                        error_detail=(
                                            f"번개장터 일괄 {action_label} "
                                            f"{'후' if attempted else '전'} 확인 실패: {exc}"
                                        ),
                                        forensic_bundle=self._mutation_forensics(
                                            "bunjang_manage_batch_mutation_failed"
                                        ),
                                        metadata={"mutation_attempted": attempted},
                                    )
                                )
                        finally:
                            if (
                                listener is not None
                                and page is not None
                                and hasattr(page, "remove_listener")
                            ):
                                page.remove_listener("dialog", listener)
                                listener = None

                        if page_callback is not None and page_outcomes:
                            override = page_callback(page_listings, page_outcomes)
                            if override is not None:
                                page_outcomes.update(override)
                        outcomes.update(page_outcomes)
                        completed_pids.update(
                            listing.remote_listing_id or "" for listing in page_listings
                        )
                        previous_signature = None
                        continue

                    if used_title_search:
                        continue
                    page_signature = tuple(signature)
                    total, _start, end, counter_text = counter
                    if end >= total:
                        break
                    if not page_signature or page_signature == previous_signature:
                        raise RuntimeError(
                            "상품 관리 페이지가 반복되어 일괄 PID 검색을 중단했습니다."
                        )
                    previous_signature = page_signature
                    self._advance_manage_page(page, counter_text)
                    page_number += 1

                # Requested PIDs not found before any action are ordinary misses;
                # callers must not quarantine these rows.
                for pid, listing in by_pid.items():
                    if pid not in completed_pids:
                        outcomes[listing.listing_id] = MutationOutcome(
                            succeeded=False,
                            verified=False,
                            remote_listing_id=pid,
                            error_detail=(
                                f"{source_filter} 목록에서 상품번호 {pid}를 찾지 못했습니다."
                            ),
                            metadata={"mutation_attempted": False, "pid_not_found": True},
                        )
        except Exception as exc:
            for pid, listing in by_pid.items():
                if pid not in outcomes:
                    outcomes[listing.listing_id] = MutationOutcome(
                        succeeded=False,
                        verified=False,
                        remote_listing_id=pid,
                        error_detail=f"번개장터 일괄 {action_label} 전 확인 실패: {exc}",
                        forensic_bundle=self._mutation_forensics(
                            "bunjang_manage_batch_mutation_failed"
                        ),
                        metadata={"mutation_attempted": False},
                    )
        finally:
            if listener is not None and page is not None and hasattr(page, "remove_listener"):
                page.remove_listener("dialog", listener)
        return outcomes

    def _change_hidden_state(
        self,
        listing: ChannelListing,
        *,
        delete: bool = False,
    ) -> MutationOutcome:
        outcome = self._change_listing_state_batch(
            (listing,),
            hidden=None if delete else False,
            delete=delete,
            page_callback=None,
        ).get(
            listing.listing_id,
            MutationOutcome.quarantine_reconcile(
                remote_listing_id=listing.remote_listing_id,
                error_detail=(
                    "번개장터 원격 삭제 결과를 확인하지 못했습니다."
                    if delete
                    else "번개장터 숨김해제 결과를 확인하지 못했습니다."
                ),
                metadata={"mutation_attempted": False},
            ),
        )
        return outcome

    @classmethod
    def _select_manage_hidden_filter(cls, page: Any, label: str) -> bool:
        options = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR)
        option = options.filter(has=page.get_by_text(label, exact=True))
        if option.count() != 1:
            raise RuntimeError(
                f"실제 상품 관리 화면의 숨김상태 '{label}' 선택지를 찾지 못했습니다."
            )
        if option.get_attribute("data-selected") != "true":
            option.click()
        search_button = page.get_by_role("button", name="검색하기", exact=True)
        if search_button.count() != 1:
            raise RuntimeError("실제 상품 관리 화면의 검색하기 버튼을 찾지 못했습니다.")
        search_button.click()
        return cls._wait_for_manage_search_results(page)

    @classmethod
    def _search_manage_product_title(cls, page: Any, title: str) -> bool:
        """Use title as a bounded prefilter; callers still match exact PID."""
        title_input = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
        if title_input.count() != 1:
            raise RuntimeError("프로상점 상품명 검색 입력칸을 정확히 하나 찾지 못했습니다.")
        title_input.fill(title)
        search_button = page.get_by_role("button", name="검색하기", exact=True)
        if search_button.count() != 1:
            raise RuntimeError("프로상점 검색하기 버튼을 정확히 하나 찾지 못했습니다.")
        before_counter = cls._manage_page_counter(page)
        before_first_pid = cls._manage_first_pid(page)
        search_button.click()
        if not cls._wait_for_manage_title_search_results(
            page,
            before_counter=before_counter,
            before_first_pid=before_first_pid,
        ):
            return False
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        counter = cls._manage_page_counter(page)
        total_matches = counter[0] if counter is not None else rows.count()
        return 1 <= rows.count() <= 20 and total_matches <= 20

    @classmethod
    def _clear_manage_product_title_search(cls, page: Any) -> None:
        title_input = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
        if title_input.count() != 1:
            raise RuntimeError("프로상점 상품명 검색 입력칸을 비우지 못했습니다.")
        title_input.fill("")
        search_button = page.get_by_role("button", name="검색하기", exact=True)
        if search_button.count() != 1:
            raise RuntimeError("프로상점 검색하기 버튼을 정확히 하나 찾지 못했습니다.")
        before_counter = cls._manage_page_counter(page)
        before_first_pid = cls._manage_first_pid(page)
        search_button.click()
        cls._wait_for_manage_title_search_results(
            page,
            before_counter=before_counter,
            before_first_pid=before_first_pid,
        )

    @classmethod
    def _wait_for_manage_title_search_results(
        cls,
        page: Any,
        *,
        before_counter: tuple[int, int, int, str] | None,
        before_first_pid: str | None,
    ) -> bool:
        started_at = time.monotonic()
        deadline = started_at + 15.0
        stable_after = started_at + 1.2
        # A button click can leave the old table attached while the server request
        # is in flight. Do not inspect that stale table immediately.
        page.wait_for_timeout(400)
        previous_snapshot: tuple[object, ...] | None = None
        stable_observations = 0
        while time.monotonic() < deadline:
            try:
                body = str(page.locator("body").inner_text())
            except Exception:
                body = ""
            if cls._is_empty_manage_result(body):
                cls._ensure_manage_edit_mode(page)
                return False
            try:
                after_counter = cls._manage_page_counter(page)
                after_first_pid = cls._manage_first_pid(page)
                row_count = page.locator(MANAGE_ROWS_SELECTOR).count()
            except Exception:
                after_counter = None
                after_first_pid = None
                row_count = 0

            changed = (
                after_counter != before_counter
                or after_first_pid != before_first_pid
            )
            if changed and row_count > 0:
                cls._ensure_manage_edit_mode(page)
                return True

            snapshot = (after_counter, after_first_pid, row_count)
            if row_count > 0 and time.monotonic() >= stable_after:
                if snapshot == previous_snapshot:
                    stable_observations += 1
                else:
                    previous_snapshot = snapshot
                    stable_observations = 1
                # Identical single-result searches do not change either marker;
                # require a real stabilization period before accepting them.
                if stable_observations >= 2:
                    cls._ensure_manage_edit_mode(page)
                    return True
            else:
                previous_snapshot = snapshot if row_count > 0 else None
                stable_observations = 0
            page.wait_for_timeout(200)
        raise RuntimeError("상품명 검색 결과가 15초 안에 표시되지 않았습니다.")

    @classmethod
    def _manage_first_pid(cls, page: Any) -> str | None:
        """Read the current first row PID, tolerating transient detached DOMs."""
        try:
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            if rows.count() == 0:
                return None
            columns = cls._manage_columns(page)
            pid = (
                rows.first.locator(MANAGE_CELLS_SELECTOR)
                .nth(columns["상품번호"])
                .inner_text()
            )
            return str(pid).strip()
        except Exception:
            return None

    @staticmethod
    def _ensure_manage_edit_mode(page: Any) -> None:
        exit_button = page.get_by_role(
            "button", name=EDIT_MODE_EXIT_LABEL, exact=True
        )
        if exit_button.count() == 1:
            return
        edit_button = page.get_by_role("button", name=EDIT_MODE_LABEL, exact=True)
        if edit_button.count() != 1:
            raise RuntimeError("검색 결과 갱신 후 편집모드 상태를 확인하지 못했습니다.")
        if not edit_button.is_enabled():
            return
        edit_button.click()
        BunjangAdapter._wait_for_edit_mode(page)

    @staticmethod
    def _wait_for_manage_search_results(page: Any) -> bool:
        """Return False immediately for a stable empty filter; otherwise await rows."""
        page.wait_for_timeout(400)
        headers = page.locator(MANAGE_HEADERS_SELECTOR)
        first_header = getattr(headers, "first", headers)
        deadline = time.monotonic() + 15.0
        header_visible = False
        while time.monotonic() < deadline:
            body = str(page.locator("body").inner_text())
            if BunjangAdapter._is_empty_manage_result(body):
                return False
            is_visible = getattr(first_header, "is_visible", None)
            try:
                header_visible = (
                    bool(is_visible())
                    if callable(is_visible)
                    else first_header.count() > 0
                )
            except Exception:
                header_visible = False
            if header_visible:
                break
            page.wait_for_timeout(200)
        if not header_visible:
            try:
                table_count = page.locator(MANAGE_TABLE_SELECTOR).count()
            except Exception:
                table_count = -1
            raise RuntimeError(
                "검색 후 상품 테이블 헤더 또는 빈 결과 문구를 15초 안에 확인하지 못했습니다 "
                f"(table_count={table_count})."
            )

        previous: tuple[str, ...] | None = None
        stable_observations = 0
        while time.monotonic() < deadline:
            body = str(page.locator("body").inner_text())
            if BunjangAdapter._is_empty_manage_result(body):
                return False
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            first_row = getattr(rows, "first", rows)
            is_visible = getattr(first_row, "is_visible", None)
            try:
                rows_visible = rows.count() > 0 and (
                    bool(is_visible()) if callable(is_visible) else True
                )
            except Exception:
                rows_visible = False
            if rows_visible:
                header_visible = True
                marker = (
                    "rows",
                    *(
                        str(rows.nth(index).inner_text()).strip()
                        for index in range(rows.count())
                    ),
                )
            else:
                marker = None
            if marker is not None and marker == previous:
                stable_observations += 1
                if stable_observations >= 2:
                    return True
            elif marker is not None:
                previous = marker
                stable_observations = 0
            else:
                previous = None
                stable_observations = 0
            page.wait_for_timeout(200)
        raise RuntimeError(
            "검색 후 상품 행 또는 빈 결과 문구가 안정적으로 렌더링되지 않았습니다."
        )

    @staticmethod
    def _is_empty_manage_result(body: str) -> bool:
        return "데이터가 존재하지 않습니다" in body or bool(
            re.search(r"총\s*0개(?:\s*중)?", body)
        )

    @classmethod
    def _find_manage_row_across_pages(cls, page: Any, remote_id: str) -> Any | None:
        pagination_supported = callable(getattr(page, "evaluate", None))
        previous_signature: tuple[str, ...] | None = None
        for page_number in range(MAX_MANAGE_PAGES):
            if page.locator(MANAGE_TABLE_SELECTOR).count() == 0:
                body = page.locator("body").inner_text()
                if "데이터가 존재하지 않습니다" in body or "총 0개" in body:
                    return None
                raise RuntimeError("상품 관리 목록 테이블을 확인하지 못했습니다.")
            counter = cls._manage_page_counter(page) if pagination_supported else None
            if pagination_supported:
                if counter is None:
                    raise RuntimeError(
                        "상품 관리 화면의 페이지 범위 정보를 확인하지 못했습니다."
                    )
                cls._wait_for_manage_page_rows(page, counter)
            columns = cls._manage_columns(page)
            row = cls._find_manage_row(page, remote_id, columns)
            if row is not None:
                return row
            if not pagination_supported:
                return None
            if counter is None:
                raise RuntimeError("상품 관리 화면의 페이지 범위 정보를 확인하지 못했습니다.")
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            signature = tuple(
                rows.nth(index)
                .locator(MANAGE_CELLS_SELECTOR)
                .nth(columns["상품번호"])
                .inner_text()
                .strip()
                for index in range(rows.count())
            )
            total, _start, end, counter_text = counter
            if end >= total:
                return None
            if not signature or signature == previous_signature:
                raise RuntimeError("상품 관리 페이지가 반복되어 PID 검색을 중단했습니다.")
            previous_signature = signature
            cls._advance_manage_page(page, counter_text)
            if page_number == MAX_MANAGE_PAGES - 1:
                raise RuntimeError("상품 관리 PID 검색이 페이지 안전 한도에 도달했습니다.")
        return None

    def sync_sold(self, active_listings: Sequence[ChannelListing] = ()) -> tuple[SoldSignal, ...]:
        """Detect recent sales from the authenticated Proshop ordering API."""
        self._last_sync_sold_stats = {"scanned_pages": 0, "scanned_rows": 0}
        targets = [
            listing
            for listing in active_listings
            if listing.channel_code == self.channel_code
            and listing.account_id == self.account_id
            and listing.listing_status in {ListingStatus.ACTIVE, ListingStatus.DELISTED}
        ]
        if not targets:
            return ()

        with self.transport.acquire_session("bunjang_sync_sold"):
            self.transport.ensure_single_tab()
            page = self._acquire_page()
            response_box: list[Any] = []

            def capture_orders_response(response: Any) -> None:
                parsed = urlsplit(str(getattr(response, "url", "")))
                request = getattr(response, "request", None)
                if (
                    parsed.hostname == urlsplit(BUNJANG_ORDERING_API_ORIGIN).hostname
                    and parsed.path == BUNJANG_ORDERING_API_PATH
                    and request is not None
                    and str(getattr(request, "method", "GET")).upper() == "GET"
                    and bool(getattr(response, "ok", False))
                ):
                    response_box.append(response)

            listener_attached = callable(getattr(page, "on", None))
            if listener_attached:
                page.on("response", capture_orders_response)
            try:
                page_url = urlsplit(str(getattr(page, "url", "")))
                ordering_url = urlsplit(BUNJANG_ORDERING_URL)
                if page_url.hostname != ordering_url.hostname or page_url.path.rstrip(
                    "/"
                ) != ordering_url.path.rstrip("/"):
                    page.goto(BUNJANG_ORDERING_URL)
                else:
                    reload_page = getattr(page, "reload", None)
                    if callable(reload_page):
                        reload_page(wait_until="domcontentloaded", timeout=30_000)

                deadline = time.monotonic() + 20.0
                while not response_box and time.monotonic() < deadline:
                    page.wait_for_timeout(100)
                if not response_box:
                    raise TimeoutError(
                        "주문 관리 화면의 실제 판매주문 API 응답을 확인하지 못했습니다."
                    )
                first_response = response_box[0]
                try:
                    first_payload = first_response.json()
                except Exception as exc:
                    raise RuntimeError("주문 관리 API JSON을 읽지 못했습니다.") from exc
                if not isinstance(first_payload, Mapping):
                    raise RuntimeError("주문 관리 API 응답 구조가 올바르지 않습니다.")
                first_rows = first_payload.get("data")
                if not isinstance(first_rows, list):
                    raise RuntimeError("주문 관리 API의 data 목록을 확인하지 못했습니다.")
                if not first_rows:
                    return ()

                request = first_response.request
                all_headers = getattr(request, "all_headers", None)
                request_headers = (
                    all_headers() if callable(all_headers) else getattr(request, "headers", {})
                )
                token = (
                    request_headers.get(BUNJANG_ORDERING_AUTH_HEADER)
                    if isinstance(request_headers, Mapping)
                    else None
                )
                if not isinstance(token, str) or not token:
                    raise RuntimeError("실제 주문 관리 요청의 인증 헤더를 확인하지 못했습니다.")
                query = parse_qs(urlsplit(str(first_response.url)).query)
                sort_value = query.get("sort", [BUNJANG_ORDERING_API_SORT])[0]
                if sort_value != BUNJANG_ORDERING_API_SORT:
                    raise RuntimeError("실제 주문 관리 API 정렬 계약이 예상한 최신순과 다릅니다.")

                fetched = page.evaluate(
                    """async ({origin, path, sort, token, first}) => {
                      const all = [];
                      const totalPages = Number(first.totalPages || 0);
                      if (totalPages > 100) throw new Error('주문 API 페이지 안전 한도 초과');
                      for (let page = 1; page < totalPages; page += 1) {
                        const url = new URL(path, origin);
                        url.searchParams.set('page', String(page));
                        url.searchParams.set('sort', sort);
                        const controller = new AbortController();
                        const timer = window.setTimeout(() => controller.abort(), 15000);
                        const response = await fetch(url.href, {
                          method: 'GET', credentials: 'include',
                          headers: {'x-bun-auth-token': token, 'accept': 'application/json'},
                          signal: controller.signal
                        });
                        window.clearTimeout(timer);
                        if (!response.ok) throw new Error(`주문 API HTTP ${response.status}`);
                        const payload = await response.json();
                        if (!payload || !Array.isArray(payload.data)) {
                          throw new Error('주문 API 페이지 data 구조 오류');
                        }
                        all.push(...payload.data);
                      }
                      return {orders: all, pages: Math.max(totalPages, 1)};
                    }""",
                    {
                        "origin": BUNJANG_ORDERING_API_ORIGIN,
                        "path": BUNJANG_ORDERING_API_PATH,
                        "sort": sort_value,
                        "token": token,
                        "first": {"totalPages": first_payload.get("totalPages", 1)},
                    },
                )
                if not isinstance(fetched, Mapping) or not isinstance(fetched.get("orders"), list):
                    raise RuntimeError("주문 관리 페이지 조회 결과 형식이 올바르지 않습니다.")
                orders = [*first_rows, *fetched["orders"]]
                self._last_sync_sold_stats = {
                    "scanned_pages": int(fetched.get("pages", 0)),
                    "scanned_rows": len(orders),
                }
                if not orders:
                    return ()

                by_remote_id: dict[str, list[ChannelListing]] = {}
                by_title_price: dict[tuple[str, int], list[ChannelListing]] = {}
                for listing in targets:
                    if listing.remote_listing_id:
                        by_remote_id.setdefault(listing.remote_listing_id, []).append(listing)
                    title = normalize_exact_match_title(
                        listing.channel_payload.get("bunjang_remote_title")
                        or listing.channel_payload.get("title")
                    )
                    if not title:
                        continue
                    prices = {
                        listing.listed_price_krw,
                        listing.channel_payload.get("bunjang_remote_price_krw"),
                    }
                    for price in prices:
                        if isinstance(price, int) and not isinstance(price, bool) and price > 0:
                            by_title_price.setdefault((title, price), []).append(listing)

                cutoff = (datetime.now(KST).date() - timedelta(days=7)).isoformat()
                accepted_statuses = {
                    re.sub(r"\s+", "", status) for status in BUNJANG_ORDERING_SOLD_STATUSES
                }
                signals: list[SoldSignal] = []
                seen_orders: set[tuple[str, str]] = set()
                for order_record in orders:
                    if not isinstance(order_record, Mapping):
                        continue
                    order = order_record.get("order")
                    order = order if isinstance(order, Mapping) else {}
                    payment = order_record.get("payment")
                    payment = payment if isinstance(payment, Mapping) else {}
                    paid_at = payment.get("setlDoneDateTime")
                    order_date = order.get("orderDoneDateTime")
                    sale_date = self._proshop_date(paid_at) or self._proshop_date(order_date)
                    if sale_date is None or sale_date < cutoff:
                        continue
                    product = order_record.get("product")
                    product = product if isinstance(product, Mapping) else {}
                    raw_items = order_record.get("items")
                    items = raw_items if isinstance(raw_items, list) and raw_items else [{}]
                    for raw_item in items:
                        item = raw_item if isinstance(raw_item, Mapping) else {}
                        status = str(
                            item.get("orderStatusLabel") or order.get("orderStatusLabel") or ""
                        ).strip()
                        if re.sub(r"\s+", "", status) not in accepted_statuses:
                            continue
                        remote_value = item.get("pid") or product.get("id")
                        if remote_value is None:
                            continue
                        remote_id = str(remote_value).strip()
                        if not remote_id:
                            continue
                        title = str(item.get("name") or product.get("name") or "").strip()
                        price_value = item.get("price")
                        if not isinstance(price_value, int) or isinstance(price_value, bool):
                            price_value = product.get("price")
                        if (
                            not isinstance(price_value, int)
                            or isinstance(price_value, bool)
                            or price_value <= 0
                        ):
                            continue

                        candidates = by_remote_id.get(remote_id, [])
                        matched = candidates[0] if len(candidates) == 1 else None
                        if matched is None and title:
                            fallback = [
                                listing
                                for listing in by_title_price.get(
                                    (normalize_exact_match_title(title), price_value), []
                                )
                                if not listing.remote_listing_id
                                or listing.remote_listing_id == remote_id
                            ]
                            if len(fallback) == 1:
                                matched = fallback[0]
                        if matched is None:
                            continue
                        order_id = str(order.get("id") or "")
                        signal_key = (order_id, remote_id)
                        if signal_key in seen_orders:
                            continue
                        seen_orders.add(signal_key)
                        signals.append(
                            SoldSignal(
                                channel_code=self.channel_code,
                                account_id=self.account_id,
                                remote_listing_id=remote_id,
                                final_sold_price_krw=price_value,
                                sku_id=matched.sku_id,
                                remote_url=matched.remote_url
                                or f"https://m.bunjang.co.kr/products/{remote_id}",
                                price_source="ORDER_API_ITEM_PRICE",
                                raw_metadata={
                                    "order_id": order_id,
                                    "title": title,
                                    "status": status,
                                    "price_krw": price_value,
                                    "paid_at": paid_at,
                                    "order_date": order_date,
                                    "product_id": remote_id,
                                },
                            )
                        )
                return tuple(signals)
            finally:
                if listener_attached and callable(getattr(page, "remove_listener", None)):
                    page.remove_listener("response", capture_orders_response)

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        """Keep legacy delists on the same batch hidden-state SSOT as studio actions."""
        outcomes = self.set_listings_hidden_batch((listing,), hidden=True)
        outcome = outcomes.get(
            listing.listing_id,
            MutationOutcome.quarantine_reconcile(
                remote_listing_id=listing.remote_listing_id,
                error_detail=(
                    "번개장터 단건 상품숨김 배치 결과를 확인하지 못했습니다. "
                    f"reason={reason}"
                ),
                metadata={"mutation_attempted": False, "reason": reason},
            ),
        )
        if reason:
            outcome = replace(outcome, metadata={**outcome.metadata, "reason": reason})
        return outcome

    @staticmethod
    def _is_manage_url(url: str) -> bool:
        actual = urlsplit(url)
        target = urlsplit(BUNJANG_MANAGE_URL)
        return (
            actual.scheme == target.scheme
            and actual.netloc.casefold() == target.netloc.casefold()
            and actual.path.rstrip("/") == target.path.rstrip("/")
        )

    @staticmethod
    def _parse_krw(value: str) -> int:
        digits = re.sub(r"\D", "", value)
        if not digits:
            raise ValueError(f"가격을 정수 원화로 읽지 못했습니다: {value!r}")
        return int(digits)

    @staticmethod
    def _row_input_value(row: Any, selector: str) -> str:
        locator = row.locator(selector)
        if locator.count() != 1:
            raise RuntimeError(f"대상 행에서 입력값을 정확히 하나 확인하지 못했습니다: {selector}")
        return str(locator.input_value()).strip()

    @staticmethod
    def _manage_columns(page: Any) -> dict[str, int]:
        if page.locator(MANAGE_TABLE_SELECTOR).count() != 1:
            raise RuntimeError("번개장터 상품 관리 테이블을 정확히 하나 확인하지 못했습니다.")
        headers = page.locator(MANAGE_HEADERS_SELECTOR)
        labels = [headers.nth(index).inner_text().strip() for index in range(headers.count())]
        required = ("상품번호", "상품명", "가격", "판매상태")
        if any(labels.count(label) != 1 for label in required):
            raise RuntimeError(f"번개장터 관리 테이블 열 제목이 DOM 계약과 다릅니다: {labels!r}")
        columns = {label: labels.index(label) for label in required}
        optional = (
            "조회수",
            "상품 등록일",
            "상품 수정일",
            PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
        )
        columns.update(
            {label: labels.index(label) for label in optional if labels.count(label) == 1}
        )
        return columns

    @staticmethod
    def _manage_cell_value(cell: Any) -> str:
        controls = cell.locator("input")
        if controls.count() == 1:
            return str(controls.input_value()).strip()
        return str(cell.inner_text()).strip()

    @staticmethod
    def _proshop_date(value: object) -> str | None:
        """Normalize the live Proshop/API date to the table's Korean calendar date."""
        text = str(value or "").strip()
        if not text:
            return None
        match = re.fullmatch(r"(\d{4})[./-](\d{2})[./-](\d{2})", text)
        if match:
            return f"{match.group(1)}-{match.group(2)}-{match.group(3)}"
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(KST).date().isoformat()

    @classmethod
    def _read_proshop_listing_row(
        cls,
        row: Any,
        columns: Mapping[str, int],
        api_record: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Read the stable PID/title/price/metrics snapshot for one live row."""
        cells = row.locator(MANAGE_CELLS_SELECTOR)
        remote_id = str(
            cells.nth(columns["상품번호"]).inner_text()
        ).strip()
        title = cls._manage_cell_value(cells.nth(columns["상품명"]))
        price_text = cls._manage_cell_value(cells.nth(columns["가격"]))
        remote_price: int | None = None
        api_price = api_record.get("price") if api_record is not None else None
        if isinstance(api_price, int) and not isinstance(api_price, bool) and api_price >= 0:
            remote_price = api_price
        elif price_text:
            try:
                remote_price = cls._parse_krw(price_text)
            except ValueError:
                remote_price = None
        api_title = api_record.get("name") if api_record is not None else None
        if isinstance(api_title, str) and api_title.strip():
            title = api_title.strip()

        views: int | None = None
        api_views = api_record.get("viewCount") if api_record is not None else None
        if isinstance(api_views, int) and not isinstance(api_views, bool) and api_views >= 0:
            views = api_views
        elif "조회수" in columns:
            view_text = cls._manage_cell_value(cells.nth(columns["조회수"]))
            digits = re.sub(r"\D", "", view_text)
            views = int(digits) if digits else None

        likes: int | None = None
        if api_record is not None:
            for key in ("favoriteCount", "likeCount", "zzimCount", "wishCount"):
                api_likes = api_record.get(key)
                if (
                    isinstance(api_likes, int)
                    and not isinstance(api_likes, bool)
                    and api_likes >= 0
                ):
                    likes = api_likes
                    break

        registered = cls._proshop_date(
            api_record.get("createdAt")
            if api_record is not None and api_record.get("createdAt")
            else cls._manage_cell_value(cells.nth(columns["상품 등록일"]))
            if "상품 등록일" in columns
            else ""
        )
        modified = cls._proshop_date(
            api_record.get("modifiedAt")
            if api_record is not None and api_record.get("modifiedAt")
            else cls._manage_cell_value(cells.nth(columns["상품 수정일"]))
            if "상품 수정일" in columns
            else ""
        )
        if PROSHOP_HIDDEN_ACTION_COLUMN_LABEL in columns:
            hidden = cls._row_hidden_action(row, columns) == "hidden"
        else:
            api_hidden = api_record.get("isHidden") if api_record is not None else None
            hidden = api_hidden if isinstance(api_hidden, bool) else False
        return {
            "remote_listing_id": remote_id,
            "bunjang_remote_title": title,
            "bunjang_remote_price_krw": remote_price,
            "bunjang_hidden": hidden,
            "bunjang_registered_at": registered,
            "bunjang_modified_at": modified,
            "bunjang_views": views,
            "bunjang_likes": likes,
            "sale_status": cls._manage_cell_value(
                cells.nth(columns["판매상태"])
            ),
        }

    @staticmethod
    def _capture_proshop_products_response(
        response: Any, records: dict[str, dict[str, Any]]
    ) -> None:
        if (
            str(getattr(getattr(response, "request", None), "method", "")).upper()
            != "GET"
            or urlsplit(str(getattr(response, "url", ""))).path
            != PROSHOP_PRODUCTS_API_PATH
        ):
            return
        try:
            payload = response.json()
        except Exception:
            return
        rows = payload.get("data") if isinstance(payload, Mapping) else None
        if not isinstance(rows, list):
            return
        for item in rows:
            if not isinstance(item, Mapping) or item.get("pid") is None:
                continue
            records[str(item["pid"])] = dict(item)

    def sync_proshop_listings(self) -> dict[str, Any]:
        """Read all live rows and metrics from Proshop's current list once."""
        with self.transport.acquire_session("bunjang_sync_proshop_listings"):
            self.transport.ensure_single_tab()
            page = self._acquire_page()
            if not self._is_manage_url(page.url):
                page.goto(BUNJANG_MANAGE_URL)
            self._wait_for_hidden_status_filter(page)
            date_range_all = page.locator(PROSHOP_ALL_DATE_RANGE_SELECTOR)
            if date_range_all.count() != 1:
                raise RuntimeError("프로상점 조회기간 전체 옵션을 확인하지 못했습니다.")
            date_range_all.click()
            title = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
            if title.count() != 1:
                raise RuntimeError("프로상점 상품명 검색 입력칸을 찾지 못했습니다.")
            title.fill("")
            api_records: dict[str, dict[str, Any]] = {}

            def api_listener(response: Any) -> None:
                self._capture_proshop_products_response(response, api_records)

            listener_attached = callable(getattr(page, "on", None))
            if listener_attached:
                page.on("response", api_listener)
            try:
                if not self._select_manage_hidden_filter(page, ALL_HIDDEN_STATUS_LABEL):
                    return {"listings": [], "scanned_pages": 0, "scanned_rows": 0}
                columns = self._manage_columns(page)
                products: list[dict[str, Any]] = []
                seen_pids: set[str] = set()
                previous_signature: tuple[str, ...] | None = None
                scanned_pages = 0
                scanned_rows = 0
                for page_number in range(MAX_MANAGE_PAGES):
                    scanned_pages += 1
                    counter = self._manage_page_counter(page)
                    if counter is None:
                        raise RuntimeError("실시간 번개 목록의 페이지 범위를 읽지 못했습니다.")
                    self._wait_for_manage_page_rows(page, counter)
                    rows = page.locator(MANAGE_ROWS_SELECTOR)
                    page_signature: list[str] = []
                    for index in range(rows.count()):
                        row = rows.nth(index)
                        snapshot = self._read_proshop_listing_row(
                            row,
                            columns,
                            api_records.get(self._manage_row_id(row, columns)),
                        )
                        pid = str(snapshot["remote_listing_id"])
                        if not pid:
                            continue
                        page_signature.append(pid)
                        scanned_rows += 1
                        if pid not in seen_pids:
                            products.append(snapshot)
                            seen_pids.add(pid)
                    total, _start, end, counter_text = counter
                    signature = tuple(page_signature)
                    if end >= total:
                        break
                    if not signature or signature == previous_signature:
                        raise RuntimeError("실시간 번개 목록 페이지가 반복되었습니다.")
                    previous_signature = signature
                    self._advance_manage_page(page, counter_text)
                    if page_number == MAX_MANAGE_PAGES - 1:
                        raise RuntimeError(
                            "실시간 번개 목록 스캔이 페이지 안전 한도에 도달했습니다."
                        )
                return {
                    "listings": products,
                    "scanned_pages": scanned_pages,
                    "scanned_rows": scanned_rows,
                }
            finally:
                if listener_attached and callable(
                    getattr(page, "remove_listener", None)
                ):
                    page.remove_listener("response", api_listener)

    @classmethod
    def _managed_product_rows(
        cls, page: Any, *, wait_for_rows: bool = False, max_rows: int | None = None
    ) -> list[tuple[str, str, int]] | None:
        """Read exact seller IDs/title/prices; ``None`` only for minimal test doubles."""
        if max_rows is not None and max_rows < 0:
            raise ValueError("max_rows must be >= 0")
        if not callable(getattr(page, "goto", None)) or not callable(
            getattr(page, "wait_for_selector", None)
        ):
            return None
        if max_rows == 0:
            return []
        page.goto(BUNJANG_MANAGE_URL)
        table = page.locator(MANAGE_TABLE_SELECTOR)
        table_wait = getattr(table, "wait_for", None)
        if callable(table_wait):
            table_wait(state="visible", timeout=15_000)
        headers = page.locator(MANAGE_HEADERS_SELECTOR)
        header_wait = getattr(headers, "first", headers)
        header_wait_fn = getattr(header_wait, "wait_for", None)
        if callable(header_wait_fn):
            header_wait_fn(state="attached", timeout=15_000)
        columns = cls._manage_columns(page)
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        if wait_for_rows:
            deadline = time.monotonic() + 30.0
            while rows.count() == 0 and time.monotonic() < deadline:
                page.wait_for_timeout(200)
            if rows.count() == 0:
                raise TimeoutError("번개장터 상품 관리 목록에 신규 행이 나타나지 않았습니다.")
        products: list[tuple[str, str, int]] = []
        seen_ids: set[str] = set()
        pagination_supported = callable(getattr(page, "evaluate", None))
        previous_signature: tuple[str, ...] | None = None
        for page_number in range(MAX_MANAGE_PAGES):
            rows = page.locator(MANAGE_ROWS_SELECTOR)
            # A bounded newest-row lookup can stop after its requested prefix
            # without reading the older rows on the same visible page.
            bounded_prefix_ready = max_rows is not None and rows.count() >= max_rows
            counter = None
            if pagination_supported and not bounded_prefix_ready:
                counter = cls._manage_page_counter(page)
                if counter is None:
                    raise RuntimeError(
                        "번개장터 관리 페이지의 총 개수/현재 범위 카운터를 읽지 못했습니다."
                    )
                cls._wait_for_manage_page_rows(page, counter)
                rows = page.locator(MANAGE_ROWS_SELECTOR)
            signature: list[str] = []
            for index in range(rows.count()):
                row = rows.nth(index)
                cells = row.locator(MANAGE_CELLS_SELECTOR)
                id_button = row.locator(MANAGE_PRODUCT_ID_BUTTON_SELECTOR)
                remote_id = (
                    id_button.inner_text().strip()
                    if id_button.count() == 1
                    else cells.nth(columns["상품번호"]).inner_text().strip()
                )
                if not remote_id:
                    continue
                signature.append(remote_id)
                if remote_id in seen_ids:
                    continue
                seen_ids.add(remote_id)
                title = cls._row_input_value(row, MANAGE_NAME_INPUT_SELECTOR)
                price = cls._parse_krw(cls._row_input_value(row, MANAGE_PRICE_INPUT_SELECTOR))
                products.append((remote_id, title, price))
                if max_rows is not None and len(products) >= max_rows:
                    break
            if max_rows is not None and len(products) >= max_rows:
                break
            page_signature = tuple(signature)
            if not pagination_supported:
                break
            if counter is None:
                raise RuntimeError(
                    "번개장터 관리 페이지의 총 개수/현재 범위 카운터를 읽지 못했습니다."
                )
            total, _start, end, counter_text = counter
            if end >= total:
                break
            if not page_signature or page_signature == previous_signature:
                raise RuntimeError("번개장터 관리 페이지가 반복되어 전체 행 스캔을 중단했습니다.")
            previous_signature = page_signature
            cls._advance_manage_page(page, counter_text)
            if page_number == MAX_MANAGE_PAGES - 1:
                raise RuntimeError("번개장터 관리 페이지 스캔이 안전 한도에 도달했습니다.")
        return products

    @staticmethod
    def _manage_page_counter(page: Any) -> tuple[int, int, int, str] | None:
        snapshot = page.evaluate(
            """() => {
              const visible = el => !!(
                el.offsetWidth || el.offsetHeight || el.getClientRects().length
              );
              const pattern = /총\\s*(\\d+)\\s*개\\s*중\\s*(\\d+)\\s*[-–]\\s*(\\d+)/;
              const textOf = el => (el?.innerText || el?.textContent || '')
                .replace(/\\s+/g, ' ').trim();
              const node = [...document.querySelectorAll('body *')]
                .filter(el => visible(el) && pattern.test(textOf(el)))
                .sort((a, b) => textOf(a).length - textOf(b).length)[0];
              if (!node) return null;
              const text = textOf(node), match = text.match(pattern);
              return match ? {
                text: match[0], total: Number(match[1]),
                start: Number(match[2]), end: Number(match[3])
              } : null;
            }"""
        )
        if not isinstance(snapshot, Mapping):
            return None
        return (
            int(snapshot["total"]),
            int(snapshot["start"]),
            int(snapshot["end"]),
            str(snapshot["text"]),
        )

    @classmethod
    def _wait_for_manage_page_rows(
        cls,
        page: Any,
        counter: tuple[int, int, int, str],
        *,
        timeout_ms: int = 20_000,
    ) -> None:
        """Do not index a page until its rendered row count agrees with its counter."""
        total, start, end, counter_text = counter
        expected_rows = 0 if total == 0 else end - start + 1
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        if rows.count() == expected_rows:
            return
        wait_for_function = getattr(page, "wait_for_function", None)
        if callable(wait_for_function):
            wait_for_function(
                "expected => {"
                "const visible = el => !!(el.offsetWidth || el.offsetHeight || "
                "el.getClientRects().length);"
                "const pattern = /총\\s*(\\d+)\\s*개\\s*중\\s*(\\d+)\\s*[-–]\\s*(\\d+)/;"
                "const textOf = el => (el?.innerText || el?.textContent || '')"
                ".replace(/\\s+/g, ' ').trim();"
                "const counter = [...document.querySelectorAll('body *')]"
                ".filter(el => visible(el) && pattern.test(textOf(el)))"
                ".sort((a, b) => textOf(a).length - textOf(b).length)[0];"
                "const match = counter && textOf(counter).match(pattern);"
                "return !!match && match[0] === expected.counterText && "
                "document.querySelectorAll('table tbody tr[role=\\\"row\\\"]').length "
                "=== expected.rowCount;"
                "}",
                arg={"counterText": counter_text, "rowCount": expected_rows},
                timeout=timeout_ms,
            )
        else:
            deadline = time.monotonic() + timeout_ms / 1_000
            while rows.count() != expected_rows and time.monotonic() < deadline:
                page.wait_for_timeout(min(100, timeout_ms))
        actual_rows = rows.count()
        if actual_rows != expected_rows:
            raise RuntimeError(
                "프로상점 페이지 카운터와 실제 행 수가 일치하지 않습니다: "
                f"counter={counter_text!r}, expected_rows={expected_rows}, "
                f"actual_rows={actual_rows}"
            )

    @staticmethod
    def _advance_manage_page(page: Any, counter_text: str) -> None:
        previous_first_pid = BunjangAdapter._manage_first_pid(page)
        clicked = page.evaluate(
            """() => {
              const visible = el => !!(
                el.offsetWidth || el.offsetHeight || el.getClientRects().length
              );
              const pattern = /총\\s*(\\d+)\\s*개\\s*중\\s*(\\d+)\\s*[-–]\\s*(\\d+)/;
              const textOf = el => (el?.innerText || el?.textContent || '')
                .replace(/\\s+/g, ' ').trim();
              const counter = [...document.querySelectorAll('body *')]
                .filter(el => visible(el) && pattern.test(textOf(el)))
                .sort((a, b) => textOf(a).length - textOf(b).length)[0];
              if (!counter) return false;
              let area = counter.parentElement, targets = [];
              for (let depth = 0; area && depth < 8; depth++, area = area.parentElement) {
                targets = [...area.querySelectorAll('button, [role="button"], svg')]
                  .map(el => el.tagName.toLowerCase() === 'svg'
                    ? (el.closest('button, [role="button"]') || el.parentElement) : el)
                  .filter((el, index, all) => el && visible(el) && all.indexOf(el) === index);
                if (targets.length >= 2) break;
              }
              const next = targets[targets.length - 1];
              if (!next || next.disabled || next.getAttribute('aria-disabled') === 'true') {
                return false;
              }
              next.click(); return true;
            }"""
        )
        if not clicked:
            raise RuntimeError(f"번개장터 다음 페이지 버튼을 찾지 못했습니다 ({counter_text}).")
        wait_for_function = getattr(page, "wait_for_function", None)
        if callable(wait_for_function):
            wait_for_function(
                "previous => {"
                "const visible = el => !!(el.offsetWidth || el.offsetHeight || "
                "el.getClientRects().length);"
                "const pattern = /총\\s*(\\d+)\\s*개\\s*중\\s*(\\d+)\\s*[-–]\\s*(\\d+)/;"
                "const textOf = el => (el?.innerText || el?.textContent || '')"
                ".replace(/\\s+/g, ' ').trim();"
                "const counter = [...document.querySelectorAll('body *')]"
                ".filter(el => visible(el) && pattern.test(textOf(el)))"
                ".sort((a, b) => textOf(a).length - textOf(b).length)[0];"
                "const text = counter ? textOf(counter) : '';"
                "const match = text.match(pattern);"
                "if (!match || match[0] === previous.counterText) return false;"
                "const expectedRows = Number(match[3]) - Number(match[2]) + 1;"
                "const rows = document.querySelectorAll('table tbody tr[role=\\\"row\\\"]');"
                "if (rows.length !== expectedRows) return false;"
                "if (previous.firstPid) {"
                "const cells = rows[0]?.querySelectorAll('td[role=\\\"cell\\\"]') || [];"
                "const firstPid = (cells[1]?.innerText || '').trim();"
                "if (!firstPid || firstPid === previous.firstPid) return false;"
                "}"
                "return true;"
                "}",
                arg={
                    "counterText": counter_text,
                    "firstPid": previous_first_pid,
                },
                timeout=20_000,
            )
        else:
            deadline = time.monotonic() + 20.0
            while time.monotonic() < deadline:
                counter = BunjangAdapter._manage_page_counter(page)
                current_first_pid = BunjangAdapter._manage_first_pid(page)
                if (
                    counter is not None
                    and counter[3] != counter_text
                    and page.locator(MANAGE_ROWS_SELECTOR).count()
                    == (0 if counter[0] == 0 else counter[2] - counter[1] + 1)
                    and (
                        previous_first_pid is None
                        or current_first_pid != previous_first_pid
                    )
                ):
                    return
                page.wait_for_timeout(100)
            raise TimeoutError("새 프로상점 페이지의 행과 첫 PID가 교체되지 않았습니다.")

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

    @staticmethod
    def _expected_workbook_products(
        excel_path: Path, expected_count: int
    ) -> list[tuple[str, int]]:
        from openpyxl import load_workbook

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
    def _find_manage_row(page: Any, remote_id: str, columns: Mapping[str, int]) -> Any | None:
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        for index in range(rows.count()):
            row = rows.nth(index)
            cell = BunjangAdapter._scroll_manage_cell(row, columns["상품번호"])
            if cell.inner_text().strip() == remote_id:
                return row
        return None

    def _mutation_forensics(self, label: str) -> Any:
        try:
            return self.transport.capture_forensics(label)
        except Exception:
            return None


__all__ = [
    "BunjangAdapter",
    "CDP_FILE_TRANSFER_MAX_BYTES",
    "IMAGE_BATCH_LIMIT",
    "IMAGE_BATCH_MAX_BYTES",
    "image_chunks",
]

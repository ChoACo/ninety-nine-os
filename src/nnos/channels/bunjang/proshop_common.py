"""Shared selectors, data types, and helpers for Bunjang feature modules."""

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
    SOLD_STATUS_LABEL,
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
from nnos.transports.web_cdp import (
    CdpPageHandle,
    WebCDPTransport,
    is_blank_or_newtab_url,
)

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

__all__ = [
    'ALL_HIDDEN_STATUS_LABEL',
    'Any',
    'BULK_DELETE_PRODUCT_SELECTOR',
    'BULK_HIDE_PRODUCT_SELECTOR',
    'BULK_UPLOAD_URL',
    'BUNJANG_MANAGE_URL',
    'BUNJANG_ORDERING_API_ORIGIN',
    'BUNJANG_ORDERING_API_PATH',
    'BUNJANG_ORDERING_API_SORT',
    'BUNJANG_ORDERING_AUTH_HEADER',
    'BUNJANG_ORDERING_SOLD_STATUSES',
    'BUNJANG_ORDERING_URL',
    'BunjangEditItem',
    'CDP_FILE_TRANSFER_MAX_BYTES',
    'Callable',
    'CdpPageHandle',
    'ChannelAdapter',
    'ChannelCode',
    'ChannelListing',
    'DEFAULT_BUNJANG_URL',
    'EDIT_MODE_EXIT_LABEL',
    'EDIT_MODE_LABEL',
    'EXCEL_UPLOAD_INPUT_SELECTOR',
    'GRID_IMAGE_CELL_SELECTOR',
    'GRID_ROWS_SELECTOR',
    'GRID_STATUS_CELL_SELECTOR',
    'GRID_TITLE_CELL_SELECTOR',
    'HIDDEN_STATUS_FILTER_SELECTOR',
    'HIDDEN_STATUS_LABEL',
    'HIDDEN_STATUS_OPTIONS_SELECTOR',
    'IMAGE_BATCH_LIMIT',
    'IMAGE_BATCH_MAX_BYTES',
    'IMAGE_LIMIT_PER_PRODUCT',
    'IMAGE_UPLOAD_CLOSE_LABEL',
    'IMAGE_UPLOAD_COMPLETE_LABEL',
    'IMAGE_UPLOAD_HEADING',
    'IMAGE_UPLOAD_INPUT_SELECTOR',
    'IMAGE_UPLOAD_POPUP_MARKER',
    'IMAGE_UPLOAD_TIMEOUT_MS',
    'IMPORT_POLL_INTERVAL_MS',
    'IMPORT_TIMEOUT_MS',
    'KST',
    'ListingStatus',
    'MANAGE_CELLS_SELECTOR',
    'MANAGE_HEADERS_SELECTOR',
    'MANAGE_NAME_INPUT_SELECTOR',
    'MANAGE_PRICE_INPUT_SELECTOR',
    'MANAGE_PRODUCT_ID_BUTTON_SELECTOR',
    'MANAGE_PRODUCT_TABLE_SELECTOR',
    'MANAGE_ROWS_SELECTOR',
    'MANAGE_ROW_CHECKBOX_LABEL_SELECTOR',
    'MANAGE_ROW_CHECKBOX_SELECTOR',
    'MANAGE_TABLE_SELECTOR',
    'MASS_UPLOAD_HEADING',
    'MAX_MANAGE_PAGES',
    'MAX_PAGE_SAVE_RESTARTS',
    'Mapping',
    'MutationOutcome',
    'NEXT_PAGE_SELECTOR',
    'POSSIBLE_LABEL',
    'PROSHOP_ALL_DATE_RANGE_SELECTOR',
    'PROSHOP_BULK_SAVE_API_PATH',
    'PROSHOP_DELETE_API_METHOD',
    'PROSHOP_DELETE_API_PATH',
    'PROSHOP_DELETE_BACKDROP_SELECTOR',
    'PROSHOP_DELETE_CONFIRM_LABEL',
    'PROSHOP_DESCRIPTION_DONE_LABEL',
    'PROSHOP_DESCRIPTION_MODAL_HEADING',
    'PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR',
    'PROSHOP_HIDDEN_ACTION_COLUMN_LABEL',
    'PROSHOP_HIDDEN_STATE_API_PATH',
    'PROSHOP_HIDE_CONFIRM_LABEL',
    'PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR',
    'PROSHOP_IMAGE_DONE_LABEL',
    'PROSHOP_IMAGE_FILE_INPUT_SELECTOR',
    'PROSHOP_IMAGE_MODAL_HEADING',
    'PROSHOP_MODAL_CLOSE_SELECTOR',
    'PROSHOP_PRODUCTS_API_PATH',
    'PROSHOP_SAVE_DONE_LABEL',
    'PROSHOP_SIZE_DONE_LABEL',
    'PROSHOP_SIZE_EDIT_LABEL',
    'PROSHOP_SIZE_EMPTY_LABEL',
    'PROSHOP_SIZE_LISTBOX_SELECTOR',
    'PROSHOP_SIZE_MODAL_HEADING',
    'PROSHOP_SIZE_OPTIONS_SELECTOR',
    'PROSHOP_SIZE_PICK_DONE_LABEL',
    'PROSHOP_SIZE_TRIGGER_SELECTOR',
    'PROSHOP_SIZE_UNSUPPORTED_NOTICE',
    'PROSHOP_TAG_BUTTON_SELECTOR',
    'PROSHOP_TAG_INPUT_SELECTOR',
    'PROSHOP_TITLE_SEARCH_INPUT_SELECTOR',
    'PROSHOP_TITLE_SEARCH_MAX_ITEMS',
    'Path',
    'PublishOutcome',
    'PublishRequest',
    'QUEUE_EMPTY_TIMEOUT_MS',
    'SAVE_SELECTED_LABEL',
    'SOLD_STATUS_LABEL',
    'SUBMIT_LABEL',
    'Sequence',
    'Sku',
    'SoldSignal',
    'TransportHealth',
    'TransportKind',
    'UNHIDDEN_STATUS_LABEL',
    'UTC',
    'UploadBundle',
    'VISIBLE_PRODUCT_HIDE_BUTTON_LABEL',
    'WebCDPTransport',
    '_PreparedBunjangEdit',
    '__all__',
    'build_bunjang_hashtags',
    'dataclass',
    'datetime',
    'default_app_root',
    'fold_latin_diacritics',
    'kst_now_iso',
    'logger',
    'logging',
    'normalize_exact_match_title',
    'normalize_product_title',
    'parse_qs',
    're',
    'replace',
    'stage_upload_bundle',
    'time',
    'timedelta',
    'urlsplit',
]

class ProshopCommonMixin(ChannelAdapter[WebCDPTransport]):
    _output_root: Path
    _media_by_sku: Mapping[str, Sequence[Any]]
    _template_path: Path | None
    _verify_timeout_ms: float
    _poll_interval_ms: float
    _import_timeout_ms: float
    _image_upload_timeout_ms: float
    _queue_empty_timeout_ms: float

    def _stage_upload_bundle(
        self,
        requests: Sequence[PublishRequest],
        *,
        output_root: str | Path,
        media_by_sku: Mapping[str, Sequence[Any]] | None = None,
        template_path: str | Path | None = None,
    ) -> UploadBundle:
        return stage_upload_bundle(
            requests,
            output_root=output_root,
            media_by_sku=media_by_sku,
            template_path=template_path,
        )
    @staticmethod
    def _is_hidden_status_option_selected(page: Any, label: str) -> bool:
        try:
            option = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR).filter(
                has=page.get_by_text(label, exact=True)
            )
            if option.count() != 1:
                return False
            selected = option.get_attribute("data-selected")
            return str(selected) == "true"
        except Exception:
            return False

    @classmethod
    def _wait_for_manage_filter_results(
        cls,
        page: Any,
        label: str,
        *,
        before_counter: tuple[int, int, int, str] | None,
        before_first_pid: str | None,
    ) -> bool:
        """Wait until the requested hidden-status filter re-renders its own list."""
        started_at = time.monotonic()
        deadline = started_at + 20.0
        stable_after = started_at + 1.2
        empty_after = started_at + 1.5
        previous_snapshot: tuple[object, ...] | None = None
        stable_observations = 0
        empty_observations = 0
        # A click can leave the previous filter's table attached while the
        # server request is in flight. Do not inspect that stale table at once.
        page.wait_for_timeout(200)
        while time.monotonic() < deadline:
            if not cls._is_hidden_status_option_selected(page, label):
                previous_snapshot = None
                stable_observations = 0
                page.wait_for_timeout(200)
                continue
            try:
                body = str(page.locator("body").inner_text())
            except Exception:
                body = ""
            try:
                after_counter = cls._manage_page_counter(page)
                after_first_pid = cls._manage_first_pid(page)
                row_count = page.locator(MANAGE_ROWS_SELECTOR).count()
            except Exception:
                after_counter = None
                after_first_pid = None
                row_count = 0
            if cls._is_empty_manage_result(body):
                previous_snapshot = None
                stable_observations = 0
                empty_observations += 1
                if (
                    time.monotonic() >= empty_after
                    and empty_observations >= 3
                    and (after_counter is None or after_counter[0] == 0)
                ):
                    return False
                page.wait_for_timeout(300)
                continue
            empty_observations = 0
            changed = after_counter is not None and (
                after_counter != before_counter or after_first_pid != before_first_pid
            )
            if changed and row_count > 0:
                return True
            if row_count > 0 and after_counter is not None:
                snapshot: tuple[object, ...] = (
                    after_counter,
                    after_first_pid,
                    row_count,
                )
                if time.monotonic() >= stable_after:
                    if snapshot == previous_snapshot:
                        stable_observations += 1
                    else:
                        previous_snapshot = snapshot
                        stable_observations = 1
                    # Identical filter results do not change either marker;
                    # accept only after the rendered list has stayed stable.
                    if stable_observations >= 2:
                        return True
                else:
                    previous_snapshot = snapshot
                    stable_observations = 0
            else:
                previous_snapshot = None
                stable_observations = 0
            page.wait_for_timeout(200)
        raise RuntimeError(
            f"숨김상태 '{label}' 검색 결과가 20초 안에 선택 상태로 렌더링되지 않았습니다."
        )

    @staticmethod
    def _advance_manage_page(page: Any, counter_text: str) -> None:
        previous_first_pid = ProshopCommonMixin._manage_first_pid(page)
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
                counter = ProshopCommonMixin._manage_page_counter(page)
                current_first_pid = ProshopCommonMixin._manage_first_pid(page)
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
    def _is_manage_url(url: str) -> bool:
        actual = urlsplit(url)
        target = urlsplit(BUNJANG_MANAGE_URL)
        return (
            actual.scheme == target.scheme
            and actual.netloc.casefold() == target.netloc.casefold()
            and actual.path.rstrip("/") == target.path.rstrip("/")
        )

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
        before_counter = cls._manage_page_counter(page)
        before_first_pid = cls._manage_first_pid(page)
        search_button.click()
        return cls._wait_for_manage_filter_results(
            page,
            label,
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

    @staticmethod
    def _manage_cell_value(cell: Any) -> str:
        controls = cell.locator("input")
        if controls.count() == 1:
            return str(controls.input_value()).strip()
        return str(cell.inner_text()).strip()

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
        image_url = ""
        if api_record is not None:
            for key in ("imageUrl", "productImage", "product_image", "thumbnailUrl", "image"):
                cand = str(api_record.get(key) or "").strip()
                if cand.startswith(("http://", "https://")):
                    image_url = cand.replace("{res}", "856")
                    break
        if not image_url:
            try:
                imgs = row.locator("img")
                if imgs.count() > 0:
                    src = str(
                        imgs.first.get_attribute("src")
                        or imgs.first.get_attribute("data-src")
                        or ""
                    ).strip()
                    if src.startswith(("http://", "https://")):
                        image_url = src
            except Exception:
                pass
        return {
            "remote_listing_id": remote_id,
            "bunjang_remote_title": title,
            "bunjang_remote_price_krw": remote_price,
            "bunjang_hidden": hidden,
            "bunjang_registered_at": registered,
            "bunjang_modified_at": modified,
            "bunjang_views": views,
            "bunjang_likes": likes,
            "bunjang_image_url": image_url,
            "sale_status": cls._manage_cell_value(
                cells.nth(columns["판매상태"])
            ),
        }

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
    def _apply_recent_date_filter(page: Any, *, lookback_days: int = 2) -> bool:
        """Narrow Proshop query to the last ``lookback_days`` to avoid full-catalog scans."""
        if lookback_days <= 0:
            return False
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return False
        from datetime import timedelta

        from nnos.domain.entities import kst_now

        today = kst_now().date()
        start_date = (today - timedelta(days=max(1, lookback_days) - 1)).isoformat()
        end_date = today.isoformat()
        js = """({ startDate, endDate }) => {
            const sel = 'input[type="date"], input[placeholder*="YYYY"], input[name*="date" i]';
            const inputs = Array.from(document.querySelectorAll(sel));
            if (inputs.length >= 2) {
                const proto = window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                const setVal = (el, val) => {
                    if (setter) setter.call(el, val); else el.value = val;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                };
                setVal(inputs[0], startDate);
                setVal(inputs[1], endDate);
                const searchBtn = Array.from(document.querySelectorAll('button')).find(
                    b => /^(검색|조회)$/.test((b.innerText || '').trim())
                );
                if (searchBtn) searchBtn.click();
                return true;
            }
            const presets = ['오늘', '3일', '1주일', '1주'];
            const btns = Array.from(document.querySelectorAll('button, [role="option"]'));
            for (const label of presets) {
                const hit = btns.find(b => (b.innerText || '').trim() === label);
                if (hit) {
                    hit.click();
                    const searchBtn = btns.find(
                        b => /^(검색|조회)$/.test((b.innerText || '').trim())
                    );
                    if (searchBtn) searchBtn.click();
                    return true;
                }
            }
            return false;
        }"""
        try:
            applied = evaluate(js, {"startDate": start_date, "endDate": end_date})
            if applied and callable(getattr(page, "wait_for_timeout", None)):
                page.wait_for_timeout(400)
            return bool(applied)
        except Exception:
            return False

    @classmethod
    def _managed_product_rows(
        cls,
        page: Any,
        *,
        wait_for_rows: bool = False,
        max_rows: int | None = None,
        lookback_days: int | None = None,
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
        if lookback_days is not None and lookback_days > 0:
            cls._apply_recent_date_filter(page, lookback_days=lookback_days)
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

    @staticmethod
    def _find_manage_row(page: Any, remote_id: str, columns: Mapping[str, int]) -> Any | None:
        rows = page.locator(MANAGE_ROWS_SELECTOR)
        for index in range(rows.count()):
            row = rows.nth(index)
            cell = ProshopCommonMixin._scroll_manage_cell(row, columns["상품번호"])
            if cell.inner_text().strip() == remote_id:
                return row
        return None

    @staticmethod
    def _scroll_manage_cell(row: Any, index: int) -> Any:
        cell = row.locator(MANAGE_CELLS_SELECTOR).nth(index)
        scroll = getattr(cell, "scroll_into_view_if_needed", None)
        if callable(scroll):
            scroll()
        return cell

    @staticmethod
    def _parse_krw(value: str) -> int:
        digits = re.sub(r"\D", "", value)
        if not digits:
            raise ValueError(f"가격을 정수 원화로 읽지 못했습니다: {value!r}")
        return int(digits)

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
    def _is_empty_manage_result(body: str) -> bool:
        return "데이터가 존재하지 않습니다" in body or bool(
            re.search(r"총\s*0개(?:\s*중)?", body)
        )

    @staticmethod
    def _raw_page(handle: CdpPageHandle) -> Any:
        raw = getattr(handle, "raw_page", handle)
        if not hasattr(raw, "locator") or not hasattr(raw, "get_by_role"):
            raise TypeError("CDP 페이지가 검증된 Playwright locator API를 제공하지 않습니다.")
        return raw

    def _prepare_page(self, handle: Any) -> Any:
        page = self._raw_page(handle)
        if hasattr(page, "set_default_timeout"):
            page.set_default_timeout(20_000)
        self._handle_blocked_page_url(str(getattr(page, "url", "")))
        on = getattr(page, "on", None)
        if callable(on):
            on(
                "framenavigated",
                lambda frame: self._handle_blocked_page_url(str(getattr(frame, "url", ""))),
            )
        return page

    def _acquire_page(self) -> Any:
        handle = self.transport.acquire_primary_page()
        return self._prepare_page(handle)

    def _acquire_role_page(
        self,
        role: str,
        target_url: str | None = None,
        *,
        navigate: bool = False,
    ) -> Any:
        acquire_role = getattr(self.transport, "acquire_role_page", None)
        if callable(acquire_role):
            handle = acquire_role(role, target_url, navigate=navigate)
            return self._prepare_page(handle)
        return self._acquire_page()

    def _handle_blocked_page_url(self, url: str) -> None:
        """Surface login redirects and foreign screens instead of retrying blindly."""
        if is_blank_or_newtab_url(url):
            return
        actual = urlsplit(url)
        host = (actual.hostname or "").casefold()
        path = actual.path.casefold()
        is_login = (
            host == "accounts.kakao.com"
            or "/login" in path
            or "login" in parse_qs(actual.query)
            or "redirect" in actual.query.casefold() and "login" in actual.query.casefold()
        )
        if is_login:
            reason = "번개장터 로그인 만료 또는 로그인 리다이렉트가 감지되었습니다."
        else:
            owns_url = getattr(self.transport, "is_owned_page_url", None)
            owned = (
                bool(owns_url(url))
                if callable(owns_url)
                else host in {"seller.bunjang.co.kr", "www.bunjang.co.kr", "bunjang.co.kr"}
            )
            if not url or owned:
                return
            reason = f"번개장터 예상 화면이 아닌 주소가 감지되었습니다: {url}"
        require_attention = getattr(self.transport, "require_session_attention", None)
        if callable(require_attention):
            require_attention(reason)
        raise RuntimeError(
            f"{reason} 로그인 또는 화면 확인이 필요해 백그라운드 세션을 화면에 표시했습니다"
        )

    def _page_url(self, page: Any | None) -> str:
        try:
            if page is not None:
                return str(page.url)
            return str(getattr(self.transport, "target_url", DEFAULT_BUNJANG_URL))
        except Exception:
            return DEFAULT_BUNJANG_URL

    def _mutation_forensics(self, label: str) -> Any:
        try:
            return self.transport.capture_forensics(label)
        except Exception:
            return None


    @staticmethod
    def _row_hidden_action(row: Any, columns: Mapping[str, int]) -> str:
        if row is None:
            raise RuntimeError("숨김 상태를 기록할 PID 행이 없습니다.")
        cell = ProshopCommonMixin._scroll_manage_cell(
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
            cell_text = str(cell.inner_text() or "").strip()
        except Exception:
            cell_text = ""
        try:
            button_texts = cell.locator("button").all_text_contents()
        except Exception:
            button_texts = []
        if "숨김불가" in cell_text and not button_texts:
            return "unhideable"
        raise RuntimeError(
            "대상 행의 기존 숨김 상태 컨트롤을 명확히 읽지 못했습니다. "
            f"상품숨김 셀 텍스트={cell_text!r}, 버튼 텍스트={button_texts!r}"
        )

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
    def _wait_for_visible_heading(page: Any, heading: str, *, timeout_ms: int = 20_000) -> None:
        locator = page.get_by_role("heading", name=heading, exact=True)
        wait_for = getattr(locator, "wait_for", None)
        if callable(wait_for):
            wait_for(state="visible", timeout=timeout_ms)
        elif locator.count() != 1:
            raise RuntimeError(f"공식 화면 제목을 확인하지 못했습니다: {heading}")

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
        ProshopCommonMixin._wait_for_edit_mode(page)

    @staticmethod
    def _wait_for_edit_mode(page: Any) -> None:
        exit_button = page.get_by_role("button", name=EDIT_MODE_EXIT_LABEL, exact=True)
        wait_for = getattr(exit_button, "wait_for", None)
        if callable(wait_for):
            wait_for(state="visible", timeout=15_000)
        elif exit_button.count() != 1:
            raise RuntimeError("편집모드 활성 상태를 확인하지 못했습니다.")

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

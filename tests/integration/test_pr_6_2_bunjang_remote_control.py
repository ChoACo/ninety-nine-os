from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from urllib.parse import quote

import pytest
from bs4 import BeautifulSoup

from nnos.bootstrap import NnosRuntime
from nnos.channels.base import MutationOutcome
from nnos.channels.bunjang.adapter import BunjangAdapter, BunjangEditItem
from nnos.channels.bunjang.selectors import (
    ALL_HIDDEN_STATUS_LABEL,
    BULK_DELETE_PRODUCT_SELECTOR,
    BULK_HIDE_PRODUCT_SELECTOR,
    BUNJANG_MANAGE_URL,
    EDIT_MODE_EXIT_LABEL,
    EDIT_MODE_LABEL,
    HIDDEN_STATUS_FILTER_SELECTOR,
    HIDDEN_STATUS_LABEL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    MANAGE_CELLS_SELECTOR,
    MANAGE_HEADERS_SELECTOR,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    MANAGE_PRODUCT_TABLE_SELECTOR,
    MANAGE_ROW_CHECKBOX_LABEL_SELECTOR,
    MANAGE_ROW_CHECKBOX_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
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
    UNHIDDEN_STATUS_LABEL,
    VISIBLE_PRODUCT_HIDE_BUTTON_LABEL,
)
from nnos.channels.registry import ChannelRegistry
from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.domain.normalization import normalize_product_title
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork

FIXTURE = Path(__file__).parents[1] / "fixtures" / "bunjang_proshop_edit_modals.html"
HEADERS = (
    "",
    "상품번호",
    "상품명",
    "이미지",
    "가격",
    "상품 설명",
    "검색태그",
    PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
    "상세정보",
    "조회수",
    "상품 등록일",
    "상품 수정일",
    "판매상태",
)


@dataclass
class _ProshopRow:
    pid: str
    title: str
    price: str
    description: str
    tags: list[str]
    images: list[str]
    hidden: bool
    size: str = "Free"
    size_button: str | None = "수정"
    size_supported: bool = True
    views: int = 0
    registered_at: str = ""
    modified_at: str = ""
    sale_status: str = "판매중"
    selected: bool = False
    dirty: bool = False
    display_tag_texts: list[str] | None = None


class _ProshopPage:
    """Fixture-backed subset of the actual PC Proshop edit-mode locator contract."""

    def __init__(
        self,
        fixture_html: str,
        *,
        page_size: int | None = None,
        auxiliary_table: bool = True,
        supports_product_table_has: bool = True,
        search_delay_ms: int = 0,
        filter_search_delay_polls: int = 0,
        exit_edit_mode_after_search: bool = False,
        saved_tag_texts_transform: bool = False,
        tag_cells_require_scroll: bool = False,
        image_upload_delay_ms: int = 0,
        image_delete_delay_ms: int = 0,
        image_done_enable_delay_ms: int = 0,
        bulk_action_enable_delay_ms: int = 0,
        image_initial_render_delay_ms: int = 0,
        clear_tag_display_after_save: bool = False,
        exit_edit_mode_after_save: bool = False,
        normal_view_title_input: bool = False,
        normal_view_price_input: bool = False,
        normal_view_price_blank_polls: int = 0,
        normal_view_title_truncate: bool = False,
        normal_view_description_truncate: bool = False,
        normal_view_description_text: str | None = None,
        size_trigger_render_delay_ms: int = 0,
        size_options_render_delay_ms: int = 0,
        leave_confirmation_on_close: bool = False,
        leave_confirmation_on_hide: bool = True,
        page_transition_delay_ms: int = 0,
    ) -> None:
        soup = BeautifulSoup(fixture_html, "html.parser")
        self.url = BUNJANG_MANAGE_URL
        self.goto_urls: list[str] = []
        self.all_rows: list[_ProshopRow] = []
        for row in soup.select("table tbody tr[role='row']"):
            cells = row.select("td[role='cell']")
            self.all_rows.append(
                _ProshopRow(
                    pid=cells[1].get_text(strip=True),
                    title=str(cells[2].select_one('input[name="name"]')["value"]),
                    price=str(cells[4].select_one('input[name="price"]')["value"]),
                    description=str(cells[5].select_one("input")["value"]),
                    tags=[
                        button.get_text(strip=True).removeprefix("#")
                        for button in cells[6].select("button")
                    ],
                    images=[
                        str(image.get("src") or "")
                        for image in cells[3].select("img")
                    ]
                    + [
                        f"fixture-existing-{index}.jpg"
                        for index in range(
                            len(
                                soup.select(
                                    '#image-edit-modal button[aria-label="이미지 삭제"]'
                                )
                            )
                            - len(cells[3].select("img"))
                        )
                    ],
                    hidden=cells[7].get_text(strip=True) == "숨김해제",
                    size=(
                        cells[8].get_text(" ", strip=True)
                        .removeprefix("사이즈:")
                        .removesuffix(" 수정")
                        .strip()
                        if len(cells) > 8
                        else "Free"
                    ),
                    size_button="수정",
                    views=(
                        int(cells[9].get_text(strip=True))
                        if len(cells) > 9 and cells[9].get_text(strip=True).isdigit()
                        else 0
                    ),
                    registered_at=(
                        cells[10].get_text(strip=True) if len(cells) > 10 else ""
                    ),
                    modified_at=(
                        cells[11].get_text(strip=True) if len(cells) > 11 else ""
                    ),
                )
            )
        self.server_rows = deepcopy(self.all_rows)
        self.page_size = page_size or len(self.all_rows) or 1
        self.page_index = 0
        self.edit_mode = False
        self.hidden_filter = "숨김해제"
        self.modal: str | None = None
        self.modal_row: _ProshopRow | None = None
        self.modal_description = ""
        self.modal_images: list[str] = []
        self.tag_input_value = ""
        self.save_clicks = 0
        self.events: list[str] = []
        self.unhide_clicks = 0
        self.auxiliary_table = auxiliary_table
        self.supports_product_table_has = supports_product_table_has
        self.search_delay_ms = search_delay_ms
        self.filter_search_delay_polls = filter_search_delay_polls
        self.filter_search_pending_polls = 0
        self.stale_filter_rows: list[_ProshopRow] | None = None
        self.stale_filter_count = 0
        self.stale_filter_page_index = 0
        self.exit_edit_mode_after_search = exit_edit_mode_after_search
        self.search_delay_remaining = 0
        self.waited_ms = 0
        self.saved_tag_texts_transform = saved_tag_texts_transform
        self.tag_cells_require_scroll = tag_cells_require_scroll
        self.tag_cells_scrolled: set[str] = set()
        self.image_upload_delay_ms = image_upload_delay_ms
        self.image_delete_delay_ms = image_delete_delay_ms
        self.pending_image_upload: str | None = None
        self.image_upload_remaining_ms = 0
        self.pending_image_delete = False
        self.image_delete_remaining_ms = 0
        self.image_done_enable_delay_ms = image_done_enable_delay_ms
        self.image_done_remaining_ms = 0
        self.bulk_action_enable_delay_ms = bulk_action_enable_delay_ms
        self.bulk_action_remaining_ms = 0
        self.image_initial_render_delay_ms = image_initial_render_delay_ms
        self.image_initial_render_remaining_ms = 0
        self.pending_existing_images: list[str] = []
        self.uploaded_file_order: list[str] = []
        self.clear_tag_display_after_save = clear_tag_display_after_save
        self.exit_edit_mode_after_save = exit_edit_mode_after_save
        self.normal_view_price_input = normal_view_price_input
        self.normal_view_title_input = normal_view_title_input
        self.normal_view_price_blank_remaining = normal_view_price_blank_polls
        self.normal_view_title_truncate = normal_view_title_truncate
        self.normal_view_description_truncate = normal_view_description_truncate
        self.normal_view_description_text = normal_view_description_text
        self.modal_size = ""
        self.pending_modal_size = ""
        self.size_modal_unsupported = False
        self.size_trigger_render_delay_ms = size_trigger_render_delay_ms
        self.size_options_render_delay_ms = size_options_render_delay_ms
        self.size_trigger_remaining_ms = 0
        self.size_options_remaining_ms = 0
        self.leave_confirmation_on_close = leave_confirmation_on_close
        self.leave_confirmation_on_hide = leave_confirmation_on_hide
        self.leave_confirm_visible = False
        self.size_options = (
            "Free",
            "2XS",
            "XS",
            "S",
            "M",
            "L",
            "XL",
            "2XL",
            "3XL",
            "80",
            "85",
            "90",
            "95",
            "100",
            "105",
            "110",
            "115",
            "기타 (상품설명에 작성)",
        )
        self.last_save_response: Any | None = None
        self.last_state_response: Any | None = None
        self.last_delete_response: Any | None = None
        self.pending_hidden_rows: list[_ProshopRow] = []
        self.pending_delete_rows: list[_ProshopRow] = []
        self.title_query = ""
        self.search_result_pids: set[str] | None = None
        self.edit_button_disabled_when_no_results = False
        self.date_range_all_selected = False
        self.page_transition_delay_ms = page_transition_delay_ms
        self.page_transition_remaining_ms = 0
        self.stale_page_rows: list[_ProshopRow] | None = None

    @property
    def rows(self) -> list[_ProshopRow]:
        if self.stale_filter_rows is not None:
            start = self.stale_filter_page_index * self.page_size
            return list(self.stale_filter_rows[start : start + self.page_size])
        if self.search_delay_remaining:
            return []
        if self.hidden_filter == "숨김":
            filtered = [row for row in self.all_rows if row.hidden]
        elif self.hidden_filter == "숨김해제":
            filtered = [row for row in self.all_rows if not row.hidden]
        else:
            filtered = list(self.all_rows)
        if self.search_result_pids is not None:
            filtered = [row for row in filtered if row.pid in self.search_result_pids]
        start = self.page_index * self.page_size
        if self.page_transition_remaining_ms > 0 and self.stale_page_rows is not None:
            return list(self.stale_page_rows)
        return filtered[start : start + self.page_size]

    @property
    def filtered_row_count(self) -> int:
        if self.stale_filter_rows is not None:
            return self.stale_filter_count
        if self.search_delay_remaining:
            return 0
        rows = self.all_rows
        if self.hidden_filter == "숨김":
            rows = [row for row in rows if row.hidden]
        elif self.hidden_filter == "숨김해제":
            rows = [row for row in rows if not row.hidden]
        if self.search_result_pids is not None:
            rows = [row for row in rows if row.pid in self.search_result_pids]
        return len(rows)

    def locator(self, selector: str) -> _ProshopLocator:
        if selector in {
            BULK_HIDE_PRODUCT_SELECTOR,
            BULK_DELETE_PRODUCT_SELECTOR,
        }:
            return _ProshopLocator(self, "bulk_action", selector)
        if selector == MANAGE_TABLE_SELECTOR:
            return _ProshopLocator(self, "generic_tables")
        if selector == MANAGE_PRODUCT_TABLE_SELECTOR:
            if not self.supports_product_table_has:
                raise NotImplementedError("fixture mock does not implement CSS :has")
            return _ProshopLocator(self, "product_table")
        if selector == MANAGE_HEADERS_SELECTOR:
            return _ProshopLocator(self, "headers")
        if selector == MANAGE_ROWS_SELECTOR:
            return _ProshopLocator(self, "rows")
        if selector == HIDDEN_STATUS_OPTIONS_SELECTOR:
            return _ProshopLocator(self, "options")
        if selector == PROSHOP_ALL_DATE_RANGE_SELECTOR:
            return _ProshopLocator(self, "date_range_all")
        if selector == HIDDEN_STATUS_FILTER_SELECTOR:
            return _ProshopLocator(self, "hidden_filter_area")
        if selector == PROSHOP_TITLE_SEARCH_INPUT_SELECTOR:
            return _ProshopLocator(self, "title_search")
        if selector == PROSHOP_DELETE_BACKDROP_SELECTOR:
            return _ProshopLocator(self, "delete_backdrop")
        if selector == "body":
            return _ProshopLocator(self, "body")
        if selector == PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR:
            return _ProshopLocator(self, "description_textarea")
        if selector == PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR:
            return _ProshopLocator(self, "image_delete_buttons")
        if selector == PROSHOP_IMAGE_FILE_INPUT_SELECTOR:
            return _ProshopLocator(self, "image_file_input")
        if selector == PROSHOP_MODAL_CLOSE_SELECTOR:
            return _ProshopLocator(self, "modal_close")
        if selector == MANAGE_ROW_CHECKBOX_LABEL_SELECTOR:
            return _ProshopLocator(self, "checkbox_label")
        if selector == PROSHOP_SIZE_TRIGGER_SELECTOR:
            return _ProshopLocator(self, "size_trigger")
        if selector == PROSHOP_SIZE_LISTBOX_SELECTOR:
            return _ProshopLocator(self, "size_listbox")
        if selector == PROSHOP_SIZE_OPTIONS_SELECTOR:
            return _ProshopLocator(self, "size_options")
        raise AssertionError(f"Uncaptured page locator requested: {selector}")

    def get_by_role(
        self, role: str, *, name: str, exact: bool = False
    ) -> _ProshopLocator:
        if not exact:
            raise AssertionError("Fixture interactions require exact accessible names")
        if role == "button":
            return _ProshopLocator(self, "role_button", name)
        if role == "heading":
            return _ProshopLocator(self, "role_heading", name)
        raise AssertionError(f"Uncaptured role locator: {role=} {name=}")

    def get_by_text(self, text: str, *, exact: bool = False) -> _ProshopLocator:
        if not exact:
            raise AssertionError("Fixture text locators require exact text")
        return _ProshopLocator(self, "text", text)

    def wait_for_timeout(self, milliseconds: int) -> None:
        self.waited_ms += milliseconds
        self.size_trigger_remaining_ms = max(
            0, self.size_trigger_remaining_ms - milliseconds
        )
        self.size_options_remaining_ms = max(
            0, self.size_options_remaining_ms - milliseconds
        )
        self.page_transition_remaining_ms = max(
            0, self.page_transition_remaining_ms - milliseconds
        )
        if self.page_transition_remaining_ms == 0:
            self.stale_page_rows = None
        if self.normal_view_price_blank_remaining > 0:
            self.normal_view_price_blank_remaining -= 1
        self.search_delay_remaining = max(
            0, self.search_delay_remaining - milliseconds
        )
        if self.filter_search_pending_polls > 0:
            self.filter_search_pending_polls -= 1
            if self.filter_search_pending_polls == 0:
                self.stale_filter_rows = None
        if self.image_initial_render_remaining_ms > 0:
            self.image_initial_render_remaining_ms -= milliseconds
            if self.image_initial_render_remaining_ms <= 0:
                self.modal_images.extend(self.pending_existing_images)
                self.pending_existing_images.clear()
                self.events.append("image-existing-rendered")
        if self.bulk_action_remaining_ms > 0:
            self.bulk_action_remaining_ms = max(
                0, self.bulk_action_remaining_ms - milliseconds
            )
        if self.pending_image_delete:
            self.image_delete_remaining_ms -= milliseconds
            if self.image_delete_remaining_ms <= 0:
                if self.modal_images:
                    self.modal_images.pop(0)
                self.pending_image_delete = False
                self.events.append("image-delete-complete")
        if self.pending_image_upload is not None:
            self.image_upload_remaining_ms -= milliseconds
            if self.image_upload_remaining_ms <= 0:
                self.modal_images.append(self.pending_image_upload)
                self.uploaded_file_order.append(self.pending_image_upload)
                self.pending_image_upload = None
                self.image_done_remaining_ms = self.image_done_enable_delay_ms
                self.events.append("image-upload-complete")
        elif self.image_done_remaining_ms > 0:
            self.image_done_remaining_ms = max(
                0, self.image_done_remaining_ms - milliseconds
            )

    def wait_for_function(
        self, expression: str, *, arg: object, timeout: int
    ) -> None:
        assert isinstance(arg, Mapping)
        assert timeout == 20_000
        if "expected.rowCount" in expression:
            assert expression.index("expected.counterText") < expression.index(
                "expected.rowCount"
            )
        else:
            assert "previous.counterText" in expression
            assert "previous.firstPid" in expression
        self.events.append("wait-for-page-transition")
        while self.page_transition_remaining_ms > 0:
            self.wait_for_timeout(min(100, self.page_transition_remaining_ms))
        expected_count = max(
            0, self.filtered_row_count - self.page_index * self.page_size
        )
        expected_count = min(self.page_size, expected_count)
        assert len(self.rows) == expected_count
        if arg.get("firstPid"):
            assert self.rows and self.rows[0].pid != arg["firstPid"]

    @contextmanager
    def expect_response(self, predicate: Any, *, timeout: int) -> Iterator[Any]:
        _ = timeout
        response_info = SimpleNamespace(value=None)
        yield response_info
        response_info.value = next(
            (
                response
                for response in (
                    self.last_state_response,
                    self.last_save_response,
                    self.last_delete_response,
                )
                if response is not None and predicate(response)
            ),
            None,
        )
        if response_info.value is None:
            raise AssertionError("Expected Proshop mutation response was not observed")

    def set_hidden_response(self, rows: Sequence[_ProshopRow], *, hidden: bool) -> None:
        payload = [
            {
                "pid": int(row.pid) if row.pid.isdigit() else row.pid,
                "isHidden": hidden,
            }
            for row in rows
        ]
        response_body = {
            "data": {
                "updatedProducts": [
                    {"pid": item["pid"], "name": row.title}
                    for item, row in zip(payload, rows, strict=True)
                ],
                "failedUpdateProducts": [],
            }
        }
        request = SimpleNamespace(method="PATCH", post_data_json=payload)
        self.last_state_response = SimpleNamespace(
            url=f"https://api.bunjang.co.kr{PROSHOP_HIDDEN_STATE_API_PATH}",
            request=request,
            ok=True,
            status=200,
            json=lambda: response_body,
        )

    def goto(self, url: str) -> None:
        self.goto_urls.append(url)
        self.url = url
        if url == BUNJANG_MANAGE_URL:
            self.all_rows = deepcopy(self.server_rows)
            self.page_index = 0
            self.edit_mode = False
            self.modal = None
            self.title_query = ""
            self.search_result_pids = None
            self.date_range_all_selected = False
            self.filter_search_pending_polls = 0
            self.stale_filter_rows = None
            self.stale_filter_count = 0
            self.stale_filter_page_index = 0
            self.events.append("navigate-manage")

    def evaluate(self, expression: str, *_args: object) -> object:
        if "targets[targets.length - 1]" in expression:
            if (self.page_index + 1) * self.page_size >= self.filtered_row_count:
                return False
            self.stale_page_rows = list(self.rows)
            self.page_index += 1
            self.page_transition_remaining_ms = self.page_transition_delay_ms
            if self.page_transition_remaining_ms == 0:
                self.stale_page_rows = None
            self.events.append("next-page")
            return True
        if "const required = ['상품번호'" in expression:
            rows: list[dict[str, str]] = []
            for row in self.rows:
                title = row.title
                if (
                    not self.normal_view_title_input
                    and self.normal_view_title_truncate
                    and len(title) > 16
                ):
                    title = f"{title[:16]}..."
                price = row.price
                if self.normal_view_price_blank_remaining > 0:
                    price = ""
                description = row.description
                if self.normal_view_description_text is not None:
                    description = self.normal_view_description_text
                elif self.normal_view_description_truncate and len(description) > 24:
                    description = f"{description[:24]}..."
                rows.append(
                    {
                        "상품번호": row.pid,
                        "상품명": title,
                        "가격": price,
                        "상품 설명": description,
                    }
                )
            return {"headers": list(HEADERS), "rows": rows}
        if "const pattern" in expression:
            start = self.page_index * self.page_size + 1
            end = min(start + self.page_size - 1, self.filtered_row_count)
            return {
                "total": self.filtered_row_count,
                "start": start,
                "end": end,
                "text": f"총 {self.filtered_row_count}개 중 {start} - {end}",
            }
        raise AssertionError("Uncaptured page evaluation")


class _ProshopLocator:
    def __init__(
        self,
        page: _ProshopPage,
        kind: str,
        target: Any = None,
        index: int | None = None,
        name: str | None = None,
    ) -> None:
        self.page = page
        self.kind = kind
        self.target = target
        self.index = index
        self.name = name

    @property
    def first(self) -> _ProshopLocator:
        return self.nth(0)

    def nth(self, index: int) -> _ProshopLocator:
        if self.kind == "generic_tables":
            candidates = ["auxiliary"] if self.page.auxiliary_table else []
            if self.page.search_delay_remaining == 0:
                candidates.append("product")
            return _ProshopLocator(self.page, "table_candidate", candidates[index])
        if self.kind == "headers":
            return _ProshopLocator(self.page, "header", HEADERS[index])
        if self.kind == "candidate_headers":
            return _ProshopLocator(self.page, "header", HEADERS[index])
        if self.kind == "rows":
            return _ProshopLocator(self.page, "row", self.page.rows[index])
        if self.kind == "cells":
            return _ProshopLocator(
                self.page,
                "cell",
                self.target,
                index,
            )
        if self.kind in {"size_trigger", "size_listbox"}:
            return self
        if self.kind == "role_button":
            return self
        if self.kind in {"tag_buttons", "image_delete_buttons", "size_options"}:
            return _ProshopLocator(self.page, self.kind[:-1], self.target, index)
        raise AssertionError(f"nth unsupported for {self.kind}")

    def count(self) -> int:
        if self.kind == "body":
            return 1
        if self.kind == "delete_backdrop":
            return int(self.page.modal == "delete-confirm")
        if self.kind == "generic_tables":
            return int(self.page.auxiliary_table) + int(
                self.page.search_delay_remaining == 0
            )
        if self.kind == "product_table":
            return int(self.page.search_delay_remaining == 0)
        if self.kind == "table_candidate":
            return 1
        if self.kind == "candidate_headers":
            return int(
                self.target == "product"
                and self.page.search_delay_remaining == 0
            ) * len(HEADERS)
        if self.kind == "hidden_filter_area":
            return 1
        if self.kind == "title_search":
            return 1
        if self.kind == "date_range_all":
            return 1
        if self.kind == "headers":
            return int(self.page.search_delay_remaining == 0) * len(HEADERS)
        if self.kind == "header":
            return int(self.page.search_delay_remaining == 0)
        if self.kind == "rows":
            return len(self.page.rows)
        if self.kind == "row":
            return 1
        if self.kind == "cells":
            return len(HEADERS)
        if self.kind == "cell":
            return 1
        if self.kind == "field":
            _row, field_name = self.target
            if self.page.edit_mode:
                return 1
            return int(
                (field_name == "title" and self.page.normal_view_title_input)
                or (field_name == "price" and self.page.normal_view_price_input)
            )
        if self.kind == "no_inputs":
            return 0
        if self.kind == "checkbox":
            return 1
        if self.kind == "checkbox_label":
            return 1
        if self.kind == "bulk_action":
            return 1
        if self.kind == "tag_buttons":
            if (
                self.page.tag_cells_require_scroll
                and self.target.pid not in self.page.tag_cells_scrolled
            ):
                return 0
            return len(self.target.tags)
        if self.kind == "tag_button":
            return int(self.index is not None and self.index < len(self.target.tags))
        if self.kind == "tag_input":
            if (
                self.page.tag_cells_require_scroll
                and self.target.pid not in self.page.tag_cells_scrolled
            ):
                return 0
            return int(len(self.target.tags) < 5)
        if self.kind == "hidden_text_action":
            return int(self.target.hidden)
        if self.kind == "visible_text_action":
            return int(not self.target.hidden)
        if self.kind in {"이미지_edit", "상품 설명_edit"}:
            return 1
        if self.kind == "상세정보_edit":
            return int(self.target.size_button == self.name)
        if self.kind == "description_textarea":
            return int(self.page.modal == "description")
        if self.kind == "image_delete_buttons":
            return len(self.page.modal_images) if self.page.modal == "image" else 0
        if self.kind == "image_delete_button":
            return int(
                self.page.modal == "image"
                and self.index is not None
                and self.index < len(self.page.modal_images)
            )
        if self.kind == "image_file_input":
            return int(self.page.modal == "image")
        if self.kind == "modal_close":
            return int(self.page.modal in {"image", "description", "size"})
        if self.kind == "size_trigger":
            return int(
                self.page.modal == "size"
                and not self.page.size_modal_unsupported
                and self.page.size_trigger_remaining_ms == 0
            )
        if self.kind == "size_listbox":
            return int(
                self.page.modal == "size"
                and not self.page.size_modal_unsupported
                and self.page.size_options_remaining_ms == 0
            )
        if self.kind == "size_options":
            return int(
                self.page.modal == "size"
                and not self.page.size_modal_unsupported
                and self.page.size_options_remaining_ms == 0
            ) * len(self.page.size_options)
        if self.kind == "size_option":
            return int(
                self.page.modal == "size"
                and self.page.size_options_remaining_ms == 0
            )
        if self.kind == "options":
            return 3
        if self.kind == "option":
            return 1
        if self.kind == "role_heading":
            if self.target == "상품 등록/조회/수정":
                return int(self.page.edit_mode)
            expected = {
                "description": PROSHOP_DESCRIPTION_MODAL_HEADING,
                "image": PROSHOP_IMAGE_MODAL_HEADING,
                "size": PROSHOP_SIZE_MODAL_HEADING,
            }.get(self.page.modal or "")
            return int(expected == self.target)
        if self.kind == "role_button":
            return int(self._role_button_exists())
        if self.kind == "text":
            if self.target == "이대로 나가면 입력한 정보가 모두 사라져요.":
                return int(self.page.leave_confirm_visible)
            if self.target == PROSHOP_SIZE_UNSUPPORTED_NOTICE:
                return int(
                    self.page.modal == "size" and self.page.size_modal_unsupported
                )
            return 1
        raise AssertionError(f"count unsupported for {self.kind}")

    def _role_button_exists(self) -> bool:
        name = str(self.target)
        if name == EDIT_MODE_LABEL:
            return not self.page.edit_mode
        if name == EDIT_MODE_EXIT_LABEL:
            return self.page.edit_mode
        if name == "검색하기":
            return True
        if name == SAVE_SELECTED_LABEL:
            return self.page.edit_mode
        if name == PROSHOP_DESCRIPTION_DONE_LABEL:
            return self.page.modal == "description"
        if name == PROSHOP_IMAGE_DONE_LABEL:
            return self.page.modal == "image"
        if name == PROSHOP_SIZE_PICK_DONE_LABEL:
            return self.page.modal == "size" and not self.page.size_modal_unsupported
        if name == PROSHOP_SIZE_DONE_LABEL:
            return self.page.modal == "size" and not self.page.size_modal_unsupported
        if name == PROSHOP_HIDE_CONFIRM_LABEL:
            return self.page.modal == "hide-confirm"
        if name == PROSHOP_DELETE_CONFIRM_LABEL:
            return self.page.modal == "delete-confirm"
        if name == PROSHOP_SAVE_DONE_LABEL:
            return self.page.modal == "save"
        if name == "취소":
            return self.page.modal == "save"
        if name == "나가기":
            return self.page.leave_confirm_visible
        if name == "수정":
            return self.page.modal in {None, "description", "image", "size"}
        return False

    def filter(self, *, has: _ProshopLocator) -> _ProshopLocator:
        if self.kind != "options" or has.kind != "text":
            raise AssertionError("Unexpected fixture filter")
        return _ProshopLocator(self.page, "option", has.target)

    def locator(self, selector: str) -> _ProshopLocator:
        if self.kind == "row" and selector == MANAGE_PRICE_INPUT_SELECTOR:
            return _ProshopLocator(self.page, "field", (self.target, "price"))
        if self.kind == "row" and selector == MANAGE_NAME_INPUT_SELECTOR:
            return _ProshopLocator(self.page, "field", (self.target, "title"))
        if self.kind in {"product_table", "table_candidate"} and selector == (
            'thead th[role="columnheader"]'
        ):
            candidate = "product" if self.kind == "product_table" else self.target
            return _ProshopLocator(self.page, "candidate_headers", candidate)
        if self.kind == "row" and selector == MANAGE_CELLS_SELECTOR:
            return _ProshopLocator(self.page, "cells", self.target)
        if self.kind == "row" and selector == MANAGE_ROW_CHECKBOX_SELECTOR:
            return _ProshopLocator(self.page, "checkbox", self.target)
        if self.kind == "row" and selector == MANAGE_ROW_CHECKBOX_LABEL_SELECTOR:
            return _ProshopLocator(self.page, "checkbox_label", self.target)
        if self.kind == "row" and selector == MANAGE_ROW_CHECKBOX_LABEL_SELECTOR:
            return _ProshopLocator(self.page, "checkbox_label", self.target)
        if self.kind == "cell":
            row = self.target
            label = HEADERS[self.index or 0]
            if selector == "input":
                return _ProshopLocator(self.page, "no_inputs")
            if selector == MANAGE_NAME_INPUT_SELECTOR and label == "상품명":
                return _ProshopLocator(self.page, "field", (row, "title"))
            if selector == MANAGE_PRICE_INPUT_SELECTOR and label == "가격":
                return _ProshopLocator(self.page, "field", (row, "price"))
            if selector == PROSHOP_TAG_BUTTON_SELECTOR and label == "검색태그":
                return _ProshopLocator(self.page, "tag_buttons", row)
            if selector == PROSHOP_TAG_INPUT_SELECTOR and label == "검색태그":
                return _ProshopLocator(self.page, "tag_input", row)
        if self.kind == "body":
            raise AssertionError(f"Unexpected body child selector: {selector}")
        raise AssertionError(f"Uncaptured scoped locator: {self.kind=} {selector=}")

    def get_by_role(
        self, role: str, *, name: str, exact: bool = False
    ) -> _ProshopLocator:
        if role != "button" or not exact or self.kind != "cell":
            raise AssertionError(f"Uncaptured scoped role locator: {role=} {name=}")
        label = HEADERS[self.index or 0]
        if label == PROSHOP_HIDDEN_ACTION_COLUMN_LABEL:
            if name == UNHIDDEN_STATUS_LABEL:
                return _ProshopLocator(self.page, "hidden_text_action", self.target)
            if name == VISIBLE_PRODUCT_HIDE_BUTTON_LABEL:
                return _ProshopLocator(self.page, "visible_text_action", self.target)
            if name == HIDDEN_STATUS_LABEL:
                return _ProshopLocator(self.page, "visible_text_action", self.target)
            raise AssertionError(f"Uncaptured hidden-action button name: {name}")
        if label == "상세정보" and name in {
            PROSHOP_SIZE_EDIT_LABEL,
            PROSHOP_SIZE_EMPTY_LABEL,
        }:
            return _ProshopLocator(
                self.page, "상세정보_edit", self.target, name=name
            )
        if name != "수정":
            raise AssertionError(f"Uncaptured scoped button name: {name}")
        if label not in {"이미지", "상품 설명"}:
            raise AssertionError(f"수정 button used in unexpected column {label}")
        return _ProshopLocator(self.page, f"{label}_edit", self.target)

    def click(self) -> None:
        if self.kind == "option":
            if (
                self.page.filter_search_delay_polls > 0
                and self.page.stale_filter_rows is None
            ):
                # Selecting a radio does not re-render the table; the previous
                # filter's rows stay attached until the new search completes.
                self.page.stale_filter_rows = list(self.page.rows)
                self.page.stale_filter_count = self.page.filtered_row_count
                self.page.stale_filter_page_index = self.page.page_index
            self.page.hidden_filter = str(self.target)
            self.page.events.append(f"filter:{self.target}")
            return
        if self.kind == "date_range_all":
            self.page.date_range_all_selected = True
            self.page.events.append("date-range:ALL")
            return
        if self.kind == "checkbox":
            self.target.selected = not self.target.selected
            if self.target.selected:
                self.page.bulk_action_remaining_ms = (
                    self.page.bulk_action_enable_delay_ms
                )
            return
        if self.kind == "checkbox_label":
            self.target.selected = not self.target.selected
            if self.target.selected:
                self.page.bulk_action_remaining_ms = (
                    self.page.bulk_action_enable_delay_ms
                )
            return
        if self.kind == "bulk_action":
            operation = {
                BULK_HIDE_PRODUCT_SELECTOR: "hide",
                BULK_DELETE_PRODUCT_SELECTOR: "delete",
            }[str(self.target)]
            selected = [row for row in self.page.rows if row.selected]
            if not selected:
                raise AssertionError("Batch action requires selected rows")
            if operation == "hide":
                self.page.pending_hidden_rows = selected
                self.page.modal = "hide-confirm"
                self.page.events.append("hide-confirm-open")
                return
            self.page.pending_delete_rows = selected
            self.page.last_delete_response = None
            self.page.modal = "delete-confirm"
            self.page.events.append("delete-confirm-open")
            return
        if self.kind == "tag_button":
            assert self.index is not None
            removed = self.target.tags.pop(self.index)
            self.page.events.append(f"tag-delete:{removed}")
            return
        if self.kind == "size_option":
            self.page.pending_modal_size = self.page.size_options[self.index or 0]
            self.page.events.append(f"size-option:{self.page.pending_modal_size}")
            return
        if self.kind == "image_delete_button":
            assert self.index is not None
            if self.page.image_delete_delay_ms:
                self.page.pending_image_delete = True
                self.page.image_delete_remaining_ms = self.page.image_delete_delay_ms
                self.page.events.append("image-delete-start")
            else:
                self.page.modal_images.pop(self.index)
                self.page.events.append("image-delete-complete")
            return
        if self.kind == "modal_close":
            if self.page.leave_confirmation_on_close:
                self.page.leave_confirm_visible = True
                self.page.events.append("leave-confirm-open")
            else:
                self.page.modal = None
                self.page.events.append("modal-close")
            return
        if self.kind == "size_trigger":
            self.page.events.append("size-dropdown-open")
            return
        if self.kind == "hidden_text_action":
            self.target.hidden = False
            self.target.dirty = True
            self.page.unhide_clicks += 1
            self.page.set_hidden_response([self.target], hidden=False)
            self.page.events.append(f"row-unhide:{self.target.pid}")
            return
        if self.kind == "visible_text_action":
            self.target.hidden = True
            self.target.dirty = True
            self.page.set_hidden_response([self.target], hidden=True)
            self.page.events.append(f"row-hide:{self.target.pid}")
            return
        if self.kind == "이미지_edit":
            self.page.modal = "image"
            self.page.modal_row = self.target
            if self.page.image_initial_render_delay_ms:
                self.page.modal_images = []
                self.page.pending_existing_images = list(self.target.images)
                self.page.image_initial_render_remaining_ms = (
                    self.page.image_initial_render_delay_ms
                )
            else:
                self.page.modal_images = list(self.target.images)
            self.page.events.append("image-modal-open")
            return
        if self.kind == "상품 설명_edit":
            self.page.modal = "description"
            self.page.modal_row = self.target
            self.page.modal_description = self.target.description
            self.page.events.append("description-modal-open")
            return
        if self.kind == "상세정보_edit":
            self.page.modal = "size"
            self.page.modal_row = self.target
            self.page.modal_size = self.target.size
            self.page.pending_modal_size = self.target.size
            self.page.size_modal_unsupported = not self.target.size_supported
            self.page.size_trigger_remaining_ms = (
                self.page.size_trigger_render_delay_ms
            )
            self.page.size_options_remaining_ms = (
                self.page.size_options_render_delay_ms
            )
            self.page.events.append(f"size-button:{self.name}")
            self.page.events.append("size-modal-open")
            return
        if self.kind != "role_button":
            raise AssertionError(f"click unsupported for {self.kind}")
        name = str(self.target)
        if name == EDIT_MODE_LABEL:
            self.page.edit_mode = True
            self.page.events.append("edit-mode")
        elif name == "검색하기":
            self.page.page_index = 0
            for row in self.page.all_rows:
                row.selected = False
            filtered = self.page.all_rows
            if self.page.hidden_filter == "숨김":
                filtered = [row for row in filtered if row.hidden]
            elif self.page.hidden_filter == "숨김해제":
                filtered = [row for row in filtered if not row.hidden]
            if self.page.title_query:
                filtered = [
                    row for row in filtered if self.page.title_query in row.title
                ]
            self.page.search_result_pids = {row.pid for row in filtered}
            self.page.search_delay_remaining = self.page.search_delay_ms
            if (
                self.page.filter_search_delay_polls > 0
                and self.page.stale_filter_rows is not None
            ):
                self.page.filter_search_pending_polls = (
                    self.page.filter_search_delay_polls
                )
            if self.page.exit_edit_mode_after_search:
                self.page.edit_mode = False
            self.page.events.append("search")
        elif name == PROSHOP_DESCRIPTION_DONE_LABEL:
            assert self.page.modal_row is not None
            self.page.modal_row.description = self.page.modal_description
            self.page.modal_row.dirty = True
            self.page.modal = None
            self.page.events.append("description-done")
        elif name == PROSHOP_IMAGE_DONE_LABEL:
            assert self.page.modal_row is not None
            self.page.modal_row.images = list(self.page.modal_images)
            self.page.modal_row.dirty = True
            self.page.modal = None
            self.page.events.append("image-done")
        elif name == PROSHOP_SIZE_PICK_DONE_LABEL:
            self.page.modal_size = self.page.pending_modal_size
            self.page.events.append("size-pick-done")
        elif name == PROSHOP_SIZE_DONE_LABEL:
            assert self.page.modal_row is not None
            self.page.modal_row.size = self.page.modal_size
            self.page.modal_row.dirty = True
            self.page.modal = None
            self.page.events.append("size-done")
        elif name == PROSHOP_HIDE_CONFIRM_LABEL:
            changed_rows = list(self.page.pending_hidden_rows)
            for row in changed_rows:
                row.hidden = True
                row.selected = False
                row.dirty = True
            self.page.set_hidden_response(changed_rows, hidden=True)
            self.page.pending_hidden_rows.clear()
            self.page.server_rows = deepcopy(self.page.all_rows)
            self.page.modal = None
            self.page.events.append(
                f"batch-hide:{','.join(row.pid for row in changed_rows)}"
            )
        elif name == PROSHOP_DELETE_CONFIRM_LABEL:
            deleted_rows = list(self.page.pending_delete_rows)
            remote_ids = [row.pid for row in deleted_rows]
            self.page.events.append("delete-confirm-click")
            request_url = (
                f"https://api.bunjang.co.kr{PROSHOP_DELETE_API_PATH}"
                f"?pids={quote(','.join(remote_ids), safe='')}"
            )
            self.page.last_delete_response = SimpleNamespace(
                url=request_url,
                request=SimpleNamespace(method=PROSHOP_DELETE_API_METHOD),
                ok=True,
                status=204,
            )
            self.page.events.append("delete-api-response")
            for row in deleted_rows:
                self.page.all_rows.remove(row)
                row.selected = False
            self.page.server_rows = deepcopy(self.page.all_rows)
            self.page.pending_delete_rows.clear()
            self.page.modal = None
            self.page.events.append("delete-modal-dismissed")
        elif name == SAVE_SELECTED_LABEL:
            self.page.modal = "save"
            self.page.events.append("save-confirm-open")
        elif name == PROSHOP_SAVE_DONE_LABEL:
            for row in self.page.rows:
                if row.selected:
                    row.dirty = False
                    if self.page.clear_tag_display_after_save:
                        row.display_tag_texts = []
                    elif self.page.saved_tag_texts_transform:
                        row.display_tag_texts = [
                            f"  #{tag.swapcase()} {symbol} "
                            for tag, symbol in zip(
                                reversed(row.tags),
                                ("×", "✕", "×", "✕", "×"),
                                strict=False,
                            )
                        ]
            payload = [
                {
                    "pid": row.pid,
                    "keywords": list(row.tags),
                    "price": int(row.price.replace(",", "")),
                }
                for row in self.page.rows
                if row.selected
            ]
            request = SimpleNamespace(method="PATCH", post_data_json=payload)
            self.page.last_save_response = SimpleNamespace(
                url="https://api.bunjang.co.kr/api/pms/v2/products-bulk",
                request=request,
                ok=True,
                status=200,
            )
            self.page.server_rows = deepcopy(self.page.all_rows)
            self.page.save_clicks += 1
            self.page.modal = None
            if self.page.exit_edit_mode_after_save:
                self.page.edit_mode = False
            self.page.events.append("save-complete")
        elif name == "취소":
            self.page.modal = None
            self.page.events.append("save-cancel")
        elif name == "나가기":
            self.page.leave_confirm_visible = False
            self.page.modal = None
            self.page.events.append("leave-confirm-click")
        else:
            raise AssertionError(f"Uncaptured button click: {name}")

    def scroll_into_view_if_needed(self) -> None:
        if self.kind != "cell":
            raise AssertionError("Scroll requested for a non-cell locator")
        label = HEADERS[self.index or 0]
        self.page.events.append(f"cell-scrolled:{self.target.pid}:{label}")
        if label == "검색태그":
            self.page.tag_cells_scrolled.add(self.target.pid)
            self.page.events.append(f"tag-cell-scrolled:{self.target.pid}")

    def count_or_length(self) -> int:
        return self.count()

    def inner_text(self) -> str:
        if self.kind == "header":
            return str(self.target)
        if self.kind == "row":
            return self.target.pid
        if self.kind == "cell":
            row = self.target
            label = HEADERS[self.index or 0]
            if label == "상품번호":
                return row.pid
            if label == "상품명":
                if (
                    not self.page.edit_mode
                    and self.page.normal_view_title_truncate
                    and len(row.title) > 16
                ):
                    return f"{row.title[:16]}..."
                return row.title
            if label == "가격":
                return row.price
            if label == "상품 설명":
                if (
                    not self.page.edit_mode
                    and self.page.normal_view_description_text is not None
                ):
                    return self.page.normal_view_description_text
                if (
                    not self.page.edit_mode
                    and self.page.normal_view_description_truncate
                    and len(row.description) > 24
                ):
                    return f"{row.description[:24]}..."
                return row.description
            if label == "상세정보":
                return f"사이즈: {row.size}"
            if label == "조회수":
                return str(row.views)
            if label == "상품 등록일":
                return row.registered_at
            if label == "상품 수정일":
                return row.modified_at
            if label == "판매상태":
                return row.sale_status
            if label == "검색태그":
                return " ".join(f"#{tag}" for tag in row.tags)
            if label == PROSHOP_HIDDEN_ACTION_COLUMN_LABEL:
                return "숨김해제" if row.hidden else "상품숨김"
            return ""
        if self.kind == "body":
            if self.page.modal == "save":
                selected = sum(row.selected for row in self.page.rows)
                return f"선택하신 상품 {selected}개의 수정/편집내용을 저장하시겠습니까?"
            if self.page.modal == "delete-confirm":
                selected = len(self.page.pending_delete_rows)
                return f"선택하신 {selected}개의 상품을 삭제하시겠습니까?"
            if (
                self.page.search_delay_remaining == 0
                and self.page.filtered_row_count == 0
            ):
                return "데이터가 존재하지 않습니다 총 0개"
            return ""
        if self.kind == "role_heading":
            return str(self.target)
        if self.kind == "text":
            return str(self.target)
        if self.kind == "tag_button":
            assert self.index is not None
            return f"#{self.target.tags[self.index]}"
        if self.kind == "size_option":
            return str(self.target)
        raise AssertionError(f"inner_text unsupported for {self.kind}")

    def all_text_contents(self) -> list[str]:
        if self.kind == "headers":
            return list(HEADERS)
        if self.kind == "rows":
            return [row.pid for row in self.page.rows]
        if self.kind == "tag_buttons":
            return (
                list(self.target.display_tag_texts)
                if self.target.display_tag_texts is not None
                else [f"#{tag}" for tag in self.target.tags]
            )
        if self.kind == "image_delete_buttons":
            return ["" for _ in self.page.modal_images]
        if self.kind == "size_options":
            return list(self.page.size_options)
        raise AssertionError(f"all_text_contents unsupported for {self.kind}")

    def input_value(self) -> str:
        if self.kind == "field":
            row, field_name = self.target
            if (
                field_name == "price"
                and not self.page.edit_mode
                and self.page.normal_view_price_blank_remaining > 0
            ):
                return ""
            return str(getattr(row, field_name))
        if self.kind == "tag_input":
            return self.page.tag_input_value
        if self.kind == "description_textarea":
            return self.page.modal_description
        raise AssertionError(f"input_value unsupported for {self.kind}")

    def fill(self, value: str) -> None:
        if self.kind == "title_search":
            self.page.title_query = value
            self.page.events.append(f"title-search-fill:{value}")
            return
        if self.kind == "field":
            row, field_name = self.target
            setattr(row, field_name, value)
            row.dirty = True
            self.page.events.append(f"{field_name}-fill")
            return
        if self.kind == "tag_input":
            self.page.tag_input_value = value
            return
        if self.kind == "description_textarea":
            self.page.modal_description = value
            self.page.events.append("description-fill")
            return
        raise AssertionError(f"fill unsupported for {self.kind}")

    def press(self, key: str) -> None:
        if self.kind != "tag_input" or key != "Enter":
            raise AssertionError(f"Uncaptured key input {self.kind=} {key=}")
        tag = self.page.tag_input_value.strip().lstrip("#")
        if tag:
            self.target.tags.append(tag)
            self.target.dirty = True
            self.page.events.append(f"tag-enter:{tag}")
        self.page.tag_input_value = ""

    def set_input_files(self, paths: str | Sequence[str]) -> None:
        if self.kind != "image_file_input" or self.page.modal != "image":
            raise AssertionError("File upload requested outside the image edit modal")
        selected = [paths] if isinstance(paths, str) else list(paths)
        if len(selected) != 1:
            raise AssertionError("PC Proshop fixture accepts images one at a time")
        path = str(selected[0])
        self.page.events.append(f"image-file-selected:{Path(path).name}")
        if self.page.image_upload_delay_ms:
            self.page.pending_image_upload = path
            self.page.image_upload_remaining_ms = self.page.image_upload_delay_ms
        else:
            self.page.modal_images.append(path)
            self.page.uploaded_file_order.append(path)
            self.page.image_done_remaining_ms = self.page.image_done_enable_delay_ms
            self.page.events.append("image-upload-complete")

    def get_attribute(self, name: str) -> str | None:
        if self.kind == "option" and name == "data-selected":
            return str(self.page.hidden_filter == self.target).lower()
        return None

    def is_enabled(self) -> bool:
        if self.kind == "role_button" and self.target == EDIT_MODE_LABEL:
            return not (
                self.page.edit_button_disabled_when_no_results
                and self.page.search_result_pids == set()
            )
        if self.kind == "bulk_action":
            return self.count() == 1 and self.page.bulk_action_remaining_ms <= 0
        if self.kind == "role_button" and self.target == PROSHOP_IMAGE_DONE_LABEL:
            return (
                self.page.modal == "image"
                and self.page.pending_image_upload is None
                and self.page.image_done_remaining_ms <= 0
            )
        if self.kind == "role_button" and self.target == PROSHOP_SIZE_DONE_LABEL:
            return (
                self.page.modal == "size"
                and self.page.modal_row is not None
                and self.page.modal_size != self.page.modal_row.size
            )
        return self.count() == 1

    def is_visible(self) -> bool:
        return self.count() > 0

    def is_checked(self) -> bool:
        if self.kind != "checkbox":
            raise AssertionError("is_checked used on a non-checkbox")
        return bool(self.target.selected)

    def wait_for(self, *, state: str, timeout: int | None = None) -> None:
        _ = timeout
        present = self.count() > 0
        if self.kind == "delete_backdrop" and state == "detached" and not present:
            self.page.events.append("wait-delete-backdrop-detached")
        if (
            self.kind == "role_button"
            and self.target == PROSHOP_DELETE_CONFIRM_LABEL
            and state == "detached"
            and not present
        ):
            self.page.events.append("wait-delete-confirm-detached")
        while (
            state == "visible"
            and not present
            and (
                self.page.search_delay_remaining > 0
                or self.page.image_initial_render_remaining_ms > 0
                or self.page.size_trigger_remaining_ms > 0
                or self.page.size_options_remaining_ms > 0
            )
        ):
            self.page.wait_for_timeout(100)
            present = self.count() > 0
        if (state == "visible" and not present) or (state in {"detached", "hidden"} and present):
            raise AssertionError(f"Locator state mismatch: {self.kind=} {state=}")


class _ProshopTransport:
    def __init__(self, page: _ProshopPage) -> None:
        self.page = page

    @contextmanager
    def acquire_session(self, _reason: str) -> Iterator[None]:
        yield

    def ensure_single_tab(self) -> None:
        return

    def acquire_primary_page(self) -> _ProshopPage:
        return self.page


class _RemoteOpsAdapter(BunjangAdapter):
    def __init__(self) -> None:
        super().__init__(transport=cast(Any, object()))
        self.full_update_calls: list[tuple[str, bool, tuple[str, ...]]] = []
        self.hidden_results: dict[str, bool] = {}
        self.delete_results: dict[str, bool] = {}

    def update_listing_full(
        self,
        listing: ChannelListing,
        sku: Sku,
        media_paths: Sequence[str | Path],
        *,
        update_images: bool = True,
    ) -> MutationOutcome:
        self.full_update_calls.append(
            (sku.sku_id, update_images, tuple(str(path) for path in media_paths))
        )
        return MutationOutcome.verified_ok(
            remote_listing_id=listing.remote_listing_id,
            updated_price_krw=sku.base_list_price_krw,
        )

    def update_listings_in_proshop_edit_mode(
        self,
        items: Sequence[BunjangEditItem],
        *,
        page_saved_callback: Any = None,
    ) -> dict[str, MutationOutcome]:
        results = {
            item.sku.sku_id: self.update_listing_full(
                item.listing,
                item.sku,
                item.media_paths,
                update_images=item.update_images,
            )
            for item in items
        }
        if page_saved_callback is not None:
            override = page_saved_callback(items, results)
            if override is not None:
                results.update(override)
        return results

    def set_listing_hidden(
        self, listing: ChannelListing, *, hidden: bool
    ) -> MutationOutcome:
        success = self.hidden_results.get(listing.remote_listing_id or "", True)
        if success:
            return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail="injected hidden-state failure",
        )

    def set_listings_hidden_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        hidden: bool,
        page_callback: Any = None,
    ) -> dict[str, MutationOutcome]:
        results = {
            listing.listing_id: self.set_listing_hidden(listing, hidden=hidden)
            for listing in listings
        }
        if page_callback is not None:
            override = page_callback(listings, results)
            if override is not None:
                results.update(override)
        return results

    def delete_listing_remote(self, listing: ChannelListing) -> MutationOutcome:
        success = self.delete_results.get(listing.remote_listing_id or "", True)
        if success:
            return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail="injected remote-delete failure",
        )


    def delete_listings_remote_batch(
        self,
        listings: Sequence[ChannelListing],
        *,
        page_callback: Any = None,
    ) -> dict[str, MutationOutcome]:
        results = {listing.listing_id: self.delete_listing_remote(listing) for listing in listings}
        if page_callback is not None:
            override = page_callback(listings, results)
            if override is not None:
                results.update(override)
        return results

class _FixtureBatchAdapter(BunjangAdapter):
    @staticmethod
    def _manage_columns(_page: Any) -> dict[str, int]:
        return {
            "상품번호": 1,
            "상품명": 2,
            "가격": 4,
            PROSHOP_HIDDEN_ACTION_COLUMN_LABEL: 7,
            "판매상태": 12,
        }


def _runtime(db: Any, adapter: BunjangAdapter) -> NnosRuntime:
    registry = ChannelRegistry()
    registry.register(adapter)
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = db
    runtime.channel_registry = registry
    runtime.unit_of_work = LedgerUnitOfWork(db)
    return runtime


def _add_sku_and_listing(
    db: Any,
    *,
    suffix: str,
    status: ListingStatus = ListingStatus.ACTIVE,
    dirty_fields: list[str] | None = None,
    remote_id: str | None = None,
    remote_title: str | None = None,
) -> tuple[str, ChannelListing]:
    attributes: dict[str, Any] = {
        "bunjang_hidden": status == ListingStatus.DELISTED,
        "bunjang_sync_dirty": bool(dirty_fields),
        "bunjang_dirty_fields": list(dirty_fields or []),
        "hashtags": ["데일리", "신상"],
    }
    if remote_title is not None:
        attributes["bunjang_remote_title"] = remote_title
    sku = SkuRepository(db).create_sku(
        sku_code=f"BJ-PR64-{suffix}",
        content_uid=f"pr64-{suffix}",
        state=SkuState.LISTED,
        title=f"원장 상품 {suffix}",
        description="원장 상세 설명입니다. 사진과 상태를 확인해 주세요.",
        base_list_price_krw=31_000,
        attributes=attributes,
    )
    assigned_remote_id = remote_id or f"900000{suffix[-2:]}"
    listing = ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=assigned_remote_id,
        remote_url=f"https://m.bunjang.co.kr/products/{assigned_remote_id}",
        listed_price_krw=20_000,
        listing_status=status,
    )
    return sku.sku_id, listing


def test_fixture_captures_verified_pc_proshop_edit_modals() -> None:
    soup = BeautifulSoup(FIXTURE.read_text(encoding="utf-8"), "html.parser")
    assert len(soup.select(MANAGE_NAME_INPUT_SELECTOR)) == 2
    assert len(soup.select(MANAGE_PRICE_INPUT_SELECTOR)) == 2
    assert len(soup.select(PROSHOP_TAG_INPUT_SELECTOR)) == 1
    assert soup.select_one(HIDDEN_STATUS_FILTER_SELECTOR) is not None
    tables = soup.select("table")
    product_tables = [
        table
        for table in tables
        if table.select('thead th[role="columnheader"]')
    ]
    assert len(product_tables) == 1
    assert len(tables) == 2
    hidden_labels = [
        option.get_text(strip=True)
        for option in soup.select(HIDDEN_STATUS_OPTIONS_SELECTOR)
    ]
    assert HIDDEN_STATUS_LABEL in hidden_labels
    assert UNHIDDEN_STATUS_LABEL in hidden_labels
    visible_action = soup.select("table tbody tr[role='row']")[1].select(
        "td[role='cell']"
    )[7].select_one("button")
    assert visible_action is not None
    assert visible_action.get("value") is None
    assert visible_action.get_text(strip=True) == VISIBLE_PRODUCT_HIDE_BUTTON_LABEL
    assert len(soup.select('#image-edit-modal input[type="file"][multiple]')) == 1
    assert len(soup.select('#image-edit-modal button[aria-label="이미지 삭제"]')) == 2
    assert soup.select_one("#description-edit-modal textarea[name='description']") is not None
    description_done = soup.select_one("#description-edit-modal button[type='submit']")
    assert description_done is not None
    assert description_done.get_text(strip=True) == PROSHOP_DESCRIPTION_DONE_LABEL
    image_done = soup.select_one("#image-edit-modal button[type='submit']")
    assert image_done is not None
    assert image_done.get_text(strip=True) == PROSHOP_IMAGE_DONE_LABEL
    assert soup.select_one(
        f"#size-edit-modal {PROSHOP_SIZE_TRIGGER_SELECTOR}"
    ) is not None
    size_options = soup.select(PROSHOP_SIZE_OPTIONS_SELECTOR)
    assert {option.get_text(strip=True) for option in size_options} >= {
        "2XL",
        "기타 (상품설명에 작성)",
    }
    size_done = soup.select_one("#size-edit-modal button[type='submit']")
    assert size_done is not None
    assert size_done.get_text(strip=True) == PROSHOP_SIZE_PICK_DONE_LABEL
    assert soup.select_one("#size-edit-modal footer button").get_text(strip=True) == (
        PROSHOP_SIZE_DONE_LABEL
    )
    assert soup.select_one("#save-confirmation-modal").get_text(" ", strip=True).endswith(
        PROSHOP_SAVE_DONE_LABEL
    )


def test_update_listing_full_uses_pc_proshop_modal_flow_and_preserves_hidden_state(
    tmp_path: Path,
) -> None:
    image_paths = (tmp_path / "front.jpg", tmp_path / "back.jpg")
    for path in image_paths:
        path.write_bytes(b"fixture image")
    sku = Sku(
        sku_id="sku-proshop-hidden",
        sku_code="BJ-PROSHOP-HIDDEN",
        content_uid="proshop-hidden-content",
        state=SkuState.LISTED,
        title="  [M] 테스트 코트 네이비 및 추가 문구가 포함된 긴 제목입니다  ",
        brand="테스트브랜드",
        category="코트",
        description="원장에 기록된 상세 설명입니다. 상태와 치수를 확인해 주세요.",
        base_list_price_krw=37_000,
        attributes={"hashtags": ["남성의류", "코튼"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-hidden",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        auxiliary_table=True,
        supports_product_table_has=False,
        search_delay_ms=1_000,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, image_paths, update_images=True)

    expected_title = normalize_product_title(sku.title, max_length=40)
    expected_tags = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=expected_title,
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    saved = page.rows[0]
    assert outcome.succeeded and outcome.verified
    assert page.waited_ms >= 1_000
    assert page.auxiliary_table is True
    assert page.hidden_filter == "전체"
    assert page.events.count("filter:전체") == 1
    assert "filter:숨김" not in page.events
    assert "filter:숨김해제" not in page.events
    assert page.save_clicks == 1
    assert saved.title == expected_title and len(saved.title) <= 40
    assert saved.price == "37,000"
    assert saved.description == sku.description
    assert saved.tags == expected_tags
    assert saved.images == [str(path) for path in image_paths]
    assert saved.hidden is True
    assert page.all_rows[1].selected is False
    assert page.unhide_clicks == 0
    assert page.events.index("description-modal-open") < page.events.index("description-done")
    assert page.events.index("tag-delete:브랜드") < page.events.index(
        f"tag-enter:{expected_tags[0]}"
    )
    assert page.events.index("image-modal-open") < page.events.index(
        "image-file-selected:front.jpg"
    )
    assert page.events.index("save-confirm-open") < page.events.index("save-complete")
    assert page.events[-1] == "navigate-manage" or page.events[-1].startswith("modal-close")


def test_update_price_uses_all_status_proshop_scan_for_hidden_page_two_product() -> None:
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=1)
    target = page.all_rows[-1]
    target.hidden = True
    page.server_rows = deepcopy(page.all_rows)
    listing = ChannelListing(
        listing_id="listing-price-page-two-hidden",
        sku_id="sku-price-page-two-hidden",
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id=target.pid,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_price(listing, 42_000)

    assert outcome.succeeded and outcome.verified, outcome.error_detail
    assert outcome.updated_price_krw == 42_000
    assert page.save_clicks == 1
    assert page.hidden_filter == "전체"
    assert page.date_range_all_selected
    assert "next-page" in page.events
    assert page.all_rows[-1].price == "42000"
    assert page.all_rows[-1].hidden is True
    assert page.last_save_response is not None
    assert page.last_save_response.request.method == "PATCH"
    assert page.last_save_response.url.endswith("/api/pms/v2/products-bulk")
    assert page.last_save_response.request.post_data_json == [
        {"pid": target.pid, "keywords": list(target.tags), "price": 42_000}
    ]


def test_update_listing_skips_image_modal_when_images_are_not_dirty() -> None:
    sku = Sku(
        sku_id="sku-proshop-no-images",
        sku_code="BJ-PROSHOP-NO-IMAGES",
        content_uid="proshop-no-images-content",
        state=SkuState.LISTED,
        title="테스트 상품명",
        brand="테스트브랜드",
        category="코트",
        description="원장에 기록된 상세 설명입니다. 상태와 치수를 확인해 주세요.",
        base_list_price_krw=29_000,
    )
    listing = ChannelListing(
        listing_id="listing-proshop-no-images",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.save_clicks == 1
    assert not any(event.startswith("image-") for event in page.events)
    assert page.rows[0].hidden is True
    assert page.unhide_clicks == 0


def test_image_modal_upload_waits_for_each_file_in_source_order(
    tmp_path: Path,
) -> None:
    image_paths = tuple(tmp_path / f"ordered-{index}.jpg" for index in range(3))
    for path in image_paths:
        path.write_bytes(b"fixture image")
    sku = Sku(
        sku_id="sku-proshop-ordered-images",
        sku_code="BJ-PROSHOP-ORDERED-IMAGES",
        content_uid="proshop-ordered-images-content",
        state=SkuState.LISTED,
        title="Ordered fixture jacket",
        brand="Fixture brand",
        category="자켓",
        description="Fixture ordered image description with enough characters.",
        base_list_price_krw=31_000,
    )
    listing = ChannelListing(
        listing_id="listing-proshop-ordered-images",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        image_upload_delay_ms=450,
        image_delete_delay_ms=250,
        image_done_enable_delay_ms=350,
        image_initial_render_delay_ms=800,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, image_paths, update_images=True)

    assert outcome.succeeded and outcome.verified
    assert page.uploaded_file_order == [str(path) for path in image_paths]
    assert page.rows[0].images == [str(path) for path in image_paths]
    assert page.events.count("image-delete-complete") == 2
    assert page.events.index("image-modal-open") < page.events.index(
        "image-existing-rendered"
    )
    assert page.events.index("image-existing-rendered") < page.events.index(
        "image-delete-start"
    )
    selected = [
        event.removeprefix("image-file-selected:")
        for event in page.events
        if event.startswith("image-file-selected:")
    ]
    assert selected == [path.name for path in image_paths]
    completed_positions = [
        index
        for index, event in enumerate(page.events)
        if event == "image-upload-complete"
    ]
    selected_positions = [
        index
        for index, event in enumerate(page.events)
        if event.startswith("image-file-selected:")
    ]
    assert all(
        selected_position < completed_position
        for selected_position, completed_position in zip(
            selected_positions, completed_positions, strict=True
        )
    )
    assert page.events.index("image-upload-complete", completed_positions[-1]) < (
        page.events.index("image-done")
    )
    assert page.waited_ms >= 3 * 450


def test_unchanged_description_closes_modal_and_continues_to_dirty_images(
    tmp_path: Path,
) -> None:
    image_paths = (tmp_path / "same-front.jpg", tmp_path / "same-back.jpg")
    for path in image_paths:
        path.write_bytes(b"fixture image")
    sku = Sku(
        sku_id="sku-proshop-same-description",
        sku_code="BJ-PROSHOP-SAME-DESCRIPTION",
        content_uid="proshop-same-description-content",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        description="Fixture description already stored on the remote product.",
        base_list_price_krw=31_000,
        attributes={"hashtags": ["태그하나", "태그둘"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-same-description",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="900000001",
    )
    title = normalize_product_title(sku.title, max_length=40)
    tags = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=title,
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].title = title
    page.all_rows[0].price = f"{sku.base_list_price_krw:,}"
    page.all_rows[0].description = sku.description
    page.all_rows[0].tags = tags
    page.server_rows = deepcopy(page.all_rows)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, image_paths, update_images=True)

    assert outcome.succeeded and outcome.verified
    assert "description-modal-open" in page.events
    assert "modal-close" in page.events
    assert "description-done" not in page.events
    assert "title-fill" not in page.events
    assert "price-fill" not in page.events
    assert "description-fill" not in page.events
    assert not any(event.startswith("tag-delete:") for event in page.events)
    assert not any(event.startswith("tag-enter:") for event in page.events)
    assert "image-modal-open" in page.events
    assert "image-done" in page.events
    assert page.save_clicks == 1
    assert page.rows[0].description == sku.description
    assert page.rows[0].images == [str(path) for path in image_paths]
    assert page.rows[0].hidden is True


def test_fully_unchanged_proshop_row_skips_inputs_and_page_save() -> None:
    sku = Sku(
        sku_id="sku-proshop-noop",
        sku_code="BJ-PROSHOP-NOOP",
        content_uid="proshop-noop-content",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        description="Fixture description",
        base_list_price_krw=31_000,
        attributes={"hashtags": ["태그하나", "태그둘"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-noop",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="900000001",
    )
    title = normalize_product_title(sku.title, max_length=40)
    tags = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=title,
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].title = title
    page.all_rows[0].price = f"{sku.base_list_price_krw:,}"
    page.all_rows[0].description = sku.description
    page.all_rows[0].tags = tags
    page.server_rows = deepcopy(page.all_rows)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert outcome.metadata["no_op"] is True
    assert page.save_clicks == 0
    assert "title-fill" not in page.events
    assert "price-fill" not in page.events
    assert "description-done" not in page.events
    assert not any(event.startswith("tag-delete:") for event in page.events)
    assert not any(event.startswith("tag-enter:") for event in page.events)
    assert page.rows[0].hidden is True


def test_saved_proshop_tags_compare_without_order_case_or_close_glyph(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TAG-NORMALIZE",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert sku is not None
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        saved_tag_texts_transform=True,
        tag_cells_require_scroll=True,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    actual = adapter._tag_button_values(
        _ProshopLocator(page, "cell", page.rows[0], HEADERS.index("검색태그"))
    )
    expected = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=normalize_product_title(sku.title, max_length=40),
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    assert {tag.casefold() for tag in actual} == {tag.casefold() for tag in expected}
    assert any(event.startswith("tag-cell-scrolled:") for event in page.events)
    assert page.rows[0].display_tag_texts is not None
    assert any("×" in tag or "✕" in tag for tag in page.rows[0].display_tag_texts)


def test_save_payload_verifies_tags_when_proshop_edit_grid_clears_optimistic_tags(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TAG-GRID-CLEAR",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert sku is not None
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        clear_tag_display_after_save=True,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    expected_tags = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=normalize_product_title(sku.title, max_length=40),
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    assert outcome.succeeded and outcome.verified
    assert page.rows[0].display_tag_texts == []
    assert page.rows[0].tags == expected_tags
    assert page.last_save_response is not None
    saved_request = page.last_save_response.request.post_data_json
    assert saved_request[0]["keywords"] == expected_tags


def test_push_bunjang_uses_all_filter_and_repairs_actual_hidden_flag(
    ledger_db: Any,
) -> None:
    sku_id, _listing = _add_sku_and_listing(
        ledger_db,
        suffix="CROSS-FILTER",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000002",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.push_bunjang_updates([sku_id])

    repaired = SkuRepository(ledger_db).get_sku(sku_id)
    assert result["applied_sku_ids"] == [sku_id]
    assert result["failed_count"] == 0
    assert repaired is not None
    assert repaired.attributes["bunjang_hidden"] is False
    assert repaired.attributes["bunjang_sync_dirty"] is False
    assert repaired.attributes["bunjang_dirty_fields"] == []
    assert page.events.count("filter:전체") == 1
    assert "filter:숨김" not in page.events
    assert "filter:숨김해제" not in page.events
    assert page.events.count("search") == 3
    assert page.save_clicks == 1
    assert page.all_rows[1].hidden is False
    assert page.unhide_clicks == 0


def test_push_bunjang_images_includes_primary_studio_vton_first(
    ledger_db: Any,
    tmp_path: Path,
) -> None:
    sku_id, _listing = _add_sku_and_listing(
        ledger_db,
        suffix="PRIMARY-VTON",
        dirty_fields=["images"],
        remote_id="900000080",
    )
    source_path = tmp_path / "vton-source.jpg"
    vton_path = tmp_path / "vton-generated.jpg"
    source_path.write_bytes(b"source image")
    vton_path.write_bytes(b"generated studio image")
    repository = SkuRepository(ledger_db)
    repository.add_media(
        sku_id=sku_id,
        original_path=str(source_path),
        original_sha256="a" * 64,
        shot_type=ShotType.FRONT,
        sort_order=1,
        media_id="vton-source",
    )
    repository.add_media(
        sku_id=sku_id,
        original_path=str(source_path),
        original_sha256="b" * 64,
        studio_path=str(vton_path),
        shot_type=ShotType.FRONT,
        media_role=MediaRole.STUDIO_VTON,
        sort_order=0,
        is_primary=True,
        media_id="primary-vton",
    )
    for index in range(12):
        repository.add_media(
            sku_id=sku_id,
            original_path=str(source_path),
            original_sha256=f"{index + 1:064x}",
            shot_type=ShotType.ETC,
            sort_order=index + 2,
            media_id=f"extra-{index}",
        )
    captured: list[BunjangEditItem] = []

    class CaptureEditAdapter(BunjangAdapter):
        def update_listings_in_proshop_edit_mode(
            self,
            items: Sequence[BunjangEditItem],
            *,
            page_saved_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            captured.extend(items)
            outcomes = {
                item.sku.sku_id: MutationOutcome.verified_ok(
                    remote_listing_id=item.listing.remote_listing_id
                )
                for item in items
            }
            if page_saved_callback is not None:
                page_saved_callback(items, outcomes)
            return outcomes

    runtime = _runtime(ledger_db, CaptureEditAdapter(transport=cast(Any, object())))

    result = runtime.push_bunjang_updates([sku_id])

    assert result["applied_sku_ids"] == [sku_id]
    assert captured
    assert len(captured[0].media_paths) == 12
    assert captured[0].media_paths[0] == vton_path
    assert captured[0].update_images is True


def test_push_bunjang_updates_commits_page_batch_and_reports_progress(
    ledger_db: Any,
) -> None:
    first_id, first_listing = _add_sku_and_listing(
        ledger_db,
        suffix="BATCH-01",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    second_id, second_listing = _add_sku_and_listing(
        ledger_db,
        suffix="BATCH-02",
        dirty_fields=["price"],
        remote_id="900000002",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=1)
    page_commit_states: list[tuple[str, bool]] = []

    class ObservePageCommitAdapter(BunjangAdapter):
        def update_listings_in_proshop_edit_mode(
            self,
            items: Sequence[BunjangEditItem],
            *,
            page_saved_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            if page_saved_callback is None:
                return super().update_listings_in_proshop_edit_mode(items)

            def commit_and_observe(
                page_items: Sequence[BunjangEditItem],
                page_outcomes: Mapping[str, MutationOutcome],
            ) -> Mapping[str, MutationOutcome] | None:
                result = page_saved_callback(page_items, page_outcomes)
                for item in page_items:
                    current = SkuRepository(ledger_db).get_sku(item.sku.sku_id)
                    page_commit_states.append(
                        (
                            item.sku.sku_id,
                            current is not None
                            and current.attributes["bunjang_sync_dirty"] is False,
                        )
                    )
                return result

            return super().update_listings_in_proshop_edit_mode(
                items,
                page_saved_callback=commit_and_observe,
            )

    runtime = _runtime(
        ledger_db,
        ObservePageCommitAdapter(transport=cast(Any, _ProshopTransport(page))),
    )
    progress: list[tuple[int, int, str]] = []

    result = runtime.push_bunjang_updates(
        [first_id, second_id],
        progress_callback=lambda current, total, sku_id: progress.append(
            (current, total, sku_id)
        ),
    )

    repository = SkuRepository(ledger_db)
    updated_first = repository.get_sku(first_id)
    updated_second = repository.get_sku(second_id)
    assert result["applied_sku_ids"] == [first_id, second_id]
    assert result["failed_count"] == 0
    assert updated_first is not None
    assert updated_first.attributes["bunjang_sync_dirty"] is False
    assert updated_first.attributes["bunjang_dirty_fields"] == []
    assert updated_second is not None
    assert updated_second.attributes["bunjang_sync_dirty"] is False
    assert updated_second.attributes["bunjang_dirty_fields"] == []
    assert updated_first.attributes["bunjang_hidden"] is True
    assert updated_second.attributes["bunjang_hidden"] is False
    assert ListingRepository(ledger_db).get_listing(first_listing.listing_id).listed_price_krw == (
        updated_first.base_list_price_krw
    )
    assert ListingRepository(ledger_db).get_listing(second_listing.listing_id).listed_price_krw == (
        updated_second.base_list_price_krw
    )
    assert page.save_clicks == 2
    assert page.events.count("filter:전체") == 1
    assert page.events.count("next-page") == 1
    assert "filter:숨김" not in page.events
    assert "filter:숨김해제" not in page.events
    assert page.all_rows[0].hidden is True and page.all_rows[1].hidden is False
    assert page.unhide_clicks == 0
    assert progress == [(1, 2, first_id), (2, 2, second_id)]
    assert page_commit_states == [(first_id, True), (second_id, True)]


def test_first_run_commits_when_saved_row_moves_to_page_one_by_modified_sort(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="SORT-MOVE",
        dirty_fields=["title", "description"],
        remote_id="900000002",
    )
    listings = ListingRepository(ledger_db)
    listings.update_listing(
        listing.listing_id,
        last_synced_at=None,
        error_detail="이전 번개장터 수정 실패 이력",
    )

    class ModifiedSortAfterSavePage(_ProshopPage):
        reordered = False

        def wait_for_timeout(self, milliseconds: int) -> None:
            super().wait_for_timeout(milliseconds)
            if self.reordered or "save-complete" not in self.events:
                return
            edited = next(row for row in self.all_rows if row.pid == "900000002")
            others = [row for row in self.all_rows if row is not edited]
            self.all_rows = [edited, *others]
            self.server_rows = deepcopy(self.all_rows)
            self.reordered = True
            self.events.append("modified-sort-reorder")

    page = ModifiedSortAfterSavePage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=1,
    )
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(
            transport=cast(Any, _ProshopTransport(page)),
            verify_timeout_ms=2_000,
            poll_interval_ms=50,
        ),
    )

    result = runtime.push_bunjang_updates([sku_id])

    updated_sku = SkuRepository(ledger_db).get_sku(sku_id)
    synced_listing = listings.get_listing(listing.listing_id)
    assert result["applied_sku_ids"] == [sku_id]
    assert result["failed_count"] == 0
    assert page.reordered is True
    assert page.page_index == 1
    assert page.rows[0].pid != "900000002"
    assert updated_sku is not None
    assert updated_sku.attributes["bunjang_sync_dirty"] is False
    assert updated_sku.attributes["bunjang_dirty_fields"] == []
    assert synced_listing is not None
    assert synced_listing.last_synced_at
    assert synced_listing.error_detail == ""


def test_success_commit_backfills_last_synced_at_and_clears_previous_error(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="COMMIT-META",
        dirty_fields=["title"],
        remote_id="900000078",
    )
    listings = ListingRepository(ledger_db)
    listings.update_listing(
        listing.listing_id,
        last_synced_at=None,
        error_detail="이전 실패 이력",
    )

    class EmptyMutationTimestampAdapter(BunjangAdapter):
        def update_listings_in_proshop_edit_mode(
            self,
            items: Sequence[BunjangEditItem],
            *,
            page_saved_callback: Any = None,
        ) -> dict[str, MutationOutcome]:
            results = {
                item.sku.sku_id: MutationOutcome(
                    succeeded=True,
                    verified=True,
                    remote_listing_id=item.listing.remote_listing_id,
                    mutated_at="",
                    detail="번개장터 서버 저장 확인",
                )
                for item in items
            }
            if page_saved_callback is not None:
                override = page_saved_callback(items, results)
                if override is not None:
                    results.update(override)
            return results

    runtime = _runtime(
        ledger_db,
        EmptyMutationTimestampAdapter(transport=cast(Any, object())),
    )

    result = runtime.push_bunjang_updates([sku_id])

    updated_sku = SkuRepository(ledger_db).get_sku(sku_id)
    synced_listing = listings.get_listing(listing.listing_id)
    assert result["applied_sku_ids"] == [sku_id]
    assert updated_sku is not None
    assert updated_sku.attributes["bunjang_sync_dirty"] is False
    assert synced_listing is not None
    assert synced_listing.last_synced_at
    assert synced_listing.error_detail == ""


def test_title_search_uses_exact_pid_when_duplicate_title_rows_are_returned(
    ledger_db: Any,
) -> None:
    remote_title = "동일한 원격 상품명"
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TITLE-01",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
        remote_title=remote_title,
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = remote_title
    page.all_rows[0].hidden = True
    page.all_rows[1].pid = "900000099"
    page.all_rows[1].title = remote_title
    page.all_rows[1].hidden = True
    for index in range(3, 10):
        duplicate = deepcopy(page.all_rows[index % len(page.all_rows)])
        duplicate.pid = f"9000000{index:02d}"
        duplicate.title = remote_title
        duplicate.hidden = True
        page.all_rows.append(duplicate)
    page.all_rows[2].title = remote_title
    page.page_size = 20
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.push_bunjang_updates([sku_id])

    assert result["applied_sku_ids"] == [sku_id]
    assert page.all_rows[0].title == "원장 상품 TITLE-01"
    assert page.all_rows[1].title == remote_title
    assert len(page.all_rows) == 9
    assert all(row.title == remote_title for row in page.all_rows[1:])
    assert f"title-search-fill:{remote_title}" in page.events
    new_title_search = "title-search-fill:원장 상품 TITLE-01"
    assert new_title_search in page.events
    assert page.events.index("save-complete") < page.events.index(new_title_search)


def test_legacy_latin_diacritics_are_folded_before_proshop_save(
    ledger_db: Any,
) -> None:
    remote_title = "agnès b. old listing"
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="LATIN-FOLD",
        remote_id="900000001",
        remote_title=remote_title,
    )
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    sku = repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        title="agnès b. striped knit",
        brand="agnès b.",
        category="니트",
        description="Hermès · Chloé · Maison Kitsuné의 상세 설명입니다.",
        attributes={**sku.attributes, "hashtags": ["café", "déjà vu"]},
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=20)
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = remote_title
    page.server_rows = deepcopy(page.all_rows)

    class NoUnnecessaryReentryAdapter(BunjangAdapter):
        reentry_calls = 0

        def _ensure_proshop_edit_mode(
            self,
            active_page: Any,
            status_label: str = ALL_HIDDEN_STATUS_LABEL,
        ) -> dict[str, int]:
            self.reentry_calls += 1
            return super()._ensure_proshop_edit_mode(active_page, status_label)

    adapter = NoUnnecessaryReentryAdapter(
        transport=cast(Any, _ProshopTransport(page))
    )

    outcome = adapter.update_listings_in_proshop_edit_mode(
        (BunjangEditItem(listing=listing, sku=sku),)
    )[sku_id]

    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].title == "agnes b. striped knit"
    assert page.all_rows[0].description == (
        "Hermes · Chloe · Maison Kitsune의 상세 설명입니다."
    )
    assert "agnesb" in page.all_rows[0].tags
    assert "cafe" in page.all_rows[0].tags
    assert adapter.reentry_calls == 0


def test_disabled_edit_mode_after_empty_search_clears_filter_before_click() -> None:
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.hidden_filter = ALL_HIDDEN_STATUS_LABEL
    page.title_query = "no matching title"
    page.search_result_pids = set()
    page.edit_button_disabled_when_no_results = True
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    columns = adapter._ensure_proshop_edit_mode(page)

    assert columns
    assert page.title_query == ""
    assert page.search_result_pids == {row.pid for row in page.all_rows}
    assert page.edit_mode is True
    assert page.events.count("search") == 1
    assert page.events.index("search") < page.events.index("edit-mode")


def test_title_search_tries_current_sku_title_after_stale_remote_title(
    ledger_db: Any,
) -> None:
    remote_title = "직전 실행의 예전 원격 상품명"
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TITLE-CURRENT-FALLBACK",
        status=ListingStatus.DELISTED,
        dirty_fields=["description"],
        remote_id="900000001",
        remote_title=remote_title,
    )
    sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert sku is not None
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = sku.title
    page.all_rows[0].hidden = True
    page.page_size = 20
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.push_bunjang_updates([sku_id])

    searches = [
        event.removeprefix("title-search-fill:")
        for event in page.events
        if event.startswith("title-search-fill:")
        and event.removeprefix("title-search-fill:")
    ]
    assert result["applied_sku_ids"] == [sku_id]
    assert searches[:2] == [remote_title, sku.title]
    assert "next-page" not in page.events


def test_manage_row_id_reads_fixed_pid_cell_and_retries_detached_dom() -> None:
    class Cell:
        def __init__(self) -> None:
            self.reads = 0

        def inner_text(self) -> str:
            self.reads += 1
            if self.reads < 3:
                raise RuntimeError("Element is not attached to the DOM")
            return "  900000123  "

        def scroll_into_view_if_needed(self) -> None:
            raise AssertionError("Fixed PID cell must not be scrolled")

    class Cells:
        def __init__(self, cell: Cell) -> None:
            self.cell = cell

        def nth(self, index: int) -> Cell:
            assert index == 1
            return self.cell

    class Row:
        def __init__(self, cell: Cell) -> None:
            self.cells = Cells(cell)

        def locator(self, selector: str) -> Cells:
            assert selector == MANAGE_CELLS_SELECTOR
            return self.cells

    cell = Cell()

    remote_id = BunjangAdapter._manage_row_id(
        Row(cell), {"상품번호": 1}
    )

    assert remote_id == "900000123"
    assert cell.reads == 3


def test_title_search_waits_for_delayed_rows_and_restores_edit_mode() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        search_delay_ms=2_000,
        exit_edit_mode_after_search=True,
    )
    page.edit_mode = True
    page.all_rows[0].hidden = False
    page.server_rows = deepcopy(page.all_rows)

    assert BunjangAdapter._search_manage_product_title(page, page.all_rows[0].title)

    assert page.waited_ms >= 2_000
    assert page.edit_mode is True
    assert page.events.count("search") == 1
    assert page.events.index("search") < page.events.index("edit-mode")


def test_title_search_same_single_result_waits_for_stability() -> None:
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows = [page.all_rows[0]]
    page.all_rows[0].hidden = False
    page.server_rows = deepcopy(page.all_rows)
    page.page_size = 20
    page.edit_mode = True

    assert BunjangAdapter._search_manage_product_title(page, page.all_rows[0].title)

    assert page.waited_ms >= 1_200
    assert page.edit_mode is True


def test_legacy_sku_brand_is_used_as_transient_title_search_fallback(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TITLE-BRAND-FALLBACK",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        brand="브랜드 검색 폴백",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = "브랜드 검색 폴백 원격 상품명"
    page.all_rows[0].hidden = True
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.push_bunjang_updates([sku_id])

    saved = repository.get_sku(sku_id)
    assert result["applied_sku_ids"] == [sku_id]
    assert "title-search-fill:브랜드 검색 폴백" in page.events
    assert saved is not None
    assert saved.attributes["bunjang_remote_title"] == saved.title


def test_title_search_zero_results_clears_filter_and_falls_back_to_pages(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="TITLE-FALLBACK",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
        remote_title="판매자가 바꾼 과거 상품명",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = "웹에서 수동으로 바뀐 이름"
    page.all_rows[0].hidden = True
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.push_bunjang_updates([sku_id])

    assert result["applied_sku_ids"] == [sku_id]
    assert page.all_rows[0].title == "원장 상품 TITLE-FALLBACK"
    assert "title-search-fill:판매자가 바꾼 과거 상품명" in page.events
    assert "title-search-fill:" in page.events


def test_hidden_batch_uses_remote_title_search_with_exact_pid(
    ledger_db: Any,
) -> None:
    remote_title = "숨김 검색 대상 상품"
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="HIDE-TITLE",
        status=ListingStatus.ACTIVE,
        remote_id="900000001",
        remote_title=remote_title,
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = remote_title
    page.all_rows[0].hidden = False
    page.all_rows[1].pid = "900000099"
    page.all_rows[1].title = remote_title
    page.all_rows[1].hidden = False
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.set_bunjang_hidden_batch([sku_id], hidden=True)

    assert result["changed_count"] == 1, (result, page.events, result["failed"])
    assert page.all_rows[0].hidden is True
    assert page.all_rows[1].hidden is False
    assert "title-search-fill:" in page.events
    assert f"title-search-fill:{remote_title}" not in page.events
    assert page.events.count("filter:전체") == 1
    assert page.events.count("hide-confirm-open") == 1
    assert page.events.count("batch-hide:900000001") == 1
    assert page.last_state_response is not None
    assert page.last_state_response.request.post_data_json == [
        {"pid": 900000001, "isHidden": True}
    ]
    assert page.last_state_response.json()["data"]["updatedProducts"] == [
        {"pid": 900000001, "name": remote_title}
    ]


def test_hidden_batch_search_threshold_and_large_page_early_stop() -> None:
    fixture_html = FIXTURE.read_text(encoding="utf-8")
    remote_title = "Shared remote title for threshold test"

    def run_batch(count: int) -> tuple[_ProshopPage, dict[str, MutationOutcome]]:
        page = _ProshopPage(
            fixture_html,
            page_size=16 if count > PROSHOP_TITLE_SEARCH_MAX_ITEMS else 20,
            auxiliary_table=False,
        )
        template = deepcopy(page.all_rows[0])
        target_rows: list[_ProshopRow] = []
        listings: list[ChannelListing] = []
        for index in range(count):
            pid = f"930000{index:03d}"
            row = deepcopy(template)
            row.pid = pid
            row.title = remote_title
            row.hidden = False
            row.selected = False
            target_rows.append(row)
            listing = ChannelListing(
                listing_id=f"listing-threshold-{count}-{index}",
                sku_id=f"sku-threshold-{count}-{index}",
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                listed_price_krw=31_000,
                listing_status=ListingStatus.ACTIVE,
                remote_listing_id=pid,
                channel_payload={"bunjang_remote_title": remote_title},
            )
            listings.append(listing)
        if count > PROSHOP_TITLE_SEARCH_MAX_ITEMS:
            extra = deepcopy(template)
            extra.pid = "939999999"
            extra.title = "Unrequested trailing page row"
            extra.hidden = False
            target_rows.append(extra)
        page.all_rows = target_rows
        page.server_rows = deepcopy(target_rows)
        page.page_size = 16 if count > PROSHOP_TITLE_SEARCH_MAX_ITEMS else 20
        adapter = _FixtureBatchAdapter(
            transport=cast(Any, _ProshopTransport(page))
        )
        return page, adapter.set_listings_hidden_batch(listings, hidden=True)

    searched_page, searched_outcomes = run_batch(PROSHOP_TITLE_SEARCH_MAX_ITEMS)
    assert all(item.succeeded and item.verified for item in searched_outcomes.values())
    assert "title-search-fill:" in searched_page.events
    assert f"title-search-fill:{remote_title}" not in searched_page.events
    assert searched_page.events.count("filter:전체") == 1
    assert all(row.hidden for row in searched_page.all_rows)

    page_first, page_outcomes = run_batch(PROSHOP_TITLE_SEARCH_MAX_ITEMS + 1)
    assert all(item.succeeded and item.verified for item in page_outcomes.values())
    assert not any(
        event.startswith("title-search-fill:") and event != "title-search-fill:"
        for event in page_first.events
    )
    assert "next-page" not in page_first.events
    assert all(row.hidden for row in page_first.all_rows[:-1])
    assert page_first.all_rows[-1].hidden is False


def test_unhide_batch_uses_real_row_action_and_waits_for_api(
    ledger_db: Any,
) -> None:
    _sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="UNHIDE-ENABLE-DELAY",
        status=ListingStatus.DELISTED,
        remote_id="900000001",
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        auxiliary_table=False,
    )
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].hidden = True
    page.server_rows = deepcopy(page.all_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcomes = adapter.set_listings_hidden_batch([listing], hidden=False)

    outcome = outcomes[listing.listing_id]
    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].hidden is False
    assert page.events.count("filter:전체") == 1
    assert page.events.count("filter:숨김해제") == 0
    assert page.events.count("row-unhide:900000001") == 1
    assert page.last_state_response is not None
    assert page.last_state_response.request.post_data_json == [
        {"pid": 900000001, "isHidden": False}
    ]


def test_price_review_does_not_lock_push_and_push_clears_flag(
    ledger_db: Any,
) -> None:
    sku_id, _listing = _add_sku_and_listing(
        ledger_db,
        suffix="PRICE-REVIEW",
        status=ListingStatus.ACTIVE,
        dirty_fields=["title"],
        remote_id="900000002",
    )
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    attributes = dict(sku.attributes)
    attributes["price_review_required"] = True
    attributes["price_review_reason"] = "기존가 180,000원 대비 64,000원 급락"
    sku = repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        base_list_price_krw=64_000,
        attributes=attributes,
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    runtime = _runtime(
        ledger_db,
        _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    pushed = runtime.push_bunjang_updates([sku_id])
    saved = repository.get_sku(sku_id)
    assert pushed["applied_sku_ids"] == [sku_id], pushed
    assert pushed["failed_count"] == 0
    assert saved is not None
    assert saved.attributes["price_review_required"] is False
    assert saved.attributes["price_review_reason"] == ""


def test_price_review_does_not_lock_bunjang_unhide(ledger_db: Any) -> None:
    sku_id, _listing = _add_sku_and_listing(
        ledger_db,
        suffix="PRICE-REVIEW-UNHIDE",
        status=ListingStatus.DELISTED,
        remote_id="900000002",
    )
    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    attributes = dict(sku.attributes)
    attributes["price_review_required"] = True
    attributes["price_review_reason"] = "가격 검토 안내"
    repository.update_sku(
        sku_id,
        expected_lock_version=sku.lock_version,
        attributes=attributes,
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[1].hidden = True
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    unhide = runtime.set_bunjang_hidden_batch([sku_id], hidden=False)

    assert unhide["changed_sku_ids"] == [sku_id]
    assert unhide["skipped_count"] == 0
    unchanged_review = repository.get_sku(sku_id)
    assert unchanged_review is not None
    assert unchanged_review.attributes["price_review_required"] is True


def test_hide_request_already_hidden_repairs_local_state_without_clicking(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="HIDE-ALREADY-HIDDEN",
        status=ListingStatus.ACTIVE,
        remote_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), auxiliary_table=False)
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].hidden = True
    page.server_rows = deepcopy(page.all_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))

    result = _runtime(ledger_db, adapter).set_bunjang_hidden_batch([sku_id], hidden=True)

    refreshed_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)
    refreshed_sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert result["failed_count"] == 0
    assert result["changed_count"] == 1
    assert refreshed_listing is not None
    assert refreshed_listing.listing_status == ListingStatus.DELISTED
    assert refreshed_sku is not None and refreshed_sku.attributes["bunjang_hidden"] is True
    assert page.last_state_response is None
    assert "hide-confirm-open" not in page.events
    assert "row-unhide:900000001" not in page.events
    assert page.events.count("filter:전체") >= 1


def test_hide_request_finds_remote_visible_pid_when_local_state_is_delisted(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="HIDE-LOCAL-REMOTE-MISMATCH",
        status=ListingStatus.DELISTED,
        remote_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), auxiliary_table=False)
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].hidden = False
    page.server_rows = deepcopy(page.all_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))

    result = _runtime(ledger_db, adapter).set_bunjang_hidden_batch([sku_id], hidden=True)

    refreshed_sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert result["failed_count"] == 0
    assert result["changed_count"] == 1
    assert page.last_state_response is not None
    assert page.last_state_response.status == 200
    assert page.last_state_response.request.post_data_json == [
        {"pid": 900000001, "isHidden": True}
    ]
    assert refreshed_sku is not None and refreshed_sku.attributes["bunjang_hidden"] is True


def test_large_unhide_batch_reloads_rows_and_commits_each_verified_pid(
    ledger_db: Any,
) -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        auxiliary_table=False,
        page_size=20,
    )
    template = deepcopy(page.all_rows[0])
    target_rows: list[_ProshopRow] = []
    listings: list[ChannelListing] = []
    for index in range(25):
        pid = f"970000{index:03d}"
        row = deepcopy(template)
        row.pid = pid
        row.hidden = True
        row.selected = False
        target_rows.append(row)
        listings.append(
            ChannelListing(
                listing_id=f"listing-large-unhide-{index}",
                sku_id=f"sku-large-unhide-{index}",
                channel_code=ChannelCode.BUNJANG,
                account_id="default",
                listed_price_krw=31_000,
                listing_status=ListingStatus.DELISTED,
                remote_listing_id=pid,
            )
        )
    page.all_rows = target_rows
    page.server_rows = deepcopy(target_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))
    commits: list[str] = []

    def commit_each(
        changed: Sequence[ChannelListing],
        outcomes: Mapping[str, MutationOutcome],
    ) -> None:
        assert len(changed) == 1
        result = outcomes[changed[0].listing_id]
        assert result.succeeded and result.verified
        commits.append(changed[0].remote_listing_id or "")

    outcomes = adapter.set_listings_hidden_batch(
        listings,
        hidden=False,
        page_callback=commit_each,
    )

    assert len(outcomes) == len(listings)
    assert all(outcome.succeeded and outcome.verified for outcome in outcomes.values())
    assert len(commits) == len(listings)
    assert set(commits) == {listing.remote_listing_id for listing in listings}
    assert page.unhide_clicks == len(listings)
    assert not any(event == "filter:숨김해제" for event in page.events)
    assert all(not row.hidden for row in page.all_rows)


def test_unhide_batch_waits_for_all_filter_and_traverses_every_page() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=20,
        auxiliary_table=False,
        filter_search_delay_polls=12,
    )
    template = deepcopy(page.all_rows[0])
    target_indexes = {1, 4, 19, 20, 27, 38, 44}
    rows: list[_ProshopRow] = []
    for index in range(50):
        row = deepcopy(template)
        row.pid = f"95{index:07d}"
        row.title = f"숨김 일괄 해제 대상 {index:02d}"
        row.hidden = index in target_indexes
        row.selected = False
        row.dirty = False
        rows.append(row)
    listings = [
        ChannelListing(
            listing_id=f"listing-unhide-pages-{index}",
            sku_id=f"sku-unhide-pages-{index}",
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=31_000,
            listing_status=ListingStatus.DELISTED,
            remote_listing_id=rows[index].pid,
        )
        for index in sorted(target_indexes)
    ]
    page.all_rows = rows
    page.server_rows = deepcopy(rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))
    commits: list[str] = []
    committed_pages: list[int] = []

    def commit_each(
        changed: Sequence[ChannelListing],
        outcomes: Mapping[str, MutationOutcome],
    ) -> None:
        assert len(changed) == 1
        outcome = outcomes[changed[0].listing_id]
        assert outcome.succeeded and outcome.verified
        commits.append(changed[0].remote_listing_id or "")
        committed_pages.append(page.page_index)

    outcomes = adapter.set_listings_hidden_batch(
        listings,
        hidden=False,
        page_callback=commit_each,
    )

    assert len(outcomes) == len(listings)
    assert all(outcome.succeeded and outcome.verified for outcome in outcomes.values())
    assert set(commits) == {listing.remote_listing_id for listing in listings}
    assert page.unhide_clicks == len(listings)
    assert page.events.count("next-page") == 2
    assert set(committed_pages) == {0, 1, 2}
    target_pids = {listing.remote_listing_id for listing in listings}
    assert all(row.hidden is False for row in page.all_rows if row.pid in target_pids)
    assert page.events.index("filter:전체") < page.events.index("search")
    assert page.events.index("search") < page.events.index("row-unhide:950000001")
    assert page.goto_urls == [BUNJANG_MANAGE_URL]


def test_delete_batch_clears_zero_result_title_search_and_falls_back(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="DELETE-TITLE",
        remote_id="900000001",
        remote_title="판매자가 바꾼 삭제 대상의 예전 제목",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = listing.remote_listing_id or ""
    page.all_rows[0].title = "웹에서 변경된 현재 제목"
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.delete_bunjang_remote_and_ledger([sku_id])

    assert result["deleted_count"] == 1
    assert all(row.pid != listing.remote_listing_id for row in page.all_rows)
    assert "title-search-fill:판매자가 바꾼 삭제 대상의 예전 제목" in page.events
    assert "title-search-fill:" in page.events
    assert page.events.count("filter:전체") == 1
    assert page.last_delete_response is not None
    assert page.last_delete_response.request.method == "DELETE"
    assert page.last_delete_response.url.endswith(
        f"{PROSHOP_DELETE_API_PATH}?pids=900000001"
    )
    assert page.last_delete_response.ok is True
    delete_events = (
        "delete-confirm-open",
        "delete-confirm-click",
        "delete-api-response",
        "delete-modal-dismissed",
        "wait-delete-backdrop-detached",
        "wait-delete-confirm-detached",
    )
    event_indexes = [page.events.index(event) for event in delete_events]
    assert event_indexes == sorted(event_indexes)


def test_delete_batch_matches_all_pids_in_observed_comma_separated_request(
    ledger_db: Any,
) -> None:
    _first_sku_id, first_listing = _add_sku_and_listing(
        ledger_db, suffix="DELETE-MULTI-01", remote_id="900000001"
    )
    _second_sku_id, second_listing = _add_sku_and_listing(
        ledger_db, suffix="DELETE-MULTI-02", remote_id="900000002"
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].pid = first_listing.remote_listing_id or ""
    page.all_rows[1].pid = second_listing.remote_listing_id or ""
    page.server_rows = deepcopy(page.all_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcomes = adapter.delete_listings_remote_batch([first_listing, second_listing])

    assert all(
        outcomes[listing.listing_id].succeeded
        and outcomes[listing.listing_id].verified
        for listing in (first_listing, second_listing)
    )
    assert page.last_delete_response is not None
    assert page.last_delete_response.url.endswith(
        f"{PROSHOP_DELETE_API_PATH}?pids=900000001%2C900000002"
    )
    assert page.events.count("delete-confirm-click") == 1
    assert page.events.index("delete-api-response") < page.events.index(
        "wait-delete-backdrop-detached"
    )
    assert not page.all_rows


def test_saved_proshop_page_verifies_text_when_save_exits_edit_mode(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="VIEW-01",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert sku is not None
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        exit_edit_mode_after_save=True,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.edit_mode is False
    assert page.save_clicks == 1
    assert page.all_rows[0].title == normalize_product_title(sku.title, max_length=40)
    assert page.all_rows[0].price == f"{sku.base_list_price_krw:,}"
    assert page.all_rows[0].description == sku.description


def test_page_save_restores_all_filter_after_visible_filter_reset(
    ledger_db: Any,
) -> None:
    first_sku_id, _first_listing = _add_sku_and_listing(
        ledger_db,
        suffix="FILTER-01",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000001",
    )
    second_sku_id, _second_listing = _add_sku_and_listing(
        ledger_db,
        suffix="FILTER-02",
        status=ListingStatus.DELISTED,
        dirty_fields=["title", "description"],
        remote_id="900000002",
    )

    class VisibleFilterResetPage(_ProshopPage):
        """A save resets 숨김상태 to 노출, which is empty for all-hidden stock."""

        reset_save_clicks = 0

        @property
        def rows(self) -> list[_ProshopRow]:
            if self.hidden_filter == "노출":
                return []
            return super().rows

        @property
        def filtered_row_count(self) -> int:
            if self.hidden_filter == "노출":
                return 0
            return super().filtered_row_count

        def wait_for_timeout(self, milliseconds: int) -> None:
            super().wait_for_timeout(milliseconds)
            if self.save_clicks > self.reset_save_clicks:
                self.reset_save_clicks = self.save_clicks
                self.hidden_filter = "노출"
                self.events.append("filter-reset:노출")

    page = VisibleFilterResetPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=1,
    )
    for row in page.all_rows:
        row.hidden = True
    page.server_rows = deepcopy(page.all_rows)
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(
            transport=cast(Any, _ProshopTransport(page)),
            verify_timeout_ms=2_000,
            poll_interval_ms=50,
        ),
    )

    result = runtime.push_bunjang_updates([first_sku_id, second_sku_id])

    assert result["applied_sku_ids"] == [first_sku_id, second_sku_id]
    assert result["failed_count"] == 0
    assert page.save_clicks == 2
    assert page.events.count("filter:전체") == 2
    assert page.events.count("filter-reset:노출") == 2
    first_reset = page.events.index("filter-reset:노출")
    restored_all = page.events.index("filter:전체", first_reset)
    assert restored_all > first_reset
    assert "next-page" in page.events[restored_all:]
    first_sku = SkuRepository(ledger_db).get_sku(first_sku_id)
    second_sku = SkuRepository(ledger_db).get_sku(second_sku_id)
    assert first_sku is not None and second_sku is not None
    assert first_sku.attributes["bunjang_sync_dirty"] is False
    assert second_sku.attributes["bunjang_sync_dirty"] is False
    assert all(row.dirty is False for row in page.all_rows)


def test_ensure_proshop_edit_mode_restores_all_filter_from_empty_visible_page() -> None:
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    for row in page.all_rows:
        row.hidden = True
    page.server_rows = deepcopy(page.all_rows)
    page.hidden_filter = UNHIDDEN_STATUS_LABEL
    page.edit_mode = False
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    columns = adapter._ensure_proshop_edit_mode(page, ALL_HIDDEN_STATUS_LABEL)

    assert columns
    assert page.hidden_filter == ALL_HIDDEN_STATUS_LABEL
    assert page.edit_mode is True
    assert page.rows
    assert "filter:전체" in page.events
    assert page.events.index("filter:전체") < page.events.index("edit-mode")


def test_normal_view_mismatch_is_isolated_by_pid_after_bulk_save(
    ledger_db: Any,
) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    pids = ("900000031", "900000032", "900000033")
    for index, pid in enumerate(pids, start=1):
        sku_id, listing = _add_sku_and_listing(
            ledger_db, suffix=f"NORMAL-ISOLATE-{index}", remote_id=pid
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    class OneNormalRowMismatchesPage(_ProshopPage):
        def evaluate(self, expression: str, *_args: object) -> object:
            result = super().evaluate(expression, *_args)
            if "const required = ['상품번호'" in expression and self.save_clicks:
                assert isinstance(result, dict)
                snapshot_rows = result["rows"]
                assert isinstance(snapshot_rows, list)
                for row in snapshot_rows:
                    if row["상품번호"] == pids[1]:
                        row["상품명"] = "저장되지 않은 제목"
            return result

    mismatch_page = OneNormalRowMismatchesPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=3,
        exit_edit_mode_after_save=True,
    )
    mismatch_page.all_rows[0].pid = pids[0]
    mismatch_page.all_rows[1].pid = pids[1]
    third = deepcopy(mismatch_page.all_rows[0])
    third.pid = pids[2]
    mismatch_page.all_rows.append(third)
    mismatch_page.server_rows = deepcopy(mismatch_page.all_rows)
    adapter = BunjangAdapter(
        transport=cast(Any, _ProshopTransport(mismatch_page)),
        verify_timeout_ms=100,
        poll_interval_ms=10,
    )
    committed: list[tuple[tuple[str, ...], set[str]]] = []

    def commit_page(
        page_items: Sequence[BunjangEditItem],
        page_outcomes: Mapping[str, MutationOutcome],
    ) -> Mapping[str, MutationOutcome]:
        committed.append(
            (
                tuple(item.listing.remote_listing_id or "" for item in page_items),
                {sku_id for sku_id, outcome in page_outcomes.items() if outcome.succeeded},
            )
        )
        return page_outcomes

    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(BunjangEditItem(listing=listing, sku=sku) for sku, listing in entries),
        page_saved_callback=commit_page,
    )

    assert mismatch_page.last_save_response is not None
    assert mismatch_page.last_save_response.ok is True
    assert outcomes[entries[0][0].sku_id].succeeded is True
    assert outcomes[entries[2][0].sku_id].succeeded is True
    failed = outcomes[entries[1][0].sku_id]
    assert failed.succeeded is False and failed.reconcile_required is True
    assert "일반 보기 저장값 불일치 PID 900000032" in failed.error_detail
    assert "상품명 expected=" in failed.error_detail
    assert len(committed) == 1
    assert set(committed[0][0]) == {pids[0], pids[2]}
    assert committed[0][1] == {entries[0][0].sku_id, entries[2][0].sku_id}


def test_page_save_reenters_edit_mode_before_saving_following_page(
    ledger_db: Any,
) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    pids = ("900000041", "900000042")
    for index, pid in enumerate(pids, start=1):
        sku_id, listing = _add_sku_and_listing(
            ledger_db, suffix=f"REENTER-{index}", remote_id=pid
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=1,
        exit_edit_mode_after_save=True,
    )
    page.all_rows[0].pid = pids[0]
    second = deepcopy(page.all_rows[0])
    second.pid = pids[1]
    page.all_rows.append(second)
    page.server_rows = deepcopy(page.all_rows)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(BunjangEditItem(listing=listing, sku=sku) for sku, listing in entries)
    )

    assert all(outcomes[sku.sku_id].succeeded for sku, _listing in entries)
    assert page.save_clicks == 2
    first_save = page.events.index("save-complete")
    reentered = page.events.index("edit-mode", first_save + 1)
    next_page = page.events.index("next-page", reentered + 1)
    second_save = page.events.index("save-complete", next_page + 1)
    assert first_save < reentered < next_page < second_save


def test_next_page_timeout_reenters_and_resumes_remaining_pending_items(
    ledger_db: Any,
) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    pids = ("900000043", "900000044", "900000045", "900000046")
    for index, pid in enumerate(pids, start=1):
        sku_id, listing = _add_sku_and_listing(
            ledger_db, suffix=f"NEXT-PAGE-RETRY-{index}", remote_id=pid
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=2)
    page.all_rows[0].pid = pids[0]
    page.all_rows[1].pid = pids[1]
    for index, pid in enumerate(pids[2:], start=2):
        row = deepcopy(page.all_rows[index % 2])
        row.pid = pid
        row.title = f"Next page fixture {index}"
        page.all_rows.append(row)
    page.server_rows = deepcopy(page.all_rows)

    class FirstAdvanceTimesOutAdapter(BunjangAdapter):
        advance_calls = 0

        def _advance_manage_page(self, active_page: Any, counter_text: str) -> None:
            self.advance_calls += 1
            if self.advance_calls == 1:
                raise TimeoutError("injected next-page timeout")
            super()._advance_manage_page(active_page, counter_text)

    adapter = FirstAdvanceTimesOutAdapter(
        transport=cast(Any, _ProshopTransport(page))
    )
    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(BunjangEditItem(listing=listing, sku=sku) for sku, listing in entries)
    )

    assert all(outcomes[sku.sku_id].succeeded for sku, _listing in entries)
    assert adapter.advance_calls == 2
    assert page.save_clicks == 2
    assert page.goto_urls.count(BUNJANG_MANAGE_URL) >= 2


def test_page_save_fails_only_after_two_consecutive_attempts(
    ledger_db: Any,
) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    pids = tuple(f"90000005{index}" for index in range(5))
    for index, pid in enumerate(pids, start=1):
        sku_id, listing = _add_sku_and_listing(
            ledger_db, suffix=f"RESTART-LIMIT-{index}", remote_id=pid
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=1)
    page.all_rows[0].pid = pids[0]
    for pid in pids[1:]:
        row = deepcopy(page.all_rows[0])
        row.pid = pid
        page.all_rows.append(row)
    page.server_rows = deepcopy(page.all_rows)

    class AlwaysFailsToSaveAdapter(BunjangAdapter):
        save_calls = 0

        def _save_proshop_edit_page(self, active_page: Any, page_items: Any) -> None:
            self.save_calls += 1
            raise RuntimeError("injected original save cause")

    adapter = AlwaysFailsToSaveAdapter(transport=cast(Any, _ProshopTransport(page)))
    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(BunjangEditItem(listing=listing, sku=sku) for sku, listing in entries)
    )

    assert adapter.save_calls == 2
    assert all(outcome.reconcile_required for outcome in outcomes.values())
    assert all("연속 2회 저장 실패" in outcome.error_detail for outcome in outcomes.values())


def test_normal_view_verification_polls_empty_price_and_accepts_inputs_and_ellipses() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        normal_view_title_input=True,
        normal_view_price_input=True,
        normal_view_price_blank_polls=1,
        normal_view_title_truncate=True,
        normal_view_description_truncate=True,
    )
    page.edit_mode = False
    page.hidden_filter = "전체"
    row = page.all_rows[0]
    row.title = "A product title that is clipped in the normal view"
    row.price = "31,000"
    row.description = "A long product description that is ellipsized in normal view."
    prepared = SimpleNamespace(
        remote_id=row.pid,
        title=row.title,
        price_krw=31_000,
        description=row.description,
    )
    adapter = BunjangAdapter(
        transport=cast(Any, _ProshopTransport(page)),
        verify_timeout_ms=2_000,
        poll_interval_ms=100,
    )

    adapter._verify_proshop_normal_view(page, [prepared])

    assert page.waited_ms >= 100


def test_patch_verified_normal_view_reloads_once_for_delayed_dom_commit() -> None:
    class DelayedNormalViewPage(_ProshopPage):
        reload_count = 0

        def evaluate(self, expression: str, *_args: object) -> object:
            result = super().evaluate(expression, *_args)
            if (
                "const required = ['상품번호'" in expression
                and self.reload_count == 0
                and isinstance(result, dict)
            ):
                rows = result.get("rows")
                if isinstance(rows, list) and rows:
                    rows[0]["상품명"] = "아직 리렌더되지 않은 이전 제목"
            return result

        def reload(self, *, wait_until: str, timeout: int) -> None:
            assert wait_until == "domcontentloaded"
            assert timeout == 30_000
            self.reload_count += 1

    page = DelayedNormalViewPage(
        FIXTURE.read_text(encoding="utf-8"),
        normal_view_title_input=True,
        normal_view_price_input=True,
    )
    page.edit_mode = False
    page.hidden_filter = "전체"
    row = page.all_rows[0]
    row.title = "저장된 새 제목"
    row.price = "31,000"
    prepared = SimpleNamespace(
        remote_id=row.pid,
        title=row.title,
        price_krw=31_000,
        description=row.description,
    )
    adapter = BunjangAdapter(
        transport=cast(Any, _ProshopTransport(page)),
        verify_timeout_ms=8_000,
        poll_interval_ms=100,
    )

    failures = adapter._verify_proshop_normal_view(
        page, [prepared], patch_verified=True
    )

    assert failures == {}
    assert page.reload_count == 1
    assert page.waited_ms >= 1_000


def test_normal_view_description_ellipsis_ignores_collapsed_whitespace() -> None:
    displayed_description = "[ NINETY-NINE VINTAGE ]• ..."
    expected_description = (
        "[ NINETY-NINE VINTAGE ] • Ninetynine vintage long description"
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        normal_view_description_text=displayed_description,
    )
    page.edit_mode = False
    page.hidden_filter = "전체"
    row = page.all_rows[0]
    row.title = "Fixture jacket"
    row.price = "31,000"
    prepared = SimpleNamespace(
        remote_id=row.pid,
        title=row.title,
        price_krw=31_000,
        description=expected_description,
    )
    adapter = BunjangAdapter(
        transport=cast(Any, _ProshopTransport(page)),
        verify_timeout_ms=500,
        poll_interval_ms=50,
    )

    adapter._verify_proshop_normal_view(page, [prepared])


def test_live_proshop_sync_updates_remote_metadata_without_overwriting_dirty_sku(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="LIVE-SYNC-DIRTY",
        dirty_fields=["title", "price", "description", "tags"],
        remote_id="900000001",
        remote_title="Previous remote title",
    )
    _missing_sku_id, missing_listing = _add_sku_and_listing(
        ledger_db,
        suffix="LIVE-SYNC-MISSING",
        remote_id="900000099",
    )
    original_sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert original_sku is not None
    ListingRepository(ledger_db).update_listing(
        listing.listing_id,
        channel_payload={"existing_key": "preserve-me"},
    )

    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        auxiliary_table=False,
    )
    matched = page.all_rows[0]
    matched.pid = listing.remote_listing_id or ""
    matched.title = "Remote title observed live"
    matched.price = "36,500"
    matched.hidden = True
    matched.views = 87
    matched.registered_at = "2026.08.26"
    matched.modified_at = "2026.12.04"
    unregistered = deepcopy(page.all_rows[1])
    unregistered.pid = "990000001"
    unregistered.title = "Seller listing not in ledger"
    unregistered.hidden = False
    page.all_rows = [matched, unregistered]
    page.server_rows = deepcopy(page.all_rows)
    page.page_size = 20
    runtime = _runtime(
        ledger_db,
        BunjangAdapter(transport=cast(Any, _ProshopTransport(page))),
    )

    result = runtime.sync_bunjang_live_listings()

    synced_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)
    synced_sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert page.date_range_all_selected is True
    assert result["matched_count"] == 1
    assert result["visible_count"] == 0
    assert result["hidden_count"] == 1
    assert result["unregistered_count"] == 1
    assert result["unconfirmed_count"] == 1
    assert synced_listing is not None
    assert synced_listing.listing_status == ListingStatus.DELISTED
    assert synced_listing.channel_payload["existing_key"] == "preserve-me"
    assert synced_listing.channel_payload["bunjang_remote_title"] == (
        "Remote title observed live"
    )
    assert synced_listing.channel_payload["bunjang_remote_price_krw"] == 36_500
    assert synced_listing.channel_payload["bunjang_hidden"] is True
    assert synced_listing.channel_payload["bunjang_registered_at"] == "2026-08-26"
    assert synced_listing.channel_payload["bunjang_modified_at"] == "2026-12-04"
    assert synced_listing.channel_payload["bunjang_views"] == 87
    assert synced_listing.channel_payload["bunjang_likes"] is None
    assert synced_listing.channel_payload["bunjang_metrics_synced_at"].endswith(
        "+00:00"
    )
    assert synced_sku is not None
    assert synced_sku.attributes["bunjang_sync_dirty"] is True
    assert synced_sku.title == original_sku.title
    assert synced_sku.description == original_sku.description
    assert synced_sku.base_list_price_krw == original_sku.base_list_price_krw
    assert synced_sku.attributes["hashtags"] == original_sku.attributes["hashtags"]
    assert synced_sku.attributes["bunjang_remote_title"] == (
        "Remote title observed live"
    )
    assert synced_sku.attributes["bunjang_views"] == 87
    assert synced_sku.attributes["bunjang_likes"] is None
    assert synced_sku.attributes["bunjang_hidden"] is True
    assert ListingRepository(ledger_db).get_listing(missing_listing.listing_id) is not None


def test_live_sync_auto_links_pidless_photographed_sku_by_normalized_exact_title(
    ledger_db: Any,
) -> None:
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="AUTO-LINK-MAISON",
        content_uid="AUTO-LINK-MAISON-CONTENT",
        state=SkuState.PHOTOGRAPHED,
        title="Maison Kitsuné    Hoodie",
        brand="Maison Kitsuné",
        category="남성의류 맨투맨",
        gender_target=GenderTarget.MEN,
        size="M",
        base_list_price_krw=22_000,
    )

    class UnregisteredSnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": "960000001",
                        "bunjang_hidden": False,
                        "bunjang_remote_title": "MAISON KITSUNE hoodie",
                        "bunjang_remote_price_krw": 22_000,
                        "bunjang_views": 0,
                        "bunjang_likes": 0,
                    }
                ],
                "scanned_pages": 1,
                "scanned_rows": 1,
            }

    result = _runtime(ledger_db, UnregisteredSnapshotAdapter()).sync_bunjang_live_listings()

    linked = ListingRepository(ledger_db).find_by_remote_listing(
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="960000001",
    )
    refreshed_sku = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert result["auto_linked_count"] == 1, result
    assert result["matched_count"] == 1
    assert result["unregistered_count"] == 0
    assert linked is not None and linked.sku_id == sku.sku_id
    assert linked.listing_status == ListingStatus.ACTIVE
    assert refreshed_sku is not None
    assert refreshed_sku.state == SkuState.LISTED
    assert refreshed_sku.attributes["bunjang_pid"] == "960000001"


def test_live_sync_reconnects_missing_rows_by_stored_bunjang_pid_or_sku_code(
    ledger_db: Any,
) -> None:
    sku_repository = SkuRepository(ledger_db)
    listing_repository = ListingRepository(ledger_db)
    identities = (
        ("PID-ATTR-SKU", "970000001", SkuState.ANALYZED, {"bunjang_pid": "970000001"}),
        ("970000002", "970000002", SkuState.ROTATING, {}),
    )
    expected_sku_ids: dict[str, str] = {}
    for sku_code, remote_id, state, attributes in identities:
        sku = sku_repository.create_sku(
            sku_code=sku_code,
            content_uid=f"reconnect-{remote_id}",
            state=state,
            title=f"Local title {remote_id}",
            base_list_price_krw=25_000,
            attributes=attributes,
        )
        expected_sku_ids[remote_id] = sku.sku_id
        stale_listing = listing_repository.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id=remote_id,
            listed_price_krw=25_000,
            listing_status=ListingStatus.ACTIVE,
        )
        assert listing_repository.delete_listing(stale_listing.listing_id)

    class MissingRowsSnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": "970000001",
                        "bunjang_hidden": False,
                        "bunjang_remote_title": "Remote listing 1",
                        "bunjang_remote_price_krw": 25_000,
                    },
                    {
                        "remote_listing_id": "970000002",
                        "bunjang_hidden": True,
                        "bunjang_remote_title": "Remote listing 2",
                        "bunjang_remote_price_krw": 26_000,
                    },
                ],
                "scanned_pages": 1,
                "scanned_rows": 2,
            }

    result = _runtime(
        ledger_db, MissingRowsSnapshotAdapter()
    ).sync_bunjang_live_listings()

    assert result["auto_linked_count"] == 2, result
    assert result["matched_count"] == 2
    assert result["unregistered_count"] == 0
    for remote_id, expected_sku_id in expected_sku_ids.items():
        listing = listing_repository.find_by_remote_listing(
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id=remote_id,
        )
        assert listing is not None and listing.sku_id == expected_sku_id
        assert listing.listing_status == (
            ListingStatus.DELISTED if remote_id == "970000002" else ListingStatus.ACTIVE
        )


@pytest.mark.parametrize(
    ("hidden", "expected_status"),
    [
        (False, ListingStatus.ACTIVE),
        (True, ListingStatus.DELISTED),
    ],
)
def test_live_sync_recovers_reconcile_required_listing_from_confirmed_hidden_state(
    ledger_db: Any,
    hidden: bool,
    expected_status: ListingStatus,
) -> None:
    _sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix=f"LIVE-SYNC-RECONCILE-{int(hidden)}",
        status=ListingStatus.RECONCILE_REQUIRED,
        remote_id=f"97000001{int(hidden)}",
    )
    listing = ListingRepository(ledger_db).update_listing(
        listing.listing_id,
        error_detail="manual reconciliation required",
    )

    class ReconcileSnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": listing.remote_listing_id,
                        "bunjang_hidden": hidden,
                        "bunjang_remote_title": "Confirmed live listing",
                        "bunjang_remote_price_krw": 31_000,
                    }
                ],
                "scanned_pages": 1,
                "scanned_rows": 1,
            }

    _runtime(ledger_db, ReconcileSnapshotAdapter()).sync_bunjang_live_listings()

    recovered = ListingRepository(ledger_db).get_listing(listing.listing_id)
    assert recovered is not None
    assert recovered.listing_status == expected_status
    assert recovered.error_detail == ""


def test_auto_pid_match_uses_price_only_to_resolve_duplicate_titles(
    ledger_db: Any,
) -> None:
    repository = SkuRepository(ledger_db)
    first = repository.create_sku(
        sku_code="AUTO-TITLE-PRICE-01",
        content_uid="AUTO-TITLE-PRICE-CONTENT-01",
        state=SkuState.ANALYZED,
        title="Same title",
        base_list_price_krw=10_000,
    )
    second = repository.create_sku(
        sku_code="AUTO-TITLE-PRICE-02",
        content_uid="AUTO-TITLE-PRICE-CONTENT-02",
        state=SkuState.LISTED,
        title="same   TITLE",
        base_list_price_krw=20_000,
    )
    products = [
        {
            "remote_listing_id": "960000011",
            "bunjang_remote_title": "SAME title",
            "bunjang_remote_price_krw": 10_000,
            "bunjang_hidden": False,
        },
        {
            "remote_listing_id": "960000012",
            "bunjang_remote_title": "Same title",
            "bunjang_remote_price_krw": 20_000,
            "bunjang_hidden": False,
        },
        {
            "remote_listing_id": "960000013",
            "bunjang_remote_title": "same title",
            "bunjang_remote_price_krw": 20_000,
            "bunjang_hidden": False,
        },
    ]

    matches = NnosRuntime._match_bunjang_unlinked_products([first, second], products)

    assert [(sku.sku_id, product["remote_listing_id"]) for sku, product in matches] == [
        (first.sku_id, "960000011")
    ]


def test_live_sync_auto_links_upload_normalized_40_char_title(
    ledger_db: Any,
) -> None:
    local_title = (
        "아디다스 삼바 OG 블랙 화이트 스웨이드 클래식 스니커즈 남성 270 운동화 정품"
    )
    uploaded_title = normalize_product_title(local_title, max_length=40)
    assert uploaded_title != local_title
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="AUTO-LINK-UPLOAD-40",
        content_uid="AUTO-LINK-UPLOAD-40-CONTENT",
        state=SkuState.ANALYZED,
        title=local_title,
        base_list_price_krw=33_000,
    )
    draft = ListingRepository(ledger_db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=33_000,
        listing_status=ListingStatus.DRAFT,
    )

    class UploadTitleSnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": "960000101",
                        "bunjang_hidden": False,
                        "bunjang_remote_title": uploaded_title,
                        "bunjang_remote_price_krw": 33_000,
                    }
                ],
                "scanned_pages": 1,
                "scanned_rows": 1,
            }

    result = _runtime(
        ledger_db, UploadTitleSnapshotAdapter()
    ).sync_bunjang_live_listings()

    linked = ListingRepository(ledger_db).find_by_remote_listing(
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="960000101",
    )
    refreshed = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert result["auto_linked_count"] == 1, result
    assert linked is not None and linked.listing_id == draft.listing_id
    assert linked.listing_status == ListingStatus.ACTIVE
    assert refreshed is not None
    assert refreshed.state == SkuState.LISTED


def test_live_sync_auto_links_same_price_similar_title(
    ledger_db: Any,
) -> None:
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="AUTO-LINK-SIMILAR",
        content_uid="AUTO-LINK-SIMILAR-CONTENT",
        state=SkuState.ANALYZED,
        title="나이키 윈드러너 바람막이 자켓 블랙",
        base_list_price_krw=48_000,
    )

    class SimilarTitleSnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": "960000102",
                        "bunjang_hidden": False,
                        "bunjang_remote_title": (
                            "나이키 윈드러너 바람막이 자켓 블랙 (정품)"
                        ),
                        "bunjang_remote_price_krw": 48_000,
                    }
                ],
                "scanned_pages": 1,
                "scanned_rows": 1,
            }

    result = _runtime(
        ledger_db, SimilarTitleSnapshotAdapter()
    ).sync_bunjang_live_listings()

    linked = ListingRepository(ledger_db).find_by_remote_listing(
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="960000102",
    )
    refreshed = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert result["auto_linked_count"] == 1, result
    assert linked is not None and linked.sku_id == sku.sku_id
    assert linked.listing_status == ListingStatus.ACTIVE
    assert refreshed is not None
    assert refreshed.state == SkuState.LISTED


def test_auto_pid_match_excludes_ambiguous_similarity_ties(ledger_db: Any) -> None:
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="AUTO-LINK-SIMILAR-TIE",
        content_uid="AUTO-LINK-SIMILAR-TIE-CONTENT",
        state=SkuState.ANALYZED,
        title="나이키 윈드러너 바람막이 자켓 블랙",
        base_list_price_krw=48_000,
    )
    products = [
        {
            "remote_listing_id": "960000111",
            "bunjang_remote_title": "나이키 윈드러너 바람막이 자켓 블랙 정품",
            "bunjang_remote_price_krw": 48_000,
            "bunjang_hidden": False,
        },
        {
            "remote_listing_id": "960000112",
            "bunjang_remote_title": "나이키 윈드러너 바람막이 자켓 블랙 정품",
            "bunjang_remote_price_krw": 48_000,
            "bunjang_hidden": False,
        },
    ]

    matches = NnosRuntime._match_bunjang_unlinked_products([sku], products)

    assert matches == []


def test_auto_pid_match_requires_equal_positive_price_for_similar_titles(
    ledger_db: Any,
) -> None:
    sku = SkuRepository(ledger_db).create_sku(
        sku_code="AUTO-LINK-SIMILAR-PRICE",
        content_uid="AUTO-LINK-SIMILAR-PRICE-CONTENT",
        state=SkuState.ANALYZED,
        title="나이키 윈드러너 바람막이 자켓 블랙",
        base_list_price_krw=48_000,
    )
    products = [
        {
            "remote_listing_id": "960000121",
            "bunjang_remote_title": "나이키 윈드러너 바람막이 자켓 블랙 (정품)",
            "bunjang_remote_price_krw": 47_000,
            "bunjang_hidden": False,
        }
    ]

    matches = NnosRuntime._match_bunjang_unlinked_products([sku], products)

    assert matches == []


def test_live_proshop_sync_skips_bunjang_adapter_without_ledger_listings(
    ledger_db: Any,
) -> None:
    _sku_id, _listing = _add_sku_and_listing(
        ledger_db,
        suffix="LIVE-SYNC-DEFAULT-ONLY",
        remote_id="900000071",
    )

    class CountingAdapter(BunjangAdapter):
        def __init__(self, account_id: str) -> None:
            super().__init__(transport=cast(Any, object()), account_id=account_id)
            self.sync_calls = 0

        def sync_proshop_listings(self) -> dict[str, Any]:
            self.sync_calls += 1
            return {"listings": [], "scanned_pages": 0, "scanned_rows": 0}

    default_adapter = CountingAdapter("default")
    slot2_adapter = CountingAdapter("slot2")
    runtime = _runtime(ledger_db, default_adapter)
    runtime.channel_registry.register(slot2_adapter)

    runtime.sync_bunjang_live_listings()

    assert default_adapter.sync_calls == 1
    assert slot2_adapter.sync_calls == 0


def test_live_proshop_sync_persists_likes_only_when_api_payload_has_integer_count(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="LIVE-SYNC-LIKES",
        remote_id="900000051",
    )

    class SnapshotAdapter(BunjangAdapter):
        def __init__(self) -> None:
            super().__init__(transport=cast(Any, object()))

        def sync_proshop_listings(self) -> dict[str, Any]:
            return {
                "listings": [
                    {
                        "remote_listing_id": listing.remote_listing_id,
                        "bunjang_hidden": False,
                        "bunjang_remote_title": "API record title",
                        "bunjang_remote_price_krw": 31_000,
                        "bunjang_views": 12,
                        "bunjang_likes": 6,
                        "bunjang_registered_at": "2026-11-20",
                        "bunjang_modified_at": "2026-12-05",
                    }
                ],
                "scanned_pages": 1,
                "scanned_rows": 1,
            }

    _runtime(ledger_db, SnapshotAdapter()).sync_bunjang_live_listings()
    synced_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)
    synced_sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert synced_listing is not None
    assert synced_sku is not None
    assert synced_listing.channel_payload["bunjang_likes"] == 6
    assert synced_sku.attributes["bunjang_likes"] == 6


def test_proshop_row_reads_only_integer_like_counts_from_actual_api_record() -> None:
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))
    columns = {label: index for index, label in enumerate(HEADERS) if label}
    row = page.locator(MANAGE_ROWS_SELECTOR).nth(0)

    with_like_count = adapter._read_proshop_listing_row(
        row, columns, {"pid": page.all_rows[0].pid, "favoriteCount": 4}
    )
    without_like_count = adapter._read_proshop_listing_row(
        row, columns, {"pid": page.all_rows[0].pid, "favoriteCount": "4"}
    )
    assert with_like_count["bunjang_likes"] == 4
    assert without_like_count["bunjang_likes"] is None


def test_live_proshop_sync_waits_for_short_last_page_rows_to_replace() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=20,
        auxiliary_table=False,
        page_transition_delay_ms=750,
    )
    for index in range(25):
        row = deepcopy(page.all_rows[0])
        row.pid = str(900010000 + index)
        row.title = f"Delayed page product {index + 1}"
        page.all_rows.append(row)
    page.server_rows = deepcopy(page.all_rows)
    expected_pids = [row.pid for row in page.all_rows]
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    result = adapter.sync_proshop_listings()

    assert result["scanned_pages"] == 2
    assert result["scanned_rows"] == 27
    assert [item["remote_listing_id"] for item in result["listings"]] == expected_pids
    assert page.events.count("next-page") == 1
    assert page.events.count("wait-for-page-transition") == 1
    assert page.waited_ms >= 750


def test_live_proshop_sync_reloads_first_page_on_every_run() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=20,
        auxiliary_table=False,
    )
    for index in range(45):
        row = deepcopy(page.all_rows[0])
        row.pid = str(900020000 + index)
        row.title = f"Repeated sync product {index + 1}"
        page.all_rows.append(row)
    page.server_rows = deepcopy(page.all_rows)
    expected_pids = [row.pid for row in page.all_rows]
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    first_result = adapter.sync_proshop_listings()
    assert page.page_index == 2
    second_result = adapter.sync_proshop_listings()

    assert page.goto_urls == [BUNJANG_MANAGE_URL, BUNJANG_MANAGE_URL]
    assert second_result["scanned_pages"] == 3
    assert second_result["scanned_rows"] == len(expected_pids)
    assert [item["remote_listing_id"] for item in second_result["listings"]] == expected_pids
    assert first_result["listings"] == second_result["listings"]


def test_proshop_size_xxl_maps_to_2xl_through_details_modal() -> None:
    sku = Sku(
        sku_id="sku-proshop-size-xxl",
        sku_code="BJ-PROSHOP-SIZE-XXL",
        content_uid="proshop-size-xxl-content",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        size="XXL",
        description="Fixture product description, long enough for Proshop.",
        base_list_price_krw=31_000,
        attributes={"hashtags": ["태그하나", "태그둘"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-size-xxl",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        size_trigger_render_delay_ms=300,
        size_options_render_delay_ms=700,
    )
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].size == "2XL"
    assert page.events.index("size-modal-open") < page.events.index("size-option:2XL")
    assert page.events.index("size-option:2XL") < page.events.index("size-pick-done")
    assert page.events.index("size-pick-done") < page.events.index("size-done")
    assert page.waited_ms >= 1_000


@pytest.mark.parametrize(
    ("expected_size", "option_label", "selected_label"),
    [
        ("55", "S (55)", "S (55)"),
        ("FR (F)", "FREE", "FREE"),
        ("25(64)", "25", "25"),
        ("4XL", "기타", "기타"),
    ],
)
def test_proshop_size_smart_matches_real_dropdown_labels(
    expected_size: str, option_label: str, selected_label: str
) -> None:
    sku = Sku(
        sku_id=f"sku-proshop-smart-size-{expected_size}",
        sku_code=f"BJ-PROSHOP-SMART-SIZE-{expected_size}",
        content_uid=f"proshop-smart-size-{expected_size}",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        size=expected_size,
        description="Fixture product description, long enough for Proshop.",
        base_list_price_krw=31_000,
        attributes={"hashtags": ["태그하나", "태그둘"]},
    )
    listing = ChannelListing(
        listing_id=f"listing-proshop-smart-size-{expected_size}",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.size_options = (option_label,)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].size == selected_label
    assert f"size-option:{selected_label}" in page.events
    assert "size-pick-done" in page.events


def test_proshop_unmatched_size_closes_modal_and_saves_other_fields() -> None:
    sku = Sku(
        sku_id="sku-proshop-unmatched-size",
        sku_code="BJ-PROSHOP-UNMATCHED-SIZE",
        content_uid="proshop-unmatched-size-content",
        state=SkuState.LISTED,
        title="Updated jacket title",
        brand="Fixture brand",
        category="자켓",
        size="4XL",
        description="Updated description with enough characters to pass validation.",
        base_list_price_krw=42_000,
        attributes={"hashtags": ["새태그", "두번째태그"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-unmatched-size",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.size_options = ("XS", "S", "M")
    original_size = page.all_rows[0].size
    original_tags = list(page.all_rows[0].tags)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    row = page.all_rows[0]
    assert outcome.succeeded and outcome.verified
    assert row.title == sku.title
    assert row.price == "42,000"
    assert row.description == sku.description
    assert row.tags != original_tags
    assert row.size == original_size
    assert page.modal is None
    assert "modal-close" in page.events
    assert "size-pick-done" not in page.events


def test_proshop_size_unsupported_row_skips_size_but_updates_other_fields() -> None:
    sku = Sku(
        sku_id="sku-proshop-no-size-button",
        sku_code="BJ-PROSHOP-NO-SIZE-BUTTON",
        content_uid="proshop-no-size-button-content",
        state=SkuState.LISTED,
        title="Updated jacket title",
        brand="Fixture brand",
        category="자켓",
        size="XXL",
        description="Updated description with enough characters to pass validation.",
        base_list_price_krw=42_000,
        attributes={"hashtags": ["새태그", "두번째태그"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-no-size-button",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].size_button = None
    page.server_rows[0].size_button = None
    original_tags = list(page.all_rows[0].tags)
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    row = page.all_rows[0]
    assert outcome.succeeded and outcome.verified
    assert row.title == "Updated jacket title"
    assert row.price == "42,000"
    assert row.description == sku.description
    assert row.tags != original_tags
    assert "size-modal-open" not in page.events


def test_proshop_empty_size_uses_input_button_and_saves_modal() -> None:
    sku = Sku(
        sku_id="sku-proshop-empty-size",
        sku_code="BJ-PROSHOP-EMPTY-SIZE",
        content_uid="proshop-empty-size-content",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        size="XXL",
        description="Fixture product description, long enough for Proshop.",
        base_list_price_krw=31_000,
        attributes={"hashtags": ["태그하나", "태그둘"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-empty-size",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    page.all_rows[0].size = ""
    page.all_rows[0].size_button = PROSHOP_SIZE_EMPTY_LABEL
    page.server_rows[0].size = ""
    page.server_rows[0].size_button = PROSHOP_SIZE_EMPTY_LABEL
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].size == "2XL"
    assert f"size-button:{PROSHOP_SIZE_EMPTY_LABEL}" in page.events
    assert "size-modal-open" in page.events
    assert "size-pick-done" in page.events
    assert "size-done" in page.events


def test_proshop_size_unsupported_modal_is_closed_without_aborting_row() -> None:
    sku = Sku(
        sku_id="sku-proshop-unsupported-size-modal",
        sku_code="BJ-PROSHOP-UNSUPPORTED-SIZE-MODAL",
        content_uid="proshop-unsupported-size-modal-content",
        state=SkuState.LISTED,
        title="Fixture jacket",
        brand="Fixture brand",
        category="자켓",
        size="XXL",
        description="Updated description with enough characters to pass validation.",
        base_list_price_krw=33_000,
        attributes={"hashtags": ["새태그", "두번째태그"]},
    )
    listing = ChannelListing(
        listing_id="listing-proshop-unsupported-size-modal",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="900000001",
    )
    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"))
    for row in (page.all_rows[0], page.server_rows[0]):
        row.size = ""
        row.size_button = PROSHOP_SIZE_EMPTY_LABEL
        row.size_supported = False
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, (), update_images=False)

    assert outcome.succeeded and outcome.verified
    assert page.all_rows[0].title == "Fixture jacket"
    assert page.all_rows[0].price == "33,000"
    assert page.all_rows[0].description == sku.description
    assert "size-modal-open" in page.events
    assert "modal-close" in page.events
    assert page.modal is None
    assert "size-pick-done" not in page.events


def test_proshop_row_failure_does_not_abort_other_rows_on_page(ledger_db: Any) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    for index, pid in enumerate(
        ("900000001", "900000002", "900000003"), start=1
    ):
        sku_id, listing = _add_sku_and_listing(
            ledger_db,
            suffix=f"ROW-ISOLATE-{index}",
            remote_id=pid,
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=3)
    third_row = deepcopy(page.all_rows[0])
    third_row.pid = "900000003"
    third_row.title = "Third fixture product"
    page.all_rows[1].pid = "900000002"
    page.all_rows.append(third_row)
    page.server_rows = deepcopy(page.all_rows)

    class FirstRowFailsAdapter(BunjangAdapter):
        def _edit_proshop_row(
            self,
            active_page: Any,
            row: Any,
            columns: Mapping[str, int],
            prepared: Any,
        ) -> bool:
            if prepared.remote_id == "900000001":
                raise RuntimeError("injected row failure")
            return super()._edit_proshop_row(active_page, row, columns, prepared)

    adapter = FirstRowFailsAdapter(transport=cast(Any, _ProshopTransport(page)))
    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(
            BunjangEditItem(listing=listing, sku=sku)
            for sku, listing in entries
        )
    )

    assert outcomes[entries[0][0].sku_id].succeeded is False
    assert outcomes[entries[0][0].sku_id].reconcile_required is True
    assert outcomes[entries[1][0].sku_id].succeeded is True
    assert outcomes[entries[2][0].sku_id].succeeded is True
    assert page.all_rows[1].title == entries[1][0].title
    assert page.all_rows[2].title == entries[2][0].title
    assert page.save_clicks == 1
    assert page.last_save_response is not None
    saved_pids = {
        str(record["pid"])
        for record in page.last_save_response.request.post_data_json
    }
    assert saved_pids == {"900000002", "900000003"}


def test_proshop_page_save_failure_recovers_for_later_pages(ledger_db: Any) -> None:
    entries: list[tuple[Sku, ChannelListing]] = []
    pids = ("900000011", "900000012", "900000013", "900000014")
    for index, pid in enumerate(pids, start=1):
        sku_id, listing = _add_sku_and_listing(
            ledger_db,
            suffix=f"SAVE-RECOVERY-{index}",
            remote_id=pid,
        )
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        entries.append((sku, listing))

    page = _ProshopPage(FIXTURE.read_text(encoding="utf-8"), page_size=2)
    page.all_rows[0].pid = pids[0]
    page.all_rows[1].pid = pids[1]
    for index, pid in enumerate(pids[2:], start=2):
        row = deepcopy(page.all_rows[index % 2])
        row.pid = pid
        row.title = f"Later page fixture {index}"
        page.all_rows.append(row)
    page.server_rows = deepcopy(page.all_rows)

    class FirstPageSaveFailsAdapter(BunjangAdapter):
        save_calls = 0

        def _save_proshop_edit_page(self, active_page: Any, page_items: Any) -> None:
            self.save_calls += 1
            if self.save_calls == 1:
                raise RuntimeError("injected page save failure")
            super()._save_proshop_edit_page(active_page, page_items)

    adapter = FirstPageSaveFailsAdapter(
        transport=cast(Any, _ProshopTransport(page))
    )
    outcomes = adapter.update_listings_in_proshop_edit_mode(
        tuple(
            BunjangEditItem(listing=listing, sku=sku)
            for sku, listing in entries
        )
    )

    assert outcomes[entries[0][0].sku_id].succeeded is True
    assert outcomes[entries[1][0].sku_id].succeeded is True
    assert outcomes[entries[2][0].sku_id].succeeded is True
    assert outcomes[entries[3][0].sku_id].succeeded is True
    assert adapter.save_calls == 3
    assert page.save_clicks == 2
    assert page.last_save_response is not None
    assert {
        str(record["pid"])
        for record in page.last_save_response.request.post_data_json
    } == set(pids[2:])


def test_size_modal_close_confirms_discard_with_leave_button() -> None:
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        leave_confirmation_on_close=True,
    )
    page.modal = "size"
    page.modal_row = page.all_rows[0]
    adapter = BunjangAdapter(transport=cast(Any, _ProshopTransport(page)))

    adapter._close_proshop_modal(page, PROSHOP_SIZE_MODAL_HEADING)

    assert page.modal is None
    assert page.leave_confirm_visible is False
    assert page.events == ["leave-confirm-open", "leave-confirm-click"]


def test_bunjang_hidden_batch_paginates_and_commits_each_page(ledger_db: Any) -> None:
    pids = ("900000001", "900000002", "900000003")
    listings = [
        _add_sku_and_listing(
            ledger_db,
            suffix=f"PAGE-HIDE-{index}",
            remote_id=pid,
        )[1]
        for index, pid in enumerate(pids, start=1)
    ]
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        page_size=1,
        auxiliary_table=False,
    )
    for row in page.all_rows:
        row.hidden = False
    # The leading non-target row forces the scan to advance before finding the
    # requested PIDs; subsequent mutations shift rows into the current page.
    page.all_rows[0].pid = "900000000"
    page.all_rows[1].pid = pids[0]
    for pid in pids[1:]:
        extra_row = deepcopy(page.all_rows[1])
        extra_row.pid = pid
        page.all_rows.append(extra_row)
    page.server_rows = deepcopy(page.all_rows)
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))
    committed_pages: list[tuple[str, ...]] = []

    outcomes = adapter.set_listings_hidden_batch(
        listings,
        hidden=True,
        page_callback=lambda page_listings, page_outcomes: committed_pages.append(
            tuple(item.listing_id for item in page_listings)
        ),
    )

    assert set(outcomes) == {listing.listing_id for listing in listings}
    assert all(outcome.succeeded and outcome.verified for outcome in outcomes.values()), (
        outcomes,
        page.events,
    )
    assert len(committed_pages) == 3
    assert len(set(committed_pages)) == 3
    assert [event for event in page.events if event.startswith("batch-hide:")] == [
        f"batch-hide:{pid}" for pid in pids
    ]
    assert all(row.hidden for row in page.all_rows if row.pid in pids)
    assert 1 <= page.events.count("next-page") <= 10
    assert page.events.count("wait-for-page-transition") == page.events.count(
        "next-page"
    )


def test_bunjang_batch_pid_miss_is_not_a_reconciliation_quarantine(
    ledger_db: Any,
) -> None:
    _sku_id, listing = _add_sku_and_listing(
        ledger_db,
        suffix="PAGE-MISS",
        remote_id="900000099",
    )
    page = _ProshopPage(
        FIXTURE.read_text(encoding="utf-8"),
        auxiliary_table=False,
    )
    adapter = _FixtureBatchAdapter(transport=cast(Any, _ProshopTransport(page)))

    outcomes = adapter.set_listings_hidden_batch([listing], hidden=True)

    outcome = outcomes[listing.listing_id]
    assert not outcome.succeeded
    assert not outcome.reconcile_required
    assert outcome.metadata["pid_not_found"] is True
    assert not any(event.startswith("batch-hide:") for event in page.events)


def test_unhide_and_remote_delete_keep_per_sku_failures_isolated(ledger_db: Any) -> None:
    unhide_ok, ok_listing = _add_sku_and_listing(
        ledger_db, suffix="UNHIDE-01", status=ListingStatus.DELISTED
    )
    unhide_fail, fail_listing = _add_sku_and_listing(
        ledger_db, suffix="UNHIDE-02", status=ListingStatus.DELISTED
    )
    delete_ok, delete_ok_listing = _add_sku_and_listing(ledger_db, suffix="DELETE-01")
    delete_fail, delete_fail_listing = _add_sku_and_listing(ledger_db, suffix="DELETE-02")
    adapter = _RemoteOpsAdapter()
    adapter.hidden_results[fail_listing.remote_listing_id or ""] = False
    adapter.delete_results[delete_fail_listing.remote_listing_id or ""] = False
    runtime = _runtime(ledger_db, adapter)

    unhide_result = runtime.set_bunjang_hidden_batch(
        [unhide_ok, unhide_fail], hidden=False
    )
    ok_after = ListingRepository(ledger_db).get_listing(ok_listing.listing_id)
    fail_after = ListingRepository(ledger_db).get_listing(fail_listing.listing_id)
    ok_sku = SkuRepository(ledger_db).get_sku(unhide_ok)
    fail_sku = SkuRepository(ledger_db).get_sku(unhide_fail)
    assert unhide_result["changed_sku_ids"] == [unhide_ok]
    assert unhide_result["failed_count"] == 1
    assert ok_after is not None and ok_after.listing_status == ListingStatus.ACTIVE
    assert fail_after is not None and fail_after.listing_status == ListingStatus.DELISTED
    assert ok_sku is not None and ok_sku.attributes["bunjang_hidden"] is False
    assert fail_sku is not None and fail_sku.attributes["bunjang_hidden"] is True

    delete_result = runtime.delete_bunjang_remote_and_ledger([delete_ok, delete_fail])
    assert delete_result["deleted_sku_ids"] == [delete_ok]
    assert delete_result["failed_count"] == 1
    assert ListingRepository(ledger_db).get_listing(delete_ok_listing.listing_id) is None
    assert ListingRepository(ledger_db).get_listing(delete_fail_listing.listing_id) is not None
    assert SkuRepository(ledger_db).get_sku(delete_ok) is not None
    assert SkuRepository(ledger_db).get_sku(delete_fail) is not None

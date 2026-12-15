"""DOM/modal/filter/size/column helper methods for Bunjang ProShop edit mode."""

from __future__ import annotations

import logging

from .proshop_common import (
    ALL_HIDDEN_STATUS_LABEL,
    BUNJANG_MANAGE_URL,
    EDIT_MODE_EXIT_LABEL,
    EDIT_MODE_LABEL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    MANAGE_HEADERS_SELECTOR,
    MANAGE_PRODUCT_TABLE_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
    PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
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
    SAVE_SELECTED_LABEL,
    Any,
    Mapping,
    Sequence,
    _PreparedBunjangEdit,
    re,
    time,
)

logger = logging.getLogger(__name__)


# A successful bulk PATCH can re-sort the manage table by 상품 수정일 while the
# DOM re-renders. Give that short transition a bounded moment before deciding a
# saved row disappeared from the current pagination.
_SAVE_RERENDER_SETTLE_MS = 1_000



class ProshopEditHelpersMixin:
    @staticmethod
    def _dismiss_proshop_save_confirmation(page: Any) -> None:
        cancel = page.get_by_role("button", name="취소", exact=True)
        try:
            if cancel.count() == 1 and cancel.is_visible():
                cancel.click()
        except Exception as _exc:
            logger.debug("proshop_edit ignored error: %s", _exc)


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
                    except Exception as _exc:
                        logger.debug("proshop_edit ignored error: %s", _exc)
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


    @staticmethod
    def _is_proshop_status_filter_selected(page: Any, status_label: str) -> bool:
        selected = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR).filter(
            has=page.get_by_text(status_label, exact=True)
        )
        if selected.count() != 1:
            return False
        return str(selected.get_attribute("data-selected")) == "true"


    @classmethod
    def _proshop_status_filter_needs_restore(
        cls, page: Any, status_label: str
    ) -> bool:
        if not cls._is_proshop_status_filter_selected(page, status_label):
            return True
        try:
            return int(page.locator(MANAGE_ROWS_SELECTOR).count()) == 0
        except Exception:
            return True


    def _restore_proshop_status_filter(self, page: Any, status_label: str) -> None:
        """Re-select the requested hidden-status filter after a page save reset it."""
        if not self._select_manage_hidden_filter(page, status_label):
            raise RuntimeError(
                "페이지 저장 후 숨김상태 "
                f"'{status_label}' 목록을 복원하지 못했습니다."
            )
        counter = self._manage_page_counter(page)
        if counter is None:
            raise RuntimeError(
                f"숨김상태 '{status_label}' 필터 복원 후 페이지 범위를 확인하지 못했습니다."
            )
        self._wait_for_manage_page_rows(page, counter)


    def _ensure_proshop_edit_mode(
        self,
        page: Any,
        status_label: str = ALL_HIDDEN_STATUS_LABEL,
    ) -> dict[str, int]:
        """Re-enter edit mode after a save, restoring the requested status filter."""
        self._wait_for_hidden_status_filter(page)
        if self._proshop_status_filter_needs_restore(page, status_label):
            edit_button = page.get_by_role(
                "button", name=EDIT_MODE_LABEL, exact=True
            )
            if (
                self._is_proshop_status_filter_selected(page, status_label)
                and edit_button.count() == 1
                and not edit_button.is_enabled()
            ):
                # An active title search can also empty the list; clear it before
                # deciding that the status filter itself must be restored.
                self._clear_manage_product_title_search(page)
            if self._proshop_status_filter_needs_restore(page, status_label):
                self._restore_proshop_status_filter(page, status_label)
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
    def _wait_for_modal_close(page: Any, heading: str) -> None:
        locator = page.get_by_role("heading", name=heading, exact=True)
        wait_for = getattr(locator, "wait_for", None)
        if callable(wait_for):
            wait_for(state="detached", timeout=20_000)
        elif locator.count():
            raise RuntimeError(f"{heading} 모달이 닫히지 않았습니다.")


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
        if (
            not bool(getattr(response, "ok", False))
            or getattr(response, "status", None) != 200
        ):
            raise RuntimeError(
                "상품 일괄 저장 요청이 HTTP 200 OK를 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )
        self._verify_proshop_save_payload(response, page_items)
        wait_for = getattr(save_done, "wait_for", None)
        if callable(wait_for):
            wait_for(state="detached", timeout=90_000)
        elif save_done.count():
            raise RuntimeError("저장완료 클릭 후 확인 모달이 닫히지 않았습니다.")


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
        if (
            not bool(getattr(response, "ok", False))
            or getattr(response, "status", None) != 200
        ):
            raise RuntimeError(
                "상품 일괄 저장 요청이 HTTP 200 OK를 반환하지 않았습니다: "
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

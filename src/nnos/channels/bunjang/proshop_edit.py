from __future__ import annotations

import logging

from .proshop_common import (
    ALL_HIDDEN_STATUS_LABEL,
    BUNJANG_MANAGE_URL,
    EDIT_MODE_EXIT_LABEL,
    EDIT_MODE_LABEL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    IMAGE_LIMIT_PER_PRODUCT,
    MANAGE_CELLS_SELECTOR,
    MANAGE_HEADERS_SELECTOR,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    MANAGE_PRODUCT_TABLE_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    MAX_MANAGE_PAGES,
    MAX_PAGE_SAVE_RESTARTS,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
    PROSHOP_BULK_SAVE_API_PATH,
    PROSHOP_DESCRIPTION_DONE_LABEL,
    PROSHOP_DESCRIPTION_MODAL_HEADING,
    PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR,
    PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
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
    PROSHOP_TITLE_SEARCH_MAX_ITEMS,
    SAVE_SELECTED_LABEL,
    Any,
    BunjangEditItem,
    Callable,
    ChannelListing,
    Mapping,
    MutationOutcome,
    Path,
    ProshopCommonMixin,
    Sequence,
    Sku,
    _PreparedBunjangEdit,
    build_bunjang_hashtags,
    fold_latin_diacritics,
    normalize_product_title,
    re,
    time,
    urlsplit,
)

logger = logging.getLogger(__name__)


# A successful bulk PATCH can re-sort the manage table by 상품 수정일 while the
# DOM re-renders. Give that short transition a bounded moment before deciding a
# saved row disappeared from the current pagination.
_SAVE_RERENDER_SETTLE_MS = 1_000


class ProshopEditMixin(ProshopCommonMixin):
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
                page = self._acquire_role_page("manage", BUNJANG_MANAGE_URL)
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

    def _verify_proshop_page(
        self,
        page: Any,
        columns: Mapping[str, int],
        page_items: Sequence[_PreparedBunjangEdit],
        before_hidden: Mapping[str, str],
        *,
        patch_verified: bool = False,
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
            failed_by_pid = self._verify_proshop_normal_view(
                page, page_items, patch_verified=patch_verified
            )
            return (
                [item for item in page_items if item.remote_id not in failed_by_pid],
                failed_by_pid,
            )

        verified_items: list[_PreparedBunjangEdit] = []
        if patch_verified:
            page.wait_for_timeout(_SAVE_RERENDER_SETTLE_MS)
        for prepared in page_items:
            deadline = time.monotonic() + self._verify_timeout_ms / 1000
            last_error: Exception | None = None
            row_relocated = False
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
                    try:
                        row_relocated = (
                            self._find_manage_row(page, prepared.remote_id, columns)
                            is None
                        )
                    except Exception:
                        row_relocated = False
                    if patch_verified and row_relocated:
                        # The PATCH 200 response and payload were already
                        # verified. A modified-date resort that moves the row to
                        # another page is not a save failure; keep this SKU out
                        # of the first-run dirty/quarantine path.
                        break
                    page.wait_for_timeout(self._poll_interval_ms)
            if last_error is None:
                verified_items.append(prepared)
            elif patch_verified and row_relocated:
                verified_items.append(prepared)
            else:
                failed_by_pid[prepared.remote_id] = (
                    f"페이지 저장 완료 후 PID {prepared.remote_id} 검증 실패: {last_error}"
                )
        return verified_items, failed_by_pid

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

    def update_listings_in_proshop_edit_mode(
        self,
        items: Sequence[BunjangEditItem],
        *,
        page_saved_callback: Callable[
            [Sequence[BunjangEditItem], Mapping[str, MutationOutcome]],
            Mapping[str, MutationOutcome] | None,
        ]
        | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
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

        total_prepared = len(prepared_by_pid)
        step_scale = 4
        total_progress_units = max(1, total_prepared * step_scale)
        highest_emitted_units = 0
        committed_items_count = 0

        def emit_edit_progress(units: int, label: str) -> None:
            nonlocal highest_emitted_units
            if progress_callback is None:
                return
            clamped = min(max(int(units), highest_emitted_units), total_progress_units)
            highest_emitted_units = clamped
            try:
                progress_callback(clamped, total_progress_units, label)
            except Exception as _exc:
                logger.debug("proshop_edit ignored error: %s", _exc)

        emit_edit_progress(0, f"프로상점 편집모드 진입 중 · 총 {total_prepared:,}벌")
        page: Any | None = None
        try:
            with self.transport.acquire_session("bunjang_update_proshop_edit_mode"):
                self.transport.ensure_single_tab()
                page = self._acquire_role_page("manage", BUNJANG_MANAGE_URL)
                pass_specs = (("all", ALL_HIDDEN_STATUS_LABEL),)
                for pass_name, status_label in pass_specs:
                    pending = pending_by_pass[pass_name]
                    if not pending:
                        continue
                    page_save_attempted = False

                    def recover_manage_edit_mode(
                        cause: Exception, edit_status_label: str = status_label
                    ) -> Any:
                        last_error = cause
                        for _retry in range(2):
                            try:
                                page.goto(BUNJANG_MANAGE_URL)
                                recovered_columns = self._open_proshop_edit_mode(
                                    page, edit_status_label
                                )
                                if recovered_columns is None:
                                    recovered_columns = self._ensure_proshop_edit_mode(
                                        page, edit_status_label
                                    )
                                if recovered_columns is None:
                                    raise RuntimeError(
                                        "프로상점 편집모드 재진입 결과가 비어 있습니다."
                                    )
                                return recovered_columns
                            except Exception as recovery_exc:
                                last_error = recovery_exc
                        raise RuntimeError(
                            "프로상점 페이지 전환 오류 후 2회 재진입에 실패했습니다. "
                            f"(원인: {cause}; 마지막 오류: {last_error})"
                        ) from last_error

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
                        empty_page_restores = 0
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
                            total, _start, end, counter_text = counter
                            emit_edit_progress(
                                highest_emitted_units,
                                f"프로상점 페이지 스캔 ({_start}~{end}번 · "
                                f"남은 {len(pending):,}/{total_prepared:,}벌)",
                            )
                            if total == 0:
                                # A save may reset 숨김상태 to 노출 and empty the
                                # page; restore the requested filter before any
                                # pagination step.
                                if empty_page_restores >= MAX_PAGE_SAVE_RESTARTS:
                                    raise RuntimeError(
                                        "숨김상태 필터 복원 후에도 편집모드 상품 목록이 "
                                        "비어 있습니다."
                                    )
                                empty_page_restores += 1
                                try:
                                    columns = self._ensure_proshop_edit_mode(
                                        page, status_label
                                    )
                                except Exception as transition_exc:
                                    columns = recover_manage_edit_mode(transition_exc)
                                previous_signature = None
                                continue
                            empty_page_restores = 0
                            self._wait_for_manage_page_rows(page, counter)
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
                                base_page_units = committed_items_count * step_scale
                                for row_idx, prepared in enumerate(page_items, start=1):
                                    short_title = prepared.title[:22]
                                    item_seq = min(
                                        total_prepared, committed_items_count + row_idx
                                    )
                                    emit_edit_progress(
                                        base_page_units + (row_idx * 2) - 1,
                                        f"번개 입력 중 ({item_seq:,}/{total_prepared:,}벌) · "
                                        f"{short_title}",
                                    )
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
                                        emit_edit_progress(
                                            base_page_units + (row_idx * 2),
                                            f"번개 입력 완료 ({item_seq:,}/{total_prepared:,}벌) · "
                                            f"{short_title}",
                                        )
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
                                        emit_edit_progress(
                                            base_page_units + (len(page_items) * 3),
                                            f"페이지 저장·검증 중 ({len(page_items):,}벌)…",
                                        )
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
                                                    page.wait_for_timeout(500)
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
                                            patch_verified=True,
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
                                    if page_save_restarts >= 2:
                                        for failed in pending.values():
                                            outcomes[failed.item.sku.sku_id] = (
                                                MutationOutcome.quarantine_reconcile(
                                                    remote_listing_id=failed.remote_id,
                                                    error_detail=(
                                                        f"{error} · 연속 2회 저장 실패"
                                                    ),
                                                    forensic_bundle=self._mutation_forensics(
                                                        "bunjang_proshop_page_save_failed"
                                                    ),
                                                    metadata={
                                                        "save_attempted": page_save_attempted,
                                                        "consecutive_failures": 2,
                                                    },
                                                )
                                            )
                                        pending.clear()
                                        page_save_restarts = 0
                                        page_save_attempted = False
                                        break
                                    if not pending:
                                        page_save_attempted = False
                                        break
                                    try:
                                        columns = self._open_proshop_edit_mode(
                                            page, status_label
                                        )
                                    except Exception as recovery_exc:
                                        page_save_restarts += 1
                                        if page_save_restarts >= 2:
                                            raise RuntimeError(
                                                "프로상점 페이지 저장 및 재진입이 "
                                                "연속 2회 실패했습니다 "
                                                f"(저장: {save_exc}; 재진입: {recovery_exc})"
                                            ) from recovery_exc
                                        raise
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
                                page_save_restarts = 0
                                for prepared in verified_page_items:
                                    pending.pop(prepared.remote_id, None)
                                committed_items_count = total_prepared - len(pending)
                                emit_edit_progress(
                                    committed_items_count * step_scale,
                                    f"번개 수정 반영 완료 "
                                    f"({committed_items_count:,}/{total_prepared:,}벌)",
                                )
                                if not pending:
                                    page_save_attempted = False
                                    break
                                if changed_page_items:
                                    page_save_attempted = False
                                    try:
                                        columns = self._ensure_proshop_edit_mode(
                                            page, status_label
                                        )
                                    except Exception as transition_exc:
                                        columns = recover_manage_edit_mode(
                                            transition_exc
                                        )
                                        previous_signature = None
                                        title_search_pids = {}
                                        title_searches = []
                                        title_search_index = 0
                                        title_search_active = False
                                        pagination_steps = 0
                                        continue
                                    previous_signature = None
                                page_save_attempted = False

                            if not pending:
                                break
                            if used_title_search:
                                continue
                            if end >= total:
                                break
                            try:
                                self._advance_manage_page(page, counter_text)
                            except Exception as navigation_exc:
                                columns = recover_manage_edit_mode(navigation_exc)
                                previous_signature = None
                                title_search_pids = {}
                                title_searches = []
                                title_search_index = 0
                                title_search_active = False
                                pagination_steps = 0
                                continue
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
                            except Exception as _exc:
                                logger.debug("proshop_edit ignored error: %s", _exc)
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
                except Exception as _exc:
                    logger.debug("proshop_edit ignored error: %s", _exc)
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

    @staticmethod
    def _is_proshop_bulk_save_response(response: Any) -> bool:
        request = getattr(response, "request", None)
        if request is None or str(getattr(request, "method", "")).upper() != "PATCH":
            return False
        return urlsplit(str(getattr(response, "url", ""))).path == (
            PROSHOP_BULK_SAVE_API_PATH
        )

    def _verify_proshop_normal_view(
        self,
        page: Any,
        page_items: Sequence[_PreparedBunjangEdit],
        *,
        patch_verified: bool = False,
    ) -> dict[str, str]:
        """Return PID-scoped normal-view failures using one DOM snapshot per poll."""
        deadline = time.monotonic() + self._verify_timeout_ms / 1000
        unresolved = {item.remote_id: item for item in page_items}
        last_error_by_pid: dict[str, str] = {}
        snapshot_script = """() => {
          const required = ['상품번호', '상품명', '가격', '상품 설명'];
          const tables = Array.from(document.querySelectorAll('table'));
          const table = tables.find(candidate => {
            let headerNodes = Array.from(candidate.querySelectorAll(
              'thead th[role="columnheader"]'
            ));
            let labels = headerNodes.map(header => header.innerText.trim());
            if (required.some(label => labels.filter(value => value === label).length !== 1)) {
              headerNodes = Array.from(candidate.querySelectorAll('thead th'));
              labels = headerNodes.map(header => header.innerText.trim());
            }
            return required.every(label => labels.filter(value => value === label).length === 1);
          });
          if (!table) return {headers: [], rows: []};
          let headerNodes = Array.from(table.querySelectorAll(
            'thead th[role="columnheader"]'
          ));
          let headers = headerNodes.map(header => header.innerText.trim());
          if (required.some(label => headers.filter(value => value === label).length !== 1)) {
            headerNodes = Array.from(table.querySelectorAll('thead th'));
            headers = headerNodes.map(header => header.innerText.trim());
          }
          const indices = Object.fromEntries(required.map(label => [
            label, headers.indexOf(label)
          ]));
          const value = cell => {
            if (!cell) return '';
            const input = cell.querySelector('input');
            return input ? input.value : cell.innerText;
          };
          let rowNodes = Array.from(table.querySelectorAll('tbody tr[role="row"]'));
          if (!rowNodes.length) rowNodes = Array.from(table.querySelectorAll('tbody tr'));
          const rows = rowNodes
            .map(row => {
              let cells = Array.from(row.querySelectorAll('td[role="cell"]'));
              if (!cells.length) cells = Array.from(row.querySelectorAll('td'));
              return Object.fromEntries(required.map(label => [
                label, value(cells[indices[label]])
              ]));
            });
          return {headers, rows};
        }"""
        reloads = 0
        while time.monotonic() < deadline:
            try:
                snapshot = page.evaluate(snapshot_script)
                required = ("상품번호", "상품명", "가격", "상품 설명")
                if not self._has_proshop_normal_view_headers(snapshot, required):
                    self._wait_for_proshop_normal_view_dom(page)
                    snapshot = page.evaluate(snapshot_script)
                    if not self._has_proshop_normal_view_headers(snapshot, required):
                        self._restore_proshop_normal_view(page)
                        self._wait_for_proshop_normal_view_dom(page)
                        snapshot = page.evaluate(snapshot_script)
                if not isinstance(snapshot, Mapping):
                    raise RuntimeError("일반 보기 테이블 스냅샷 형식이 올바르지 않습니다.")
                labels = [str(label).strip() for label in snapshot.get("headers", ())]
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
                        located = self._find_manage_row_across_pages(page, pid)
                        if located is not None:
                            refreshed = page.evaluate(snapshot_script)
                            if isinstance(refreshed, Mapping):
                                refreshed_rows = refreshed.get("rows", ())
                                if isinstance(refreshed_rows, Sequence) and not isinstance(
                                    refreshed_rows, str | bytes
                                ):
                                    for refreshed_row in refreshed_rows:
                                        if isinstance(refreshed_row, Mapping):
                                            rows_by_pid.setdefault(
                                                str(
                                                    refreshed_row.get("상품번호", "")
                                                ).strip(),
                                                [],
                                            ).append(refreshed_row)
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
                if patch_verified:
                    if reloads >= 3:
                        break
                    page.wait_for_timeout(1_000)
                    reload_page = getattr(page, "reload", None)
                    if callable(reload_page):
                        reload_page(wait_until="domcontentloaded", timeout=30_000)
                    else:
                        page.goto(BUNJANG_MANAGE_URL)
                    reloads += 1
                else:
                    page.wait_for_timeout(self._poll_interval_ms)

        return {
            pid: last_error_by_pid.get(
                pid, f"저장 후 일반 보기에서 PID {pid} 값을 확인하지 못했습니다."
            )
            for pid in unresolved
        }

    @staticmethod
    def _has_proshop_normal_view_headers(
        snapshot: object, required: Sequence[str]
    ) -> bool:
        if not isinstance(snapshot, Mapping):
            return False
        labels = snapshot.get("headers", ())
        if not isinstance(labels, Sequence) or isinstance(labels, str | bytes):
            return False
        normalized = [str(label).strip() for label in labels]
        return all(normalized.count(label) == 1 for label in required)

    @staticmethod
    def _wait_for_proshop_normal_view_dom(page: Any) -> None:
        """Give the normal listing table a brief chance to finish rendering."""
        wait_for = getattr(page, "wait_for_function", None)
        if callable(wait_for):
            try:
                wait_for(
                    """() => {
                      const required = ['상품번호', '상품명', '가격', '상품 설명'];
                      return Array.from(document.querySelectorAll('table')).some(table => {
                        let headers = Array.from(table.querySelectorAll(
                          'thead th[role=\"columnheader\"]'
                        )).map(header => header.innerText.trim());
                        const invalidHeaders = required.some(label =>
                          headers.filter(value => value === label).length !== 1
                        );
                        if (invalidHeaders) {
                          headers = Array.from(table.querySelectorAll('thead th'))
                            .map(header => header.innerText.trim());
                        }
                        return required.every(label =>
                          headers.filter(value => value === label).length === 1
                        );
                      });
                    }""",
                    timeout=1_200,
                )
                return
            except Exception as _exc:
                logger.debug("proshop_edit ignored error: %s", _exc)
        page.wait_for_timeout(250)

    def _restore_proshop_normal_view(self, page: Any) -> None:
        """Return to the manage-list URL and leave edit/simple views if needed."""
        expected_path = urlsplit(BUNJANG_MANAGE_URL).path
        current_url = str(getattr(page, "url", ""))
        if urlsplit(current_url).path != expected_path:
            page.goto(BUNJANG_MANAGE_URL, wait_until="domcontentloaded")

        normal_view_button = page.get_by_role("button", name="일반 보기", exact=True)
        if normal_view_button.count() == 1 and normal_view_button.is_visible():
            normal_view_button.click()

        exit_button = page.get_by_role(
            "button", name=EDIT_MODE_EXIT_LABEL, exact=True
        )
        if exit_button.count() == 1 and exit_button.is_visible():
            exit_button.click()
        self._wait_for_proshop_normal_view_dom(page)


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
        except Exception as _exc:
            logger.debug("proshop_edit ignored error: %s", _exc)
        try:
            leave = page.get_by_role("button", name="나가기", exact=True)
            if leave.count() == 1 and leave.is_visible():
                leave.click()
        except Exception as _exc:
            logger.debug("proshop_edit ignored error: %s", _exc)
        self._dismiss_proshop_save_confirmation(page)

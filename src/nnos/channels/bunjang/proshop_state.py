from __future__ import annotations

from .proshop_common import (
    ALL_HIDDEN_STATUS_LABEL,
    BULK_DELETE_PRODUCT_SELECTOR,
    BULK_HIDE_PRODUCT_SELECTOR,
    BUNJANG_MANAGE_URL,
    HIDDEN_STATUS_OPTIONS_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    MAX_MANAGE_PAGES,
    PROSHOP_ALL_DATE_RANGE_SELECTOR,
    PROSHOP_DELETE_API_METHOD,
    PROSHOP_DELETE_API_PATH,
    PROSHOP_DELETE_BACKDROP_SELECTOR,
    PROSHOP_DELETE_CONFIRM_LABEL,
    PROSHOP_HIDDEN_ACTION_COLUMN_LABEL,
    PROSHOP_HIDDEN_STATE_API_PATH,
    PROSHOP_HIDE_CONFIRM_LABEL,
    PROSHOP_TITLE_SEARCH_INPUT_SELECTOR,
    PROSHOP_TITLE_SEARCH_MAX_ITEMS,
    UNHIDDEN_STATUS_LABEL,
    Any,
    Callable,
    ChannelListing,
    Mapping,
    MutationOutcome,
    ProshopCommonMixin,
    Sequence,
    parse_qs,
    replace,
    time,
    urlsplit,
)


class ProshopStateMixin(ProshopCommonMixin):
    @staticmethod
    def _select_all_status_filters(page: Any) -> None:
        date_range_all = page.locator(PROSHOP_ALL_DATE_RANGE_SELECTOR)
        if date_range_all.count() != 1:
            raise RuntimeError("프로상점 조회기간 전체 옵션을 확인하지 못했습니다.")
        selected_date = date_range_all.get_attribute("data-selected")
        if selected_date != "true":
            date_range_all.click()
        if (
            date_range_all.get_attribute("data-selected") is not None
            and date_range_all.get_attribute("data-selected") != "true"
        ):
            raise RuntimeError("프로상점 조회기간 전체 선택을 확인하지 못했습니다.")

        if not ProshopCommonMixin._select_manage_hidden_filter(
            page, ALL_HIDDEN_STATUS_LABEL
        ):
            raise RuntimeError("숨김상태: 전체 목록을 검색하지 못했습니다.")
        selected_all = page.locator(HIDDEN_STATUS_OPTIONS_SELECTOR).filter(
            has=page.get_by_text(ALL_HIDDEN_STATUS_LABEL, exact=True)
        )
        if (
            selected_all.count() != 1
            or selected_all.get_attribute("data-selected") != "true"
        ):
            raise RuntimeError("숨김상태: 전체 선택을 확인하지 못했습니다.")

    def _wait_for_row_hidden_action(
        self,
        page: Any,
        remote_id: str,
        columns: Mapping[str, int],
        expected_state: str,
        *,
        timeout_seconds: float = 5.0,
    ) -> bool:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            try:
                row = self._find_manage_row(page, remote_id, columns)
                if row is not None and self._row_hidden_action(row, columns) == expected_state:
                    return True
            except Exception:
                # The row may be detached during Proshop's immediate re-render.
                pass
            page.wait_for_timeout(100)
        return False

    def delete_listing_remote(self, listing: ChannelListing) -> MutationOutcome:
        """Delete one remote listing only after locating its exact row in the captured UI."""
        remote_id = listing.remote_listing_id
        if not remote_id or not remote_id.isdigit():
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=remote_id,
                error_detail="번개장터 원격 상품번호가 없어 삭제를 진행하지 않았습니다.",
            )
        return self._change_hidden_state(listing, delete=True)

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
        reload_manage_page: bool = False,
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

        # A target PID must be discovered independently of the ledger's possibly
        # stale visibility state. All hide/unhide work is based on the live row.
        source_filter = ALL_HIDDEN_STATUS_LABEL
        action_selector = BULK_DELETE_PRODUCT_SELECTOR if delete else BULK_HIDE_PRODUCT_SELECTOR
        action_label = "삭제" if delete else "상품숨김" if hidden else "숨김해제"
        completed_pids: set[str] = set()
        previous_signature: tuple[str, ...] | None = None
        page_number = 0
        title_pids: dict[str, set[str]] = {}
        if delete and len(by_pid) <= PROSHOP_TITLE_SEARCH_MAX_ITEMS:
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
                page = self._acquire_role_page("manage", BUNJANG_MANAGE_URL)
                if reload_manage_page or not self._is_manage_url(str(page.url)):
                    # Drop any stale edit-mode/filter/page state from the
                    # previous batch before reading the live rows.
                    page.goto(BUNJANG_MANAGE_URL)
                self._wait_for_hidden_status_filter(page)
                if title_search_active:
                    self._select_all_status_filters(page)
                else:
                    title_input = page.locator(PROSHOP_TITLE_SEARCH_INPUT_SELECTOR)
                    if title_input.count() != 1:
                        raise RuntimeError("프로상점 상품명 검색 입력칸을 비우지 못했습니다.")
                    title_input.fill("")
                    self._select_all_status_filters(page)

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
                        if hidden is not None and not delete:
                            desired_state = "hidden" if hidden else "visible"
                            already_in_state: list[tuple[str, Any]] = []
                            rows_needing_action: list[tuple[str, Any]] = []
                            for pid, row in current_rows:
                                actual_state = self._row_hidden_action(row, columns)
                                if actual_state == desired_state:
                                    already_in_state.append((pid, row))
                                else:
                                    rows_needing_action.append((pid, row))
                            current_rows = rows_needing_action
                            for pid, _row in already_in_state:
                                listing = by_pid[pid]
                                outcome = MutationOutcome.verified_ok(
                                    remote_listing_id=pid,
                                    detail=(
                                        f"번개장터 PID {pid}가 이미 요청한 숨김 상태입니다."
                                    ),
                                    metadata={
                                        "already_in_state": True,
                                        "actual_hidden": hidden,
                                        "api_verified": False,
                                    },
                                )
                                completed_pids.add(pid)
                                page_outcome = {listing.listing_id: outcome}
                                if page_callback is not None:
                                    try:
                                        override = page_callback((listing,), page_outcome)
                                        if override is not None:
                                            page_outcome.update(override)
                                    except Exception as exc:
                                        page_outcome[listing.listing_id] = (
                                            MutationOutcome.quarantine_reconcile(
                                                remote_listing_id=pid,
                                                error_detail=(
                                                    "숨김 상태는 이미 일치하지만 원장 커밋에 "
                                                    f"실패했습니다: {exc}"
                                                ),
                                                forensic_bundle=self._mutation_forensics(
                                                    "bunjang_manage_batch_mutation_failed"
                                                ),
                                                metadata={"mutation_attempted": False},
                                            )
                                        )
                                outcomes.update(page_outcome)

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
                                    if not self._wait_for_row_hidden_action(
                                        page, next_pid, columns, "visible"
                                    ):
                                        raise RuntimeError(
                                            f"PID {next_pid}의 숨김해제 후 행 상태가 "
                                            "변경되지 않았습니다."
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

                            if delete:
                                self._select_manage_hidden_filter(
                                    page, ALL_HIDDEN_STATUS_LABEL
                                )
                                _states, deleted_ids = self._scan_proshop_pid_states(
                                    page, target_ids
                                )
                                verified_ids = target_ids.difference(deleted_ids)
                            else:
                                states: dict[str, str] = {}
                                found_ids: set[str] = set()
                                for pid in target_ids:
                                    expected_state = "hidden" if hidden else "visible"
                                    if self._wait_for_row_hidden_action(
                                        page, pid, columns, expected_state
                                    ):
                                        found_ids.add(pid)
                                        states[pid] = expected_state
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
            listings,
            hidden=hidden,
            delete=False,
            page_callback=page_callback,
            reload_manage_page=True,
        )

    @staticmethod
    def _verify_proshop_delete_response(response: Any) -> None:
        if getattr(response, "ok", False) is not True:
            raise RuntimeError(
                "프로상점 삭제 API가 성공 응답(ok == True)을 반환하지 않았습니다: "
                f"status={getattr(response, 'status', 'unknown')}"
            )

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
        if (
            not bool(getattr(response, "ok", False))
            or getattr(response, "status", None) != 200
        ):
            raise RuntimeError(
                "프로상점 숨김 API가 HTTP 200 OK를 반환하지 않았습니다: "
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
    def _wait_for_proshop_delete_modal_closed(page: Any) -> None:
        page.locator(PROSHOP_DELETE_BACKDROP_SELECTOR).wait_for(
            state="detached", timeout=30_000
        )
        page.get_by_role(
            "button", name=PROSHOP_DELETE_CONFIRM_LABEL, exact=True
        ).wait_for(state="detached", timeout=30_000)

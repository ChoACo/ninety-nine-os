from __future__ import annotations

import logging

from .proshop_common import (
    ALL_HIDDEN_STATUS_LABEL,
    BUNJANG_MANAGE_URL,
    IMAGE_LIMIT_PER_PRODUCT,
    MANAGE_CELLS_SELECTOR,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MAX_MANAGE_PAGES,
    MAX_PAGE_SAVE_RESTARTS,
    PROSHOP_DESCRIPTION_DONE_LABEL,
    PROSHOP_DESCRIPTION_MODAL_HEADING,
    PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR,
    PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR,
    PROSHOP_IMAGE_DONE_LABEL,
    PROSHOP_IMAGE_FILE_INPUT_SELECTOR,
    PROSHOP_IMAGE_MODAL_HEADING,
    PROSHOP_TAG_BUTTON_SELECTOR,
    PROSHOP_TAG_INPUT_SELECTOR,
    PROSHOP_TITLE_SEARCH_MAX_ITEMS,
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
    time,
)
from .proshop_edit_helpers import ProshopEditHelpersMixin
from .proshop_edit_verification import ProshopEditVerificationMixin

logger = logging.getLogger(__name__)


# A successful bulk PATCH can re-sort the manage table by 상품 수정일 while the
# DOM re-renders. Give that short transition a bounded moment before deciding a
# saved row disappeared from the current pagination.
_SAVE_RERENDER_SETTLE_MS = 1_000


class ProshopEditMixin(
    ProshopEditHelpersMixin,
    ProshopEditVerificationMixin,
    ProshopCommonMixin,
):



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
















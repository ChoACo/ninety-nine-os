"""Post-save verification, normal-view restoration, and recovery for Bunjang ProShop edit mode."""

from __future__ import annotations

import logging

from .proshop_common import (
    BUNJANG_MANAGE_URL,
    EDIT_MODE_EXIT_LABEL,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    PROSHOP_BULK_SAVE_API_PATH,
    PROSHOP_DESCRIPTION_MODAL_HEADING,
    PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR,
    PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR,
    PROSHOP_IMAGE_MODAL_HEADING,
    PROSHOP_MODAL_CLOSE_SELECTOR,
    PROSHOP_SIZE_MODAL_HEADING,
    Any,
    Mapping,
    Sequence,
    _PreparedBunjangEdit,
    re,
    time,
    urlsplit,
)

logger = logging.getLogger(__name__)


# A successful bulk PATCH can re-sort the manage table by 상품 수정일 while the
# DOM re-renders. Give that short transition a bounded moment before deciding a
# saved row disappeared from the current pagination.
_SAVE_RERENDER_SETTLE_MS = 1_000



class ProshopEditVerificationMixin:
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

"""Mocked Bunjang WebCDP workflows and measured selector contracts."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from bs4 import BeautifulSoup
from openpyxl import load_workbook

from nnos.channels.base import MutationOutcome, PublishRequest
from nnos.channels.bunjang import adapter as adapter_module
from nnos.channels.bunjang.adapter import (
    CDP_FILE_TRANSFER_MAX_BYTES,
    IMAGE_BATCH_MAX_BYTES,
    BunjangAdapter,
    image_chunks,
)
from nnos.channels.bunjang.exporter import stage_upload_bundle
from nnos.channels.bunjang.selectors import (
    BULK_UPLOAD_QUEUE_URL,
    BULK_UPLOAD_URL,
    BUNJANG_MANAGE_URL,
    BUNJANG_ORDERING_API_ORIGIN,
    BUNJANG_ORDERING_API_PATH,
    BUNJANG_ORDERING_API_SORT,
    BUNJANG_ORDERING_URL,
    DEFAULT_BUNJANG_URL,
    EDIT_MODE_LABEL,
    GRID_IMAGE_CELL_SELECTOR,
    GRID_ROWS_SELECTOR,
    GRID_STATUS_CELL_SELECTOR,
    GRID_TITLE_CELL_SELECTOR,
    HIDE_PRODUCT_LABEL,
    IMAGE_UPLOAD_CLOSE_LABEL,
    IMAGE_UPLOAD_COMPLETE_LABEL,
    IMAGE_UPLOAD_INPUT_SELECTOR,
    MANAGE_CELLS_SELECTOR,
    MANAGE_HEADERS_SELECTOR,
    MANAGE_NAME_INPUT_SELECTOR,
    MANAGE_PRICE_INPUT_SELECTOR,
    MANAGE_ROW_CHECKBOX_SELECTOR,
    MANAGE_ROWS_SELECTOR,
    MANAGE_TABLE_SELECTOR,
    MASS_UPLOAD_HEADING,
    PROSHOP_BULK_NAV_SELECTOR,
    SAVE_SELECTED_LABEL,
    SOLD_STATUS_LABEL,
)
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.web_cdp import CdpPageHandle


class _Locator:
    def __init__(
        self, page: _Page, selector: str = "", *, role: str = "", name: str = "", index: int = 0
    ):
        self.page = page
        self.selector = selector
        self.role = role
        self.name = name
        self.index = index

    def count(self) -> int:
        if self.role == "heading":
            return int(
                self.name
                in (
                    {MASS_UPLOAD_HEADING}
                    if self.page.is_main and self.page.bulk_heading
                    else {"이미지 통합 업로드"}
                    if not self.page.is_main
                    else set()
                )
            )
        if self.role == "button":
            if self.name == IMAGE_UPLOAD_CLOSE_LABEL:
                return int(not self.page.is_main and self.page.image_upload_complete)
            return 1
        if self.selector == GRID_ROWS_SELECTOR:
            return self.page.total
        if self.selector == "button":
            return 0
        if self.selector == GRID_STATUS_CELL_SELECTOR or self.selector in {
            GRID_IMAGE_CELL_SELECTOR,
            GRID_TITLE_CELL_SELECTOR,
        }:
            return 1
        if self.selector == PROSHOP_BULK_NAV_SELECTOR:
            return int(self.page.is_main and self.page.proshop_nav)
        return 0

    def nth(self, index: int) -> _Locator:
        return _Locator(
            self.page,
            self.selector,
            role=self.role,
            name=self.name,
            index=index,
        )

    def locator(self, selector: str) -> _Locator:
        return _Locator(self.page, selector)

    def filter(self, *, has_text: str | None = None, has: Any = None) -> _Locator:
        _ = has_text, has
        return self

    def inner_text(self) -> str:
        if self.selector == "body":
            return self.page.body_text
        if self.selector == GRID_STATUS_CELL_SELECTOR:
            return self.page.row_status
        if self.selector == GRID_TITLE_CELL_SELECTOR:
            return f"테스트 상품 {self.index + 1}"
        return ""

    def get_attribute(self, name: str) -> str | None:
        return "error-highlighted" if name == "class" and self.page.error_row else ""

    def set_input_files(self, files: Any) -> None:
        values = [files] if isinstance(files, str) else list(files)
        if self.page.is_main:
            self.page.total = self.page.expected_rows
        else:
            self.page.image_upload_complete = True
            self.page.body_text = (
                f"{IMAGE_UPLOAD_COMPLETE_LABEL}\n1/1장\n{IMAGE_UPLOAD_CLOSE_LABEL}"
            )
        _ = values

    def wait_for(self, *, state: str, timeout: int) -> None:
        _ = timeout
        assert state == "visible"
        if self.count() != 1:
            raise TimeoutError(f"화면 요소가 표시되지 않았습니다: {self.role or self.selector}")

    def is_disabled(self) -> bool:
        return False

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        if self.role == "button" and self.name == "전체 상품 등록":
            self.page.register_clicks += 1
            if self.page.transport.submit_empties_queue:
                self.page.total = 0
                self.page.url = BULK_UPLOAD_QUEUE_URL
                self.page.body_text = "등록 대기 목록 · 통합 테스트 맨투맨 · 등록 대기"
        elif self.role == "button" and self.name == IMAGE_UPLOAD_CLOSE_LABEL:
            self.page.close_clicks += 1
            self.page.closed = True


class _CounterLocator(_Locator):
    def __init__(self, page: _Page):
        super().__init__(page, "p")

    def filter(self, **_kwargs: object) -> _CounterLocator:
        return self

    def count(self) -> int:
        return 1

    def inner_text(self) -> str:
        return f"총 {self.page.total}개 중"


class _PopupInfo:
    value: _Page


class _Page:
    def __init__(
        self,
        *,
        transport: _FakeTransport,
        is_main: bool = True,
        total: int = 0,
        row_status: str = "가능",
        error_row: bool = False,
        bulk_heading: bool = True,
        proshop_nav: bool = True,
        redirect_url: str | None = None,
    ) -> None:
        self.transport = transport
        self.is_main = is_main
        self.total = total
        self.row_status = row_status
        self.error_row = error_row
        self.bulk_heading = bulk_heading
        self.proshop_nav = proshop_nav
        self.redirect_url = redirect_url
        self.expected_rows = 1
        self.url = (
            DEFAULT_BUNJANG_URL
            if is_main
            else "https://seller.bunjang.co.kr/image-upload?from=after-excel"
        )
        self.closed = False
        self.image_upload_complete = False
        self.body_text = ""
        self.close_clicks = 0
        self.context = self
        self.pages: list[_Page] = [self] if is_main else []
        self.register_clicks = 0
        self.navigation: list[str] = []

    def content(self) -> str:
        return f"<p>총 {self.total}개</p>"

    def locator(self, selector: str, **_kwargs: object) -> _Locator:
        if selector == "p":
            return _CounterLocator(self)
        return _Locator(self, selector)

    def on(self, _event: str, _handler: object) -> None:
        return None

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> _Locator:
        _ = exact
        return _Locator(self, role=role, name=name)

    @contextmanager
    def expect_popup(self, *, timeout: int):
        _ = timeout
        popup = _Page(transport=self.transport, is_main=False)
        self.pages.append(popup)
        info = _PopupInfo()
        info.value = popup
        yield info

    def is_closed(self) -> bool:
        return self.closed

    def wait_for_timeout(self, timeout: float) -> None:
        _ = timeout

    def screenshot(self, *, path: str, full_page: bool = True) -> bytes:
        _ = full_page
        Path(path).write_bytes(b"preview")
        return b"preview"

    def set_default_timeout(self, timeout: float) -> None:
        _ = timeout

    def goto(self, url: str) -> None:
        self.url = url
        self.navigation.append(url)


class _FakeTransport:
    kind = TransportKind.WEB_CDP
    transport_id = "web_cdp:bunjang:test"

    def __init__(
        self,
        *,
        total: int = 0,
        row_status: str = "가능",
        error_row: bool = False,
        submit_empties_queue: bool = True,
    ) -> None:
        self.submit_empties_queue = submit_empties_queue
        self.session_count = 0
        self.page = _Page(
            transport=self,
            total=total,
            row_status=row_status,
            error_row=error_row,
        )

    @contextmanager
    def acquire_session(self, purpose: str):
        _ = purpose
        self.session_count += 1
        yield object()

    def ensure_single_tab(self) -> None:
        return None

    def acquire_primary_page(self) -> CdpPageHandle:
        if getattr(self, "acquire_error", None) is not None:
            raise self.acquire_error
        return self.page  # type: ignore[return-value]

    def check_transport(self) -> TransportHealth:
        return TransportHealth(
            kind=TransportKind.WEB_CDP,
            transport_id=self.transport_id,
            connected=True,
            target_ready=True,
            endpoint="http://127.0.0.1:9222",
        )

    def capture_forensics(self, label: str) -> None:
        _ = label
        return None


def _request(image: Path) -> PublishRequest:
    sku = Sku(
        sku_id="sku-integration",
        sku_code="NN-TEST-002",
        content_uid="content-integration",
        state=SkuState.ANALYZED,
        title="통합 테스트 맨투맨",
        category="남성의류 맨투맨",
        gender_target=GenderTarget.MEN,
        size="M",
        description="검증을 위한 상품 설명입니다.",
        base_list_price_krw=12000,
    )
    return PublishRequest(
        sku=sku,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        price_krw=12000,
        media_paths=(image,),
        idempotency_key="integration-key",
    )


def _adapter(tmp_path: Path, transport: _FakeTransport) -> BunjangAdapter:
    return BunjangAdapter(
        transport=transport,  # type: ignore[arg-type]
        output_root=tmp_path / "staged",
        verify_timeout_ms=100,
        poll_interval_ms=10,
        import_timeout_ms=100,
        image_upload_timeout_ms=100,
        queue_empty_timeout_ms=100,
    )


def _fixture(name: str) -> BeautifulSoup:
    path = Path(__file__).parents[1] / "fixtures" / "dom" / name
    return BeautifulSoup(path.read_text(encoding="utf-8"), "html.parser")


def test_measured_selectors_match_bunjang_dom_fixtures() -> None:
    bulk = _fixture("bunjang_bulk_dom.html")
    popup = _fixture("bunjang_image_popup_dom.html")
    assert DEFAULT_BUNJANG_URL == "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"
    assert bulk.select(GRID_ROWS_SELECTOR)
    cells = bulk.select(GRID_ROWS_SELECTOR)[0]
    assert cells.select_one(GRID_STATUS_CELL_SELECTOR) is not None
    assert cells.select_one(GRID_IMAGE_CELL_SELECTOR) is not None
    assert cells.select_one(GRID_TITLE_CELL_SELECTOR) is not None
    assert any("엑셀 업로드" in label.get_text() for label in bulk.select("label"))
    assert len(bulk.select(PROSHOP_BULK_NAV_SELECTOR)) == 1
    assert bulk.find(string="이미지 통합 업로드") is not None
    assert bulk.find(string="전체 상품 등록") is not None
    assert popup.find(string="사진추가") is not None
    assert (
        popup.select_one(IMAGE_UPLOAD_INPUT_SELECTOR.replace('label:has-text("사진추가") ', ""))
        is not None
    )


def test_image_upload_completion_clicks_close_and_returns_to_main_page(
    tmp_path: Path,
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    adapter = _adapter(tmp_path, transport)
    bundle = stage_upload_bundle(
        (_request(image),),
        output_root=tmp_path / "completion-stage",
    )

    adapter._upload_images(transport.page, bundle)

    popup = transport.page.pages[-1]
    assert IMAGE_UPLOAD_COMPLETE_LABEL in popup.body_text
    assert popup.close_clicks == 1
    assert popup.is_closed()
    assert transport.page.register_clicks == 0

def test_live_image_completion_fixture_has_exact_close_button() -> None:
    popup = _fixture("bunjang_image_popup_complete_dom.html")
    assert popup.find("button", string=IMAGE_UPLOAD_CLOSE_LABEL) is not None
    assert IMAGE_UPLOAD_COMPLETE_LABEL in popup.get_text(" ", strip=True)
    assert "1/1장" in popup.get_text(" ", strip=True)


def test_popup_lookup_accepts_live_path_without_query_string() -> None:
    transport = _FakeTransport()
    adapter = _adapter(Path("."), transport)
    popup = _Page(transport=transport, is_main=False)
    popup.url = "https://seller.bunjang.co.kr/image-upload"
    transport.page.pages.append(popup)

    assert adapter._popup_for_page(transport.page) is popup


def test_image_chunks_obey_35mb_and_500_file_limits(tmp_path: Path) -> None:
    paths: list[Path] = []
    for index in range(6):
        path = tmp_path / f"{index}.jpg"
        with path.open("wb") as handle:
            handle.truncate(10 * 1024 * 1024)
        paths.append(path)
    chunks = image_chunks(paths)
    assert len(chunks) == 2
    assert all(len(chunk) <= 500 for chunk in chunks)
    assert all(
        sum(item.stat().st_size for item in chunk) <= IMAGE_BATCH_MAX_BYTES for chunk in chunks
    )
    assert IMAGE_BATCH_MAX_BYTES < CDP_FILE_TRANSFER_MAX_BYTES


def test_existing_queue_blocks_before_excel_upload(tmp_path: Path) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport(total=2)
    outcome = _adapter(tmp_path, transport).publish(_request(image), dry_run=True)
    assert not outcome.succeeded
    assert outcome.listing_status == ListingStatus.DRAFT
    assert "기존 등록 대기" in outcome.error_detail
    assert transport.page.total == 2


def test_impossible_grid_row_fails_closed(tmp_path: Path) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport(row_status="불가능")
    outcome = _adapter(tmp_path, transport).publish(_request(image), dry_run=True)
    assert not outcome.succeeded
    assert outcome.listing_status == ListingStatus.DRAFT
    assert "검수 실패" in outcome.error_detail


def test_dry_run_never_clicks_register_button(tmp_path: Path) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    outcome = _adapter(tmp_path, transport).publish(_request(image), dry_run=True)
    assert not outcome.succeeded
    assert outcome.verified
    assert outcome.listing_status == ListingStatus.DRAFT
    assert outcome.channel_payload["dry_run"] is True
    assert transport.page.total == 1
    assert transport.page.register_clicks == 0


def test_submit_false_uploads_verifies_and_never_clicks_register_button(
    tmp_path: Path,
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    outcomes = _adapter(tmp_path, transport).publish_batch(
        (_request(image),), submit=False
    )

    assert len(outcomes) == 1
    assert outcomes[0].verified
    assert not outcomes[0].succeeded
    assert outcomes[0].listing_status == ListingStatus.DRAFT
    assert outcomes[0].channel_payload["submit"] is False
    assert transport.page.total == 1
    assert transport.page.register_clicks == 0


def test_submit_reads_manage_ids_only_after_bulk_upload_and_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    # Starting from the product-management view must not trigger an early read.
    transport.page.url = BUNJANG_MANAGE_URL
    reads: list[tuple[str, int, int, int | None]] = []

    def managed_rows(
        _adapter: BunjangAdapter,
        page: _Page,
        *,
        wait_for_rows: bool = False,
        max_rows: int | None = None,
    ) -> list[tuple[str, str, int]]:
        _ = wait_for_rows
        reads.append((page.url, page.total, page.register_clicks, max_rows))
        page.goto(BUNJANG_MANAGE_URL)
        return [("registered-1", "통합 테스트 맨투맨", 12_000)]

    monkeypatch.setattr(BunjangAdapter, "_managed_product_rows", managed_rows)
    outcomes = _adapter(tmp_path, transport).publish_batch((_request(image),), submit=True)

    assert outcomes[0].succeeded and outcomes[0].verified
    assert reads == [(BULK_UPLOAD_QUEUE_URL, 0, 1, 1)]
    assert transport.page.navigation == [BULK_UPLOAD_URL, BUNJANG_MANAGE_URL]
    assert transport.page.url == BUNJANG_MANAGE_URL


def test_submit_retries_newest_prefix_until_published_pid_is_visible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    reads: list[int | None] = []
    waits: list[int] = []

    def managed_rows(
        _adapter: BunjangAdapter,
        _page: _Page,
        *,
        wait_for_rows: bool = False,
        max_rows: int | None = None,
    ) -> list[tuple[str, str, int]]:
        assert wait_for_rows is True
        reads.append(max_rows)
        if len(reads) == 1:
            return []
        return [("registered-1", "통합 테스트 맨투맨", 12_000)]

    monkeypatch.setattr(BunjangAdapter, "_managed_product_rows", managed_rows)
    transport.page.wait_for_timeout = lambda timeout: waits.append(int(timeout))  # type: ignore[method-assign]

    outcomes = _adapter(tmp_path, transport).publish_batch((_request(image),), submit=True)

    assert outcomes[0].succeeded and outcomes[0].remote_listing_id == "registered-1"
    assert reads == [1, 1]
    assert waits == [500]
    assert transport.page.register_clicks == 1


@pytest.mark.parametrize("tamper", ["rows", "ah_filename"])
def test_validate_staged_excel_blocks_bad_workbook_before_upload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tamper: str,
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    request = _request(image)
    bundle = stage_upload_bundle(
        (request,),
        output_root=tmp_path / "staged",
    )
    workbook = load_workbook(bundle.excel_path)
    try:
        sheet = workbook.active
        if tamper == "rows":
            sheet.delete_rows(6, 1)
        else:
            sheet.cell(6, 34).value = "missing-staged-image.jpg"
        workbook.save(bundle.excel_path)
    finally:
        workbook.close()

    transport = _FakeTransport()
    monkeypatch.setattr(adapter_module, "stage_upload_bundle", lambda *_a, **_kw: bundle)

    with pytest.raises(RuntimeError, match="불일치"):
        _adapter(tmp_path, transport).publish_batch((request,), submit=False)

    assert transport.session_count == 0
    assert transport.page.register_clicks == 0


def test_submit_without_verified_product_number_is_not_reported_active(tmp_path: Path) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport(submit_empties_queue=True)
    outcome = _adapter(tmp_path, transport).publish(_request(image), dry_run=False)
    assert not outcome.succeeded
    assert not outcome.verified
    assert outcome.listing_status == ListingStatus.RECONCILE_REQUIRED
    assert not outcome.remote_listing_id
    assert transport.page.total == 0


def test_uncertain_post_submit_is_quarantined(tmp_path: Path) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport(submit_empties_queue=False)
    outcome = _adapter(tmp_path, transport).publish(_request(image), dry_run=False)
    assert not outcome.succeeded
    assert outcome.reconcile_required
    assert outcome.listing_status == ListingStatus.RECONCILE_REQUIRED


@pytest.mark.parametrize("failure", ["connection", "screen"])
def test_publish_pre_submit_failures_are_retryable_not_reconcile(
    tmp_path: Path, failure: str
) -> None:
    image = tmp_path / "front.jpg"
    image.write_bytes(b"jpeg")
    transport = _FakeTransport()
    if failure == "connection":
        transport.acquire_error = RuntimeError("Playwright connection closed")
    else:
        transport.page.url = "https://seller.bunjang.co.kr/login"
        transport.page.redirect_url = "https://seller.bunjang.co.kr/login"
        transport.page.bulk_heading = False
        transport.page.goto = lambda _url: setattr(
            transport.page, "url", transport.page.redirect_url
        )
    outcome = _adapter(tmp_path, transport).publish(
        _request(image), dry_run=(failure == "screen")
    )

    assert not outcome.succeeded
    assert not outcome.reconcile_required
    assert outcome.listing_status == ListingStatus.DRAFT
    assert outcome.channel_payload["submitted"] is False
    assert "단계 '" in outcome.error_detail
    assert "현재 URL=https://seller.bunjang.co.kr/" in outcome.error_detail
    if failure == "connection":
        assert "Playwright connection closed" in outcome.error_detail
    else:
        assert "프로상점" in outcome.error_detail or "화면" in outcome.error_detail


class _ManageDialog:
    def __init__(self, page: _ManagePage) -> None:
        self.page = page
        self.type = "confirm"

    def accept(self) -> None:
        self.page.dialog_accepted = True

    def dismiss(self) -> None:
        self.page.dialog_accepted = False


class _ManageLocator:
    def __init__(
        self,
        page: _ManagePage,
        selector: str,
        *,
        row_index: int | None = None,
        cell_index: int | None = None,
        index: int = 0,
        role: str = "",
        name: str = "",
    ) -> None:
        self.page = page
        self.selector = selector
        self.row_index = row_index
        self.cell_index = cell_index
        self.index = index
        self.role = role
        self.name = name

    def count(self) -> int:
        if self.selector == MANAGE_TABLE_SELECTOR:
            return 1
        if self.selector == MANAGE_HEADERS_SELECTOR:
            return len(self.page.headers)
        if self.selector == MANAGE_ROWS_SELECTOR:
            return len(self.page.rows)
        if self.selector == MANAGE_CELLS_SELECTOR:
            return len(self.page.headers) if self.row_index is not None else 0
        if self.selector == MANAGE_ROW_CHECKBOX_SELECTOR:
            return int(self.row_index is not None)
        if self.selector in {MANAGE_NAME_INPUT_SELECTOR, MANAGE_PRICE_INPUT_SELECTOR}:
            return int(self.row_index is not None)
        if self.selector == "input" and self.cell_index == self.page.headers.index("판매상태"):
            return 1
        if self.role == "button":
            if self.name == EDIT_MODE_LABEL:
                return int(not self.page.edit_mode)
            if self.name == SAVE_SELECTED_LABEL:
                return int(self.page.edit_mode)
            if self.name == HIDE_PRODUCT_LABEL and self.row_index is not None:
                return 1
        return 0

    def nth(self, index: int) -> _ManageLocator:
        return _ManageLocator(
            self.page,
            self.selector,
            row_index=index if self.selector == MANAGE_ROWS_SELECTOR else self.row_index,
            cell_index=self.cell_index,
            index=index,
            role=self.role,
            name=self.name,
        )

    def locator(self, selector: str) -> _ManageLocator:
        if self.row_index is not None and selector == MANAGE_CELLS_SELECTOR:
            return _ManageLocator(self.page, selector, row_index=self.row_index)
        if self.cell_index is not None and selector == "input":
            return _ManageLocator(
                self.page,
                selector,
                row_index=self.row_index,
                cell_index=self.cell_index,
            )
        return _ManageLocator(
            self.page,
            selector,
            row_index=self.row_index,
            cell_index=self.cell_index,
        )

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> _ManageLocator:
        _ = exact
        return _ManageLocator(
            self.page,
            "",
            row_index=self.row_index,
            role=role,
            name=name,
        )

    def inner_text(self) -> str:
        if self.selector == MANAGE_HEADERS_SELECTOR:
            return self.page.headers[self.index]
        if self.selector == MANAGE_CELLS_SELECTOR and self.row_index is not None:
            field = self.page.headers[self.index]
            row = self.page.rows[self.row_index]
            return str(row.get(field, ""))
        return ""

    def input_value(self) -> str:
        if self.row_index is None:
            return ""
        row = self.page.rows[self.row_index]
        if self.selector == MANAGE_NAME_INPUT_SELECTOR:
            return str(row["상품명"])
        if self.selector == MANAGE_PRICE_INPUT_SELECTOR:
            amount = str(row["가격"])
            return amount if self.page.edit_mode else f"{int(amount):,}원"
        if self.selector == "input" and self.cell_index is not None:
            return str(row["판매상태"])
        return ""

    def fill(self, value: str) -> None:
        assert self.row_index is not None
        assert self.selector == MANAGE_PRICE_INPUT_SELECTOR
        assert self.page.edit_mode
        self.page.rows[self.row_index]["가격"] = value

    def get_attribute(self, name: str) -> str | None:
        if name == "readonly" and self.selector in {
            MANAGE_NAME_INPUT_SELECTOR,
            MANAGE_PRICE_INPUT_SELECTOR,
        }:
            return None if self.page.edit_mode else "readonly"
        return None

    def is_checked(self) -> bool:
        if self.row_index is None:
            return False
        return bool(self.page.rows[self.row_index]["selected"])

    def is_disabled(self) -> bool:
        return False

    def is_enabled(self) -> bool:
        return True

    def click(self) -> None:
        if self.selector == MANAGE_ROW_CHECKBOX_SELECTOR and self.row_index is not None:
            self.page.rows[self.row_index]["selected"] = True
        elif self.role == "button" and self.name == EDIT_MODE_LABEL:
            self.page.edit_mode = True
            self.page.edit_clicks += 1
        elif self.role == "button" and self.name == SAVE_SELECTED_LABEL:
            self.page.save_clicks += 1
            self.page.edit_mode = False
        elif self.role == "button" and self.name == HIDE_PRODUCT_LABEL:
            assert self.row_index is not None
            self.page.hide_clicks += 1
            for listener in tuple(self.page.dialog_listeners):
                listener(_ManageDialog(self.page))
            row = self.page.rows[self.row_index]
            pid = str(row["상품번호"])
            request = SimpleNamespace(
                method="PATCH",
                post_data_json=[
                    {"pid": int(pid) if pid.isdigit() else pid, "isHidden": True}
                ],
            )
            response_body = {
                "data": {
                    "updatedProducts": [
                        {
                            "pid": request.post_data_json[0]["pid"],
                            "name": row["상품명"],
                        }
                    ],
                    "failedUpdateProducts": [],
                }
            }
            self.page.last_state_response = SimpleNamespace(
                url="https://api.bunjang.co.kr/api/pms/v2/products-bulk",
                request=request,
                ok=True,
                status=200,
                json=lambda: response_body,
            )
            self.page.rows.pop(self.row_index)


class _ManagePage:
    def __init__(self, fixture: BeautifulSoup, *, sold_first: bool = False) -> None:
        self.url = BUNJANG_MANAGE_URL
        self.headers = [
            header.get_text(" ", strip=True) for header in fixture.select(MANAGE_HEADERS_SELECTOR)
        ]
        self.rows: list[dict[str, Any]] = []
        for index, element in enumerate(fixture.select(MANAGE_ROWS_SELECTOR)[:2]):
            cells = element.select("td[role='cell']")
            data = dict(
                zip(
                    self.headers,
                    [cell.get_text(" ", strip=True) for cell in cells],
                    strict=False,
                )
            )
            data["상품명"] = element.select_one(MANAGE_NAME_INPUT_SELECTOR).get("value", "")
            data["가격"] = (
                element.select_one(MANAGE_PRICE_INPUT_SELECTOR)
                .get("value", "")
                .replace(",", "")
                .replace("원", "")
            )
            data["판매상태"] = SOLD_STATUS_LABEL if sold_first and index == 0 else "판매중"
            data["selected"] = False
            self.rows.append(data)
        self.edit_mode = False
        self.edit_clicks = 0
        self.save_clicks = 0
        self.hide_clicks = 0
        self.dialog_accepted = False
        self.dialog_listeners: list[Any] = []
        self.status_change_clicks = 0
        self.waits: list[tuple[str, int]] = []
        self.last_state_response: Any | None = None

    def locator(self, selector: str) -> _ManageLocator:
        return _ManageLocator(self, selector)

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> _ManageLocator:
        _ = exact
        return _ManageLocator(self, "", role=role, name=name)

    def on(self, event: str, listener: Any) -> None:
        if event == "dialog":
            self.dialog_listeners.append(listener)

    def remove_listener(self, event: str, listener: Any) -> None:
        if event == "dialog":
            self.dialog_listeners.remove(listener)

    def goto(self, url: str) -> None:
        self.url = url

    def wait_for_selector(
        self, selector: str, *, state: str, timeout: int
    ) -> None:
        assert state == "attached"
        self.waits.append((selector, timeout))

    @contextmanager
    def expect_response(self, predicate: Any, *, timeout: int):
        _ = timeout
        response_info = SimpleNamespace(value=None)
        yield response_info
        response_info.value = self.last_state_response
        if response_info.value is None or not predicate(response_info.value):
            raise AssertionError("Expected Bunjang hidden-state PATCH response")


class _ManageTransport:
    kind = TransportKind.WEB_CDP
    transport_id = "web_cdp:bunjang:manage-test"

    def __init__(self, page: _ManagePage) -> None:
        self.page = page
        self.session_count = 0

    @contextmanager
    def acquire_session(self, purpose: str):
        _ = purpose
        self.session_count += 1
        yield object()

    def ensure_single_tab(self) -> None:
        return None

    def acquire_primary_page(self) -> CdpPageHandle:
        return self.page  # type: ignore[return-value]

    def capture_forensics(self, label: str) -> None:
        _ = label
        return None


def _managed_listing(remote_id: str) -> ChannelListing:
    return ChannelListing(
        listing_id=f"listing-{remote_id}",
        sku_id="sku-manage",
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=130_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id=remote_id,
    )


def test_manage_selectors_match_captured_read_and_edit_dom() -> None:
    manage = _fixture("bunjang_manage_dom.html")
    edit = _fixture("bunjang_manage_edit_dom.html")
    assert BUNJANG_MANAGE_URL == "https://seller.bunjang.co.kr/proshop/feature/products"
    for soup in (manage, edit):
        headers = soup.select(MANAGE_HEADERS_SELECTOR)
        labels = [header.get_text(" ", strip=True) for header in headers]
        assert all(labels.count(label) == 1 for label in ("상품번호", "상품명", "가격", "판매상태"))
        row = soup.select_one(MANAGE_ROWS_SELECTOR)
        assert row is not None
        assert row.select_one(MANAGE_ROW_CHECKBOX_SELECTOR) is not None
        assert row.select_one(MANAGE_NAME_INPUT_SELECTOR) is not None
        assert row.select_one(MANAGE_PRICE_INPUT_SELECTOR) is not None
        assert any(
            button.get_text(" ", strip=True) == HIDE_PRODUCT_LABEL
            for button in row.select("button")
        )
    assert any(
        button.get_text(" ", strip=True) == EDIT_MODE_LABEL for button in manage.select("button")
    )
    save_buttons = [
        button
        for button in edit.select("button[type='submit']")
        if SAVE_SELECTED_LABEL in button.get_text(" ", strip=True)
    ]
    assert len(save_buttons) == 1
    editable_price = edit.select_one(MANAGE_ROWS_SELECTOR).select_one(MANAGE_PRICE_INPUT_SELECTOR)
    assert editable_price is not None and editable_price.get("readonly") is None


def test_registered_bunjang_ids_are_resolved_from_new_exact_title_price_rows() -> None:
    page = _ManagePage(_fixture("bunjang_manage_dom.html"))
    before = BunjangAdapter._managed_product_rows(page)
    assert before is not None and len(before) == 2
    first_id, first_title, first_price = before[0]
    second_id, second_title, second_price = before[1]
    after = [
        *before,
        ("new-101", "새 상품 코트", 42_000),
        ("new-102", "새 상품 셔츠", 18_000),
        ("new-103", "새 상품 팬츠", 22_000),
    ]

    resolved = BunjangAdapter._match_new_product_ids(
        [
            ("새 상품 코트", 42_000),
            ("새 상품 셔츠", 18_000),
            ("새 상품 팬츠", 22_000),
        ],
        before,
        after,
    )

    assert resolved == ("new-101", "new-102", "new-103")
    assert first_id and first_title and first_price > 0
    assert second_id and second_title and second_price > 0


def test_managed_product_rows_stops_at_max_rows_before_old_duplicate_page() -> None:
    page = _ManagePage(_fixture("bunjang_manage_dom.html"))
    page.rows = [
        {
            "상품번호": f"new-{index}",
            "상품명": "상단 신상품" if index == 0 else f"상단 상품 {index}",
            "가격": "20000" if index == 0 else str(30_000 + index),
            "판매상태": "판매중",
            "selected": False,
        }
        for index in range(25)
    ] + [
        {
            "상품번호": "old-duplicate",
            "상품명": "상단 신상품",
            "가격": "20000",
            "판매상태": "판매중",
            "selected": False,
        }
    ]
    evaluate_calls: list[str] = []

    def evaluate(expression: str) -> object:
        evaluate_calls.append(expression)
        return {"total": 308, "start": 1, "end": 25, "text": "총 308개 중 1 - 25"}

    page.evaluate = evaluate  # type: ignore[attr-defined]
    products = BunjangAdapter._managed_product_rows(page, max_rows=25)

    assert products is not None and len(products) == 25
    assert evaluate_calls == []
    expected = [(title, price) for _remote_id, title, price in products]
    matched_ids = BunjangAdapter._match_new_product_ids(expected, (), products)
    assert matched_ids[0] == "new-0"
    assert "old-duplicate" not in matched_ids


def test_registered_bunjang_duplicate_title_price_cannot_be_guessed_to_a_sku() -> None:
    with pytest.raises(RuntimeError, match="유일하게 대조"):
        BunjangAdapter._match_new_product_ids(
            [("같은 상품", 20_000), ("같은 상품", 20_000)],
            (),
            (("new-1", "같은 상품", 20_000), ("new-2", "같은 상품", 20_000)),
        )


def test_publish_preflight_disambiguates_duplicate_title_price_pairs() -> None:
    from dataclasses import replace

    first = _request(Path("front.jpg"))
    second = replace(
        first,
        sku=replace(first.sku, sku_id="sku-second"),
        idempotency_key="second-key",
    )
    prepared = BunjangAdapter._ensure_unique_title_price((first, second))
    assert prepared[0].title_override != prepared[1].title_override
    assert all(len(request.title_override or "") <= 40 for request in prepared)


class _OrderingResponse:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.url = (
            f"{BUNJANG_ORDERING_API_ORIGIN}{BUNJANG_ORDERING_API_PATH}"
            f"?page=0&sort={BUNJANG_ORDERING_API_SORT.replace(',', '%2C')}"
        )
        self.ok = True
        self.status = 200
        self.request = SimpleNamespace(
            method="GET",
            all_headers=lambda: {"x-bun-auth-token": "test-token"},
        )
        self._payload = payload

    def json(self) -> dict[str, Any]:
        return self._payload


class _OrderingPage:
    def __init__(
        self, payload: dict[str, Any], later_pages: list[list[dict[str, Any]]] | None = None
    ) -> None:
        self.url = BUNJANG_MANAGE_URL
        self.payload = payload
        self.later_pages = later_pages or []
        self.listeners: list[Any] = []
        self.evaluate_calls = 0
        self.wait_calls = 0

    def locator(self, _selector: str) -> object:
        return object()

    def get_by_role(self, *_args: Any, **_kwargs: Any) -> object:
        return object()

    def on(self, event: str, listener: Any) -> None:
        if event == "response":
            self.listeners.append(listener)

    def remove_listener(self, event: str, listener: Any) -> None:
        if event == "response":
            self.listeners.remove(listener)

    def goto(self, url: str) -> None:
        self.url = url
        response = _OrderingResponse(self.payload)
        for listener in tuple(self.listeners):
            listener(response)

    def reload(self, **_kwargs: Any) -> None:
        self.goto(BUNJANG_ORDERING_URL)

    def wait_for_timeout(self, _timeout: int) -> None:
        self.wait_calls += 1

    def evaluate(self, _expression: str, arg: dict[str, Any]) -> dict[str, Any]:
        self.evaluate_calls += 1
        first = arg["first"]
        orders = [item for batch in self.later_pages for item in batch]
        return {"orders": orders, "pages": first.get("totalPages", 1)}


class _OrderingTransport(_ManageTransport):
    def __init__(self, page: _OrderingPage) -> None:
        self.page = page
        self.session_count = 0


def _order_record(
    order_id: int,
    remote_id: int,
    title: str,
    price: int,
    status: str,
) -> dict[str, Any]:
    paid_at = "2026-12-07T12:00:00+09:00"
    return {
        "order": {
            "id": order_id,
            "orderDoneDateTime": paid_at,
            "orderStatusCode": status.casefold(),
            "orderStatusLabel": status,
        },
        "product": {"id": remote_id, "name": title, "price": price},
        "items": [
            {
                "pid": remote_id,
                "name": title,
                "price": price,
                "orderStatusLabel": status,
            }
        ],
        "payment": {"setlDoneDateTime": paid_at},
    }


def test_sync_sold_matches_ordering_statuses_pid_and_exact_title_price() -> None:
    statuses = ("결제완료", "배송준비", "배송중", "배송 완료", "거래 완료")
    records = [
        _order_record(index + 1, 950_000_001 + index, f"상품 {index}", 40_000 + index, status)
        for index, status in enumerate(statuses)
    ]
    records[-2]["product"]["name"] = "Maison Kitsune Hoodie"
    records[-2]["items"][0]["name"] = "Maison Kitsune Hoodie"
    records[-2]["product"]["price"] = 22_000
    records[-2]["items"][0]["price"] = 22_000
    targets = [_managed_listing(str(950_000_001 + index)) for index in (0, 1, 2, 4)]
    targets.append(
        ChannelListing(
            listing_id="listing-title-price-fallback",
            sku_id="sku-title-price-fallback",
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=22_000,
            listing_status=ListingStatus.DELISTED,
            channel_payload={"bunjang_remote_title": "maison   kitsune hoodie"},
        )
    )
    later_record = _order_record(6, 950_000_006, "Refunded order", 50_000, "환불 완료")
    payload = {
        "data": records,
        "page": 0,
        "size": 20,
        "totalPages": 2,
        "totalElements": 6,
    }
    page = _OrderingPage(payload, later_pages=[[later_record]])
    adapter = BunjangAdapter(transport=_OrderingTransport(page))  # type: ignore[arg-type]

    signals = adapter.sync_sold(targets)

    assert BUNJANG_ORDERING_URL in page.url
    assert {signal.remote_listing_id for signal in signals} == {
        str(950_000_001 + index) for index in range(5)
    }
    assert {signal.raw_metadata["status"].replace(" ", "") for signal in signals} == {
        "결제완료",
        "배송준비",
        "배송중",
        "배송완료",
        "거래완료",
    }
    assert (
        next(
            signal for signal in signals if signal.remote_listing_id == str(950_000_004)
        ).final_sold_price_krw
        == 22_000
    )
    assert adapter.last_sync_sold_stats == {"scanned_pages": 2, "scanned_rows": 6}


def test_sync_sold_empty_ordering_api_returns_immediately() -> None:
    page = _OrderingPage({"data": [], "page": 0, "size": 20, "totalPages": 0, "totalElements": 0})
    adapter = BunjangAdapter(transport=_OrderingTransport(page))  # type: ignore[arg-type]

    assert adapter.sync_sold((_managed_listing("950000001"),)) == ()
    assert adapter.last_sync_sold_stats == {"scanned_pages": 0, "scanned_rows": 0}
    assert page.evaluate_calls == 0


def test_delist_delegates_to_single_listing_batch_hidden_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _managed_listing("900001")
    adapter = BunjangAdapter(transport=object())  # type: ignore[arg-type]
    calls: list[tuple[tuple[ChannelListing, ...], bool]] = []
    expected = MutationOutcome.verified_ok(remote_listing_id="900001")

    def set_hidden(listings: Any, *, hidden: bool, **_kwargs: Any) -> dict[str, MutationOutcome]:
        calls.append((tuple(listings), hidden))
        return {listing.listing_id: expected}

    monkeypatch.setattr(adapter, "set_listings_hidden_batch", set_hidden)

    outcome = adapter.delist(listing, reason="다른 채널 판매완료")

    assert outcome.succeeded and outcome.remote_listing_id == expected.remote_listing_id
    assert outcome.metadata["reason"] == "다른 채널 판매완료"
    assert calls == [((listing,), True)]

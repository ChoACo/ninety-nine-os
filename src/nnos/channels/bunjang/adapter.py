"""Fail-closed Bunjang bulk publisher over the official seller WebCDP UI."""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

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
    DEFAULT_BUNJANG_URL,
    EXCEL_UPLOAD_INPUT_SELECTOR,
    GRID_IMAGE_CELL_SELECTOR,
    GRID_ROWS_SELECTOR,
    GRID_STATUS_CELL_SELECTOR,
    GRID_TITLE_CELL_SELECTOR,
    IMAGE_UPLOAD_HEADING,
    IMAGE_UPLOAD_INPUT_SELECTOR,
    IMAGE_UPLOAD_POPUP_MARKER,
    MASS_UPLOAD_HEADING,
    NEXT_PAGE_SELECTOR,
    POSSIBLE_LABEL,
    SUBMIT_LABEL,
)
from nnos.config.paths import default_app_root
from nnos.domain.entities import ChannelListing, kst_now_iso
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.web_cdp import CdpPageHandle, WebCDPTransport

IMAGE_BATCH_LIMIT = 500
IMAGE_BATCH_MAX_BYTES = 35 * 1024 * 1024
CDP_FILE_TRANSFER_MAX_BYTES = 50 * 1024 * 1024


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
            page.set_default_timeout(15_000)
        return page

    @staticmethod
    def _queue_total(page: Any) -> int | None:
        soup = BeautifulSoup(str(page.content()), "html.parser")
        text = " ".join(soup.stripped_strings)
        match = re.search(r"총\s*(\d+)\s*개", text)
        return int(match.group(1)) if match else None

    @staticmethod
    def _row_count(page: Any) -> int:
        return int(page.locator(GRID_ROWS_SELECTOR).count())

    @classmethod
    def _queue_is_empty(cls, page: Any) -> bool:
        return cls._queue_total(page) == 0 and cls._row_count(page) == 0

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
    def _has_heading(page: Any, heading: str) -> bool:
        locator = page.get_by_role("heading", name=heading, exact=True)
        return bool(locator.count() == 1)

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
        if not self._has_heading(popup, IMAGE_UPLOAD_HEADING):
            raise RuntimeError("이미지 통합 업로드 팝업의 공식 제목을 확인하지 못했습니다.")
        return popup

    def _upload_images(self, page: Any, bundle: UploadBundle) -> None:
        chunks = image_chunks(bundle.image_paths)
        for chunk in chunks:
            popup = self._get_or_open_popup(page)
            popup.locator(IMAGE_UPLOAD_INPUT_SELECTOR).set_input_files(
                [str(path) for path in chunk]
            )
            deadline = time.monotonic() + self._verify_timeout_ms / 1000
            while time.monotonic() < deadline and not popup.is_closed():
                popup.wait_for_timeout(self._poll_interval_ms)
            if not popup.is_closed():
                raise TimeoutError("이미지 업로드 완료 후 팝업 닫힘을 확인하지 못했습니다.")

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
        if total != expected_rows:
            failures.append(f"요청 {expected_rows}개 / 화면 총 {total!r}개")
        if collected != expected_rows:
            failures.append(f"요청 {expected_rows}개 / 검수 행 {collected}개")
        return failures

    def _wait_for_empty_queue(self, page: Any) -> bool:
        deadline = time.monotonic() + self._verify_timeout_ms / 1000
        while time.monotonic() < deadline:
            if self._queue_is_empty(page):
                return True
            page.wait_for_timeout(self._poll_interval_ms)
        return False

    @staticmethod
    def _failed_outcome(detail: str, *, reconcile: bool, forensic: Any = None) -> PublishOutcome:
        if reconcile:
            return PublishOutcome.quarantine_reconcile(
                error_detail=detail,
                forensic_bundle=forensic,
                channel_payload={"channel": ChannelCode.BUNJANG.value},
            )
        return PublishOutcome(
            succeeded=False,
            verified=False,
            listing_status=ListingStatus.DRAFT,
            error_detail=detail,
            forensic_bundle=forensic,
            channel_payload={"channel": ChannelCode.BUNJANG.value},
        )

    def publish(self, request: PublishRequest, *, dry_run: bool = False) -> PublishOutcome:
        return self.publish_batch((request,), dry_run=dry_run)[0]

    def publish_batch(
        self,
        requests: Sequence[PublishRequest],
        *,
        dry_run: bool = False,
    ) -> tuple[PublishOutcome, ...]:
        """Prepare one official multi-product batch and submit only after full row verification."""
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
        bundle = stage_upload_bundle(
            requests,
            output_root=self._output_root,
            media_by_sku=self._media_by_sku,
            template_path=self._template_path,
        )
        submitted = False
        try:
            with self.transport.acquire_session("bunjang_publish"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                if not self._is_upload_url(page.url):
                    page.goto(DEFAULT_BUNJANG_URL)
                if not self._has_heading(page, MASS_UPLOAD_HEADING):
                    raise RuntimeError("상품 일괄등록 화면을 확인하지 못했습니다.")
                submit_phase = {"value": False}
                if hasattr(page, "on"):

                    def handle_dialog(dialog: Any) -> None:
                        if submit_phase["value"]:
                            dialog.accept()
                        else:
                            dialog.dismiss()

                    page.on("dialog", handle_dialog)
                total = self._queue_total(page)
                rows = self._row_count(page)
                if total != 0 or rows != 0:
                    raise RuntimeError(
                        f"기존 등록 대기 행이 남아 있어 차단했습니다 (총={total!r}, 행={rows})."
                    )
                page.locator(EXCEL_UPLOAD_INPUT_SELECTOR).set_input_files(str(bundle.excel_path))
                deadline = time.monotonic() + self._verify_timeout_ms / 1000
                while time.monotonic() < deadline:
                    if self._queue_total(page) == len(requests) and self._row_count(page) > 0:
                        break
                    page.wait_for_timeout(self._poll_interval_ms)
                else:
                    raise TimeoutError("엑셀 업로드 후 대기 행 수를 확인하지 못했습니다.")
                self._upload_images(page, bundle)
                failures = self._inspect_grid(page, len(requests))
                if failures:
                    raise RuntimeError("등록 검수 실패: " + " / ".join(failures[:10]))
                preview_path = bundle.root / "prepare-preview.png"
                page.screenshot(path=str(preview_path), full_page=True)
                if dry_run:
                    return tuple(
                        PublishOutcome(
                            succeeded=False,
                            verified=True,
                            listing_status=ListingStatus.DRAFT,
                            channel_payload={
                                "dry_run": True,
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
                submitted = True
                submit_phase["value"] = True
                submit_button.click()
                if not self._wait_for_empty_queue(page):
                    raise TimeoutError("제출 후 대기 행 0개를 확인하지 못했습니다.")
                published_at = kst_now_iso()
                return tuple(
                    PublishOutcome(
                        succeeded=True,
                        verified=True,
                        listing_status=ListingStatus.ACTIVE,
                        published_at=published_at,
                        channel_payload={
                            "batch_id": bundle.batch_id,
                            "excel_path": str(bundle.excel_path),
                            "preview_path": str(preview_path),
                        },
                    )
                    for _ in requests
                )
        except Exception as exc:
            try:
                forensic = self.transport.capture_forensics("bunjang_publish_failed")
            except Exception:
                forensic = None
            outcome = self._failed_outcome(
                str(exc),
                reconcile=submitted,
                forensic=forensic,
            )
            return tuple(outcome for _ in requests)

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        _ = listing, new_price_krw
        return MutationOutcome.quarantine_reconcile(
            error_detail="번개장터 가격 변경 DOM 계약이 검증되지 않아 변경하지 않았습니다."
        )

    def sync_sold(self, active_listings: Sequence[ChannelListing] = ()) -> tuple[SoldSignal, ...]:
        _ = active_listings
        raise RuntimeError(
            "번개장터 판매완료 DOM 계약이 검증되지 않아 판매 신호를 추측하지 않았습니다."
        )

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        _ = reason
        return MutationOutcome.quarantine_reconcile(
            error_detail="번개장터 상품 수정/삭제 DOM 계약이 검증되지 않아 변경하지 않았습니다.",
            remote_listing_id=listing.remote_listing_id,
        )


__all__ = [
    "BunjangAdapter",
    "CDP_FILE_TRANSFER_MAX_BYTES",
    "IMAGE_BATCH_LIMIT",
    "IMAGE_BATCH_MAX_BYTES",
    "image_chunks",
]

"""Compatibility facade for the Bunjang adapter and its feature mixins."""

# The star import intentionally preserves the original adapter module's exports.
# ruff: noqa: F405
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from nnos.transports.base import TransportHealth
from nnos.transports.web_cdp import WebCDPTransport

from .bulk_upload import BulkUploadMixin, image_chunks  # noqa: F401
from .instant_upload import InstantUploadMixin
from .proshop_common import *  # noqa: F403
from .proshop_common import (
    DEFAULT_BUNJANG_URL,
    IMAGE_UPLOAD_TIMEOUT_MS,
    IMPORT_TIMEOUT_MS,
    MASS_UPLOAD_HEADING,
    QUEUE_EMPTY_TIMEOUT_MS,
    ChannelCode,
    PublishRequest,
    TransportKind,
    UploadBundle,
    default_app_root,
    stage_upload_bundle,
)
from .proshop_edit import ProshopEditMixin
from .proshop_state import ProshopStateMixin
from .proshop_sync import ProshopSyncMixin


class BunjangAdapter(
    BulkUploadMixin,
    InstantUploadMixin,
    ProshopEditMixin,
    ProshopStateMixin,
    ProshopSyncMixin,
):
    """Bunjang adapter facade with the legacy public methods and imports."""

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

    @property
    def last_sync_sold_stats(self) -> dict[str, int]:
        """Return row/page counts from the most recent complete sold scan."""
        return dict(self._last_sync_sold_stats)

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
    'BunjangAdapter',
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
    'image_chunks',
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

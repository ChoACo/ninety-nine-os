"""Selectors and visible labels verified against captured Bunjang seller DOM snapshots."""

from __future__ import annotations

BULK_UPLOAD_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"
BULK_UPLOAD_QUEUE_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload"
# Backwards-compatible name used by channel routing and existing integrations.
DEFAULT_BUNJANG_URL = BULK_UPLOAD_URL
BUNJANG_MANAGE_URL = "https://seller.bunjang.co.kr/proshop/feature/products"
BUNJANG_ORDERING_URL = "https://seller.bunjang.co.kr/proshop/feature/ordering"
BUNJANG_INSTANT_UPLOAD_URL = "https://m.bunjang.co.kr/products/new"
BUNJANG_ROLE_URLS: dict[str, str] = {
    "sync": BUNJANG_ORDERING_URL,
    "bulk": BULK_UPLOAD_QUEUE_URL,
    "manage": BUNJANG_MANAGE_URL,
    "instant": BUNJANG_INSTANT_UPLOAD_URL,
}
BUNJANG_ORDERING_API_ORIGIN = "https://api.bunjang.co.kr"
BUNJANG_ORDERING_API_PATH = "/api/order/v1/proshop/sales-orders"
BUNJANG_ORDERING_API_SORT = "orderDoneDate,desc"
BUNJANG_ORDERING_AUTH_HEADER = "x-bun-auth-token"
BUNJANG_ORDERING_EMPTY_LABEL = "데이터가 존재하지 않습니다"
BUNJANG_ORDERING_SOLD_STATUSES = frozenset(
    {"결제완료", "배송준비", "배송중", "배송완료", "거래완료"}
)
# Live authenticated popup currently omits the query string when opened from the
# bulk page; matching the observed route also accepts older query-bearing URLs.
IMAGE_UPLOAD_POPUP_MARKER = "image-upload"
PROSHOP_BULK_NAV_SELECTOR = 'nav a[href="/proshop/feature/mass-upload"]'
GRID_ROWS_SELECTOR = '.ht_master table.htCore tbody tr[role="row"]'
GRID_STATUS_CELL_SELECTOR = 'td[role="gridcell"][aria-colindex="2"]'
GRID_IMAGE_CELL_SELECTOR = 'td[role="gridcell"][aria-colindex="4"]'
GRID_TITLE_CELL_SELECTOR = 'td[role="gridcell"][aria-colindex="5"]'
NEXT_PAGE_SELECTOR = "button.css-o20oxp"
EXCEL_UPLOAD_INPUT_SELECTOR = 'label:has-text("엑셀 업로드") input[type="file"][accept=".xlsx"]'
IMAGE_UPLOAD_INPUT_SELECTOR = 'label:has-text("사진추가") input[type="file"][multiple]'
MASS_UPLOAD_HEADING = "상품 일괄등록"
IMAGE_UPLOAD_HEADING = "이미지 통합 업로드"
IMAGE_UPLOAD_COMPLETE_LABEL = "업로드가 완료되었습니다"
IMAGE_UPLOAD_CLOSE_LABEL = "닫기"
EXCEL_UPLOAD_LABEL = "엑셀 업로드"
IMAGE_UPLOAD_LABEL = "이미지 통합 업로드"
ADD_PHOTOS_LABEL = "사진추가"
SUBMIT_LABEL = "전체 상품 등록"
POSSIBLE_LABEL = "가능"
IMPOSSIBLE_LABEL = "불가능"
MANAGE_TABLE_SELECTOR = "table"
MANAGE_PRODUCT_TABLE_SELECTOR = 'table:has(thead th[role="columnheader"])'
MANAGE_HEADERS_SELECTOR = 'table thead th[role="columnheader"]'
MANAGE_ROWS_SELECTOR = 'table tbody tr[role="row"]'
MANAGE_CELLS_SELECTOR = 'td[role="cell"]'
MANAGE_ROW_CHECKBOX_SELECTOR = 'input[type="checkbox"][title="Toggle Row Selected"]'
MANAGE_ROW_CHECKBOX_LABEL_SELECTOR = (
    'label:has(input[type="checkbox"][title="Toggle Row Selected"])'
)
MANAGE_PRODUCT_ID_BUTTON_SELECTOR = 'td[role="cell"]:nth-child(2) button'
PROSHOP_TITLE_SEARCH_INPUT_SELECTOR = 'input#name[placeholder="상품명을 입력하세요."]'
MANAGE_NAME_INPUT_SELECTOR = 'input[name="name"]'
MANAGE_PRICE_INPUT_SELECTOR = 'input[name="price"]'
EDIT_MODE_LABEL = "편집모드"
EDIT_MODE_EXIT_LABEL = "편집모드 나가기"
SAVE_SELECTED_LABEL = "선택한 상품 저장하기"
HIDE_PRODUCT_LABEL = "상품숨김"
SOLD_STATUS_LABEL = "판매완료"
HIDDEN_STATUS_OPTIONS_SELECTOR = '#hidden-status [role="option"]'
HIDDEN_STATUS_FILTER_SELECTOR = "#hidden-status"
PROSHOP_ALL_DATE_RANGE_SELECTOR = (
    '[role="listbox"]:has(button[value="YEAR"]) button[value="ALL"]'
)
HIDDEN_STATUS_LABEL = "숨김"
UNHIDDEN_STATUS_LABEL = "숨김해제"
VISIBLE_PRODUCT_HIDE_BUTTON_LABEL = "상품숨김"
ALL_HIDDEN_STATUS_LABEL = "전체"
DELETE_PRODUCT_SELECTOR = 'button[value="PRODUCT_DELETE"]'
BULK_HIDE_PRODUCT_SELECTOR = 'button[type="button"][value="PRODUCT_HIDDEN"]:not(tr button)'
BULK_DELETE_PRODUCT_SELECTOR = 'button[type="button"][value="PRODUCT_DELETE"]:not(tr button)'

# Selectors below are captured from the authenticated PC Proshop edit-mode DOM.
PROSHOP_DESCRIPTION_MODAL_HEADING = "상품 설명 수정"
PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR = 'textarea[name="description"]'
PROSHOP_DESCRIPTION_DONE_LABEL = "수정 완료하기"
PROSHOP_IMAGE_MODAL_HEADING = "상품 이미지 수정"
PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR = 'button[aria-label="이미지 삭제"]'
PROSHOP_IMAGE_FILE_INPUT_SELECTOR = (
    'input[type="file"][multiple][accept="image/jpeg,image/png,image/gif"]'
)
PROSHOP_IMAGE_DONE_LABEL = "업로드 완료하기"
PROSHOP_TAG_BUTTON_SELECTOR = 'button[type="button"]'
PROSHOP_TAG_INPUT_SELECTOR = (
    'input[type="text"][name="keyword"][placeholder="태그입력"][maxlength="9"]'
)
# Live DOM uses the site's ``area-label`` typo; keep ``aria-label`` for older captures.
PROSHOP_MODAL_CLOSE_SELECTOR = (
    'button[area-label="닫기"], button[aria-label="닫기"]'
)
PROSHOP_SIZE_MODAL_HEADING = "상세 정보 입력"
PROSHOP_SIZE_EDIT_LABEL = "수정"
PROSHOP_SIZE_EMPTY_LABEL = "입력"
PROSHOP_SIZE_UNSUPPORTED_NOTICE = "이 카테고리는 입력할 상세 정보가 없어요."
PROSHOP_SIZE_TRIGGER_SELECTOR = '#option-modal-form button.select-trigger-button'
PROSHOP_SIZE_LISTBOX_SELECTOR = '#option-modal-form [role="listbox"]'
PROSHOP_SIZE_OPTIONS_SELECTOR = '#option-modal-form [role="listbox"] label.checkbox'
PROSHOP_SIZE_PICK_DONE_LABEL = "선택 완료"
PROSHOP_SIZE_DONE_LABEL = "수정 완료"
PROSHOP_SAVE_DONE_LABEL = "저장완료"
PROSHOP_HIDDEN_ACTION_COLUMN_LABEL = "상품숨김"
# PATCH payload path observed from the authenticated Proshop Save Complete flow.
PROSHOP_BULK_SAVE_API_PATH = "/api/pms/v2/products-bulk"
# API paths and confirmation label observed in the live authenticated Proshop session.
PROSHOP_PRODUCTS_API_PATH = "/api/pms/v2/my-products"
PROSHOP_HIDDEN_STATE_API_PATH = "/api/pms/v2/products-bulk"
PROSHOP_HIDE_CONFIRM_LABEL = "숨기기"
PROSHOP_DELETE_API_METHOD = "DELETE"
PROSHOP_DELETE_API_PATH = "/api/pms/v3/products"
PROSHOP_DELETE_CONFIRM_LABEL = "확인"
PROSHOP_DELETE_BACKDROP_SELECTOR = ".css-yw0vti"
PROSHOP_TITLE_SEARCH_MAX_ITEMS = 15

__all__ = [
    "ADD_PHOTOS_LABEL",
    "BUNJANG_INSTANT_UPLOAD_URL",
    "BUNJANG_MANAGE_URL",
    "BUNJANG_ORDERING_URL",
    "BUNJANG_ROLE_URLS",
    "BUNJANG_ORDERING_API_ORIGIN",
    "BUNJANG_ORDERING_API_PATH",
    "BUNJANG_ORDERING_API_SORT",
    "BUNJANG_ORDERING_AUTH_HEADER",
    "BUNJANG_ORDERING_EMPTY_LABEL",
    "BUNJANG_ORDERING_SOLD_STATUSES",
    "BULK_UPLOAD_URL",
    "BULK_UPLOAD_QUEUE_URL",
    "DEFAULT_BUNJANG_URL",
    "EDIT_MODE_EXIT_LABEL",
    "EDIT_MODE_LABEL",
    "EXCEL_UPLOAD_INPUT_SELECTOR",
    "EXCEL_UPLOAD_LABEL",
    "GRID_IMAGE_CELL_SELECTOR",
    "GRID_ROWS_SELECTOR",
    "GRID_STATUS_CELL_SELECTOR",
    "GRID_TITLE_CELL_SELECTOR",
    "IMAGE_UPLOAD_HEADING",
    "IMAGE_UPLOAD_COMPLETE_LABEL",
    "IMAGE_UPLOAD_CLOSE_LABEL",
    "IMAGE_UPLOAD_INPUT_SELECTOR",
    "IMAGE_UPLOAD_LABEL",
    "IMAGE_UPLOAD_POPUP_MARKER",
    "IMPOSSIBLE_LABEL",
    "HIDE_PRODUCT_LABEL",
    "HIDDEN_STATUS_OPTIONS_SELECTOR",
    "HIDDEN_STATUS_FILTER_SELECTOR",
    "PROSHOP_ALL_DATE_RANGE_SELECTOR",
    "HIDDEN_STATUS_LABEL",
    "VISIBLE_PRODUCT_HIDE_BUTTON_LABEL",
    "UNHIDDEN_STATUS_LABEL",
    "ALL_HIDDEN_STATUS_LABEL",
    "DELETE_PRODUCT_SELECTOR",
    "BULK_HIDE_PRODUCT_SELECTOR",
    "BULK_DELETE_PRODUCT_SELECTOR",
    "PROSHOP_DESCRIPTION_MODAL_HEADING",
    "PROSHOP_DESCRIPTION_TEXTAREA_SELECTOR",
    "PROSHOP_DESCRIPTION_DONE_LABEL",
    "PROSHOP_IMAGE_MODAL_HEADING",
    "PROSHOP_IMAGE_DELETE_BUTTON_SELECTOR",
    "PROSHOP_IMAGE_FILE_INPUT_SELECTOR",
    "PROSHOP_IMAGE_DONE_LABEL",
    "PROSHOP_TAG_BUTTON_SELECTOR",
    "PROSHOP_TAG_INPUT_SELECTOR",
    "PROSHOP_MODAL_CLOSE_SELECTOR",
    "PROSHOP_SIZE_DONE_LABEL",
    "PROSHOP_SIZE_EDIT_LABEL",
    "PROSHOP_SIZE_EMPTY_LABEL",
    "PROSHOP_SIZE_LISTBOX_SELECTOR",
    "PROSHOP_SIZE_MODAL_HEADING",
    "PROSHOP_SIZE_OPTIONS_SELECTOR",
    "PROSHOP_SIZE_PICK_DONE_LABEL",
    "PROSHOP_SIZE_TRIGGER_SELECTOR",
    "PROSHOP_SIZE_UNSUPPORTED_NOTICE",
    "PROSHOP_SAVE_DONE_LABEL",
    "PROSHOP_TITLE_SEARCH_INPUT_SELECTOR",
    "PROSHOP_HIDDEN_ACTION_COLUMN_LABEL",
    "PROSHOP_BULK_SAVE_API_PATH",
    "PROSHOP_PRODUCTS_API_PATH",
    "PROSHOP_HIDDEN_STATE_API_PATH",
    "PROSHOP_HIDE_CONFIRM_LABEL",
    "PROSHOP_DELETE_API_METHOD",
    "PROSHOP_DELETE_API_PATH",
    "PROSHOP_DELETE_CONFIRM_LABEL",
    "PROSHOP_DELETE_BACKDROP_SELECTOR",
    "PROSHOP_TITLE_SEARCH_MAX_ITEMS",
    "MANAGE_CELLS_SELECTOR",
    "MANAGE_HEADERS_SELECTOR",
    "MANAGE_PRODUCT_TABLE_SELECTOR",
    "MANAGE_NAME_INPUT_SELECTOR",
    "MANAGE_PRICE_INPUT_SELECTOR",
    "MANAGE_PRODUCT_ID_BUTTON_SELECTOR",
    "MANAGE_ROW_CHECKBOX_SELECTOR",
    "MANAGE_ROW_CHECKBOX_LABEL_SELECTOR",
    "MANAGE_ROWS_SELECTOR",
    "MANAGE_TABLE_SELECTOR",
    "MASS_UPLOAD_HEADING",
    "NEXT_PAGE_SELECTOR",
    "POSSIBLE_LABEL",
    "PROSHOP_BULK_NAV_SELECTOR",
    "SUBMIT_LABEL",
    "SAVE_SELECTED_LABEL",
    "SOLD_STATUS_LABEL",
]

"""Selectors and visible labels verified against captured Bunjang seller DOM snapshots."""

from __future__ import annotations

BULK_UPLOAD_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"
# Backwards-compatible name used by channel routing and existing integrations.
DEFAULT_BUNJANG_URL = BULK_UPLOAD_URL
BUNJANG_MANAGE_URL = "https://seller.bunjang.co.kr/proshop/feature/products"
BUNJANG_PRODUCT_EDIT_URL_TEMPLATE = "https://m.bunjang.co.kr/products/{pid}/edit"
IMAGE_UPLOAD_POPUP_MARKER = "image-upload?from=after-excel"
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
EXCEL_UPLOAD_LABEL = "엑셀 업로드"
IMAGE_UPLOAD_LABEL = "이미지 통합 업로드"
ADD_PHOTOS_LABEL = "사진추가"
SUBMIT_LABEL = "전체 상품 등록"
POSSIBLE_LABEL = "가능"
IMPOSSIBLE_LABEL = "불가능"
MANAGE_TABLE_SELECTOR = "table"
MANAGE_HEADERS_SELECTOR = 'table thead th[role="columnheader"]'
MANAGE_ROWS_SELECTOR = 'table tbody tr[role="row"]'
MANAGE_CELLS_SELECTOR = 'td[role="cell"]'
MANAGE_ROW_CHECKBOX_SELECTOR = 'input[type="checkbox"][title="Toggle Row Selected"]'
MANAGE_PRODUCT_ID_BUTTON_SELECTOR = 'td[role="cell"]:nth-child(2) button'
MANAGE_NAME_INPUT_SELECTOR = 'input[name="name"]'
MANAGE_PRICE_INPUT_SELECTOR = 'input[name="price"]'
EDIT_MODE_LABEL = "편집모드"
EDIT_MODE_EXIT_LABEL = "편집모드 나가기"
SAVE_SELECTED_LABEL = "선택한 상품 저장하기"
HIDE_PRODUCT_LABEL = "상품숨김"
SOLD_STATUS_LABEL = "판매완료"
HIDDEN_STATUS_OPTIONS_SELECTOR = '#hidden-status [role="option"]'
HIDDEN_STATUS_LABEL = "숨김"
UNHIDDEN_STATUS_LABEL = "숨김해제"
ALL_HIDDEN_STATUS_LABEL = "전체"
UNHIDE_PRODUCT_SELECTOR = 'button[value="PRODUCT_UNHIDDEN"]'
DELETE_PRODUCT_SELECTOR = 'button[value="PRODUCT_DELETE"]'
EDIT_MEDIA_DELETE_SELECTOR = 'button[aria-label="미디어 삭제"]'
EDIT_MEDIA_INPUT_SELECTOR = (
    'input#media-input[type="file"][multiple][accept="image/jpeg, image/png"]'
)
EDIT_MEDIA_ITEMS_SELECTOR = 'div[role="button"][aria-roledescription="sortable"] img[alt="media"]'
EDIT_TITLE_INPUT_SELECTOR = 'input[name="common.name"]'
EDIT_PRICE_INPUT_SELECTOR = 'input[placeholder="가격을 입력해 주세요"]'
EDIT_DESCRIPTION_INPUT_SELECTOR = "textarea"
EDIT_TAG_INPUT_SELECTOR = 'input[placeholder="태그를 입력해 주세요 (최대 5개)"]'
EDIT_TAG_DELETE_SELECTOR = 'button[class*="_cancelButton_"][aria-label$=" 삭제"]'
EDIT_SAVE_LABEL = "수정하기"

__all__ = [
    "ADD_PHOTOS_LABEL",
    "BUNJANG_MANAGE_URL",
    "BUNJANG_PRODUCT_EDIT_URL_TEMPLATE",
    "BULK_UPLOAD_URL",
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
    "IMAGE_UPLOAD_INPUT_SELECTOR",
    "IMAGE_UPLOAD_LABEL",
    "IMAGE_UPLOAD_POPUP_MARKER",
    "IMPOSSIBLE_LABEL",
    "HIDE_PRODUCT_LABEL",
    "HIDDEN_STATUS_OPTIONS_SELECTOR",
    "HIDDEN_STATUS_LABEL",
    "UNHIDDEN_STATUS_LABEL",
    "ALL_HIDDEN_STATUS_LABEL",
    "UNHIDE_PRODUCT_SELECTOR",
    "DELETE_PRODUCT_SELECTOR",
    "EDIT_MEDIA_DELETE_SELECTOR",
    "EDIT_MEDIA_INPUT_SELECTOR",
    "EDIT_MEDIA_ITEMS_SELECTOR",
    "EDIT_TITLE_INPUT_SELECTOR",
    "EDIT_PRICE_INPUT_SELECTOR",
    "EDIT_DESCRIPTION_INPUT_SELECTOR",
    "EDIT_TAG_INPUT_SELECTOR",
    "EDIT_TAG_DELETE_SELECTOR",
    "EDIT_SAVE_LABEL",
    "MANAGE_CELLS_SELECTOR",
    "MANAGE_HEADERS_SELECTOR",
    "MANAGE_NAME_INPUT_SELECTOR",
    "MANAGE_PRICE_INPUT_SELECTOR",
    "MANAGE_PRODUCT_ID_BUTTON_SELECTOR",
    "MANAGE_ROW_CHECKBOX_SELECTOR",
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

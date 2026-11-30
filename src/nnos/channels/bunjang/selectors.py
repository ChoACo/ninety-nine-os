"""Selectors and visible labels verified against captured Bunjang seller DOM snapshots."""

from __future__ import annotations

DEFAULT_BUNJANG_URL = "https://seller.bunjang.co.kr/proshop/feature/mass-upload/upload"
IMAGE_UPLOAD_POPUP_MARKER = "image-upload?from=after-excel"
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

__all__ = [
    "ADD_PHOTOS_LABEL",
    "DEFAULT_BUNJANG_URL",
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
    "MASS_UPLOAD_HEADING",
    "NEXT_PAGE_SELECTOR",
    "POSSIBLE_LABEL",
    "SUBMIT_LABEL",
]

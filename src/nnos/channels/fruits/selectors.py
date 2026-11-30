"""Captured FruitsFamily upload form selectors."""

from __future__ import annotations

DEFAULT_FRUITS_URL = "https://fruitsfamily.com/upload"

IMAGE_UPLOAD_SELECTOR = "#image-upload"
TITLE_SELECTOR = "#title"
DESCRIPTION_SELECTOR = "#description"
PRICE_SELECTOR = "#price"
GENDER_OPTION_SELECTOR = "label.ProductDetailInfo-radioWrap"
OPTION_SELECTOR = "label.common-option"
COLOR_OPTION_SELECTOR = "label.ProductColorInfo-item"
SUBMIT_SELECTOR = "button.UploadHeader-upload-button"
ERROR_SELECTOR = "p.error-message"
IMAGE_DROPZONE_SELECTOR = ".ImageUpload-dropzone"
BRAND_INPUT_SELECTOR = ".ProductBrandInfo-searchContainer input.form-input"
SHIPPING_FEE_SELECTOR = 'input[name="shipping_fee"]'
ISLAND_SHIPPING_FEE_SELECTOR = 'input[name="shipping_fee_island"]'
BRAND_ID_SELECTOR = 'input[name="brand_id"]'

__all__ = [
    "BRAND_ID_SELECTOR",
    "BRAND_INPUT_SELECTOR",
    "COLOR_OPTION_SELECTOR",
    "DEFAULT_FRUITS_URL",
    "DESCRIPTION_SELECTOR",
    "ERROR_SELECTOR",
    "GENDER_OPTION_SELECTOR",
    "IMAGE_DROPZONE_SELECTOR",
    "IMAGE_UPLOAD_SELECTOR",
    "ISLAND_SHIPPING_FEE_SELECTOR",
    "OPTION_SELECTOR",
    "PRICE_SELECTOR",
    "SHIPPING_FEE_SELECTOR",
    "SUBMIT_SELECTOR",
    "TITLE_SELECTOR",
]

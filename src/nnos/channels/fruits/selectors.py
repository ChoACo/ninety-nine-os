"""Captured FruitsFamily upload form selectors."""

from __future__ import annotations

DEFAULT_FRUITS_URL = "https://fruitsfamily.com/upload"
FRUITS_BASE_URL = "https://fruitsfamily.com"
FRUITS_MANAGE_URL = "https://fruitsfamily.com/my?sort=NEW"
FRUITS_MANAGE_CARDS_SELECTOR = ".ProductsListItem"
FRUITS_SOLD_BADGE_SELECTOR = ".ProductsListItem-sold-badge"
FRUITS_PRODUCT_LINK_SELECTOR = "a.ProductPreview[href]"
FRUITS_PRODUCT_PRICE_SELECTOR = ".ProductsListItem-price"
FRUITS_PRODUCT_TITLE_SELECTOR = ".ProductsListItem-title"
FRUITS_EDIT_SUBMIT_LABEL = "수정"
FRUITS_EDIT_SUBMIT_SELECTOR = "button.UploadHeader-upload-button[type='submit']"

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
BRAND_NAME_SELECTOR = 'input[name="brand"]'
BRAND_SUGGESTION_SECTIONS_SELECTOR = ".SuggestionList-section"
BRAND_SUGGESTION_HEADING_SELECTOR = ".label"
BRAND_SUGGESTION_OPTION_SELECTOR = "label.common-option"
BRAND_SUGGESTION_LABEL_SELECTOR = ".common-label"

__all__ = [
    "BRAND_ID_SELECTOR",
    "BRAND_INPUT_SELECTOR",
    "BRAND_NAME_SELECTOR",
    "BRAND_SUGGESTION_HEADING_SELECTOR",
    "BRAND_SUGGESTION_LABEL_SELECTOR",
    "BRAND_SUGGESTION_OPTION_SELECTOR",
    "BRAND_SUGGESTION_SECTIONS_SELECTOR",
    "COLOR_OPTION_SELECTOR",
    "DEFAULT_FRUITS_URL",
    "FRUITS_BASE_URL",
    "FRUITS_EDIT_SUBMIT_LABEL",
    "FRUITS_EDIT_SUBMIT_SELECTOR",
    "FRUITS_MANAGE_CARDS_SELECTOR",
    "FRUITS_MANAGE_URL",
    "FRUITS_PRODUCT_LINK_SELECTOR",
    "FRUITS_PRODUCT_PRICE_SELECTOR",
    "FRUITS_PRODUCT_TITLE_SELECTOR",
    "FRUITS_SOLD_BADGE_SELECTOR",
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

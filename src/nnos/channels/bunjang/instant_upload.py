"""Single-item instant upload mixin for Bunjang (https://m.bunjang.co.kr/products/new)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from nnos.channels.base import PublishOutcome, PublishRequest
from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ListingStatus

from .proshop_common import ProshopCommonMixin
from .selectors import (
    BUNJANG_INSTANT_UPLOAD_URL,
    BUNJANG_MANAGE_URL,
    BUNJANG_ROLE_URLS,
)

INSTANT_IMAGE_LIMIT = 12
INSTANT_TITLE_MAX_LEN = 40
INSTANT_TAG_MAX_COUNT = 5
INSTANT_TAG_MAX_LEN = 9
_PRODUCT_ID_RE = re.compile(r"/products/(\d{6,})(?:[/?#]|$)")

_CONDITION_MAP: dict[str, str] = {
    "새상품": "새 상품(미사용)",
    "새 상품": "새 상품(미사용)",
    "미사용": "새 상품(미사용)",
    "NEW": "새 상품(미사용)",
    "사용감 없음": "사용감 없음",
    "사용감없음": "사용감 없음",
    "LIKE_NEW": "사용감 없음",
    "사용감 적음": "사용감 적음",
    "사용감적음": "사용감 적음",
    "GOOD": "사용감 적음",
    "사용감 많음": "사용감 많음",
    "사용감많음": "사용감 많음",
    "FAIR": "사용감 많음",
    "고장": "고장/파손 상품",
    "파손": "고장/파손 상품",
    "POOR": "고장/파손 상품",
}


class InstantUploadMixin(ProshopCommonMixin):
    """Direct single-item instant publisher targeting https://m.bunjang.co.kr/products/new."""

    @staticmethod
    def _extract_pid_from_url(url: str) -> str | None:
        match = _PRODUCT_ID_RE.search(str(url or ""))
        return match.group(1) if match else None

    @staticmethod
    def _map_instant_condition(condition: str | None) -> str:
        raw = str(condition or "").strip()
        if not raw:
            return "사용감 적음"
        upper = raw.upper()
        for key, label in _CONDITION_MAP.items():
            if key in raw or key == upper:
                return label
        return "사용감 적음"

    @staticmethod
    def _normalize_instant_tags(raw_tags: Any) -> list[str]:
        if isinstance(raw_tags, str):
            tokens = re.split(r"[,\n#]+", raw_tags)
        elif isinstance(raw_tags, (list, tuple, set)):
            tokens = [str(item) for item in raw_tags]
        else:
            tokens = []
        cleaned: list[str] = []
        seen: set[str] = set()
        for token in tokens:
            tag = re.sub(r"\s+", "", str(token or "").strip().lstrip("#"))
            if not tag:
                continue
            tag = tag[:INSTANT_TAG_MAX_LEN]
            folded = tag.casefold()
            if folded in seen:
                continue
            seen.add(folded)
            cleaned.append(tag)
            if len(cleaned) >= INSTANT_TAG_MAX_COUNT:
                break
        return cleaned

    @staticmethod
    def _category_tokens(category: str, gender: str) -> list[str]:
        tokens: list[str] = []
        g = str(gender or "").strip()
        if any(tok in g for tok in ("여", "FEMALE", "WOMAN", "WOMEN")):
            tokens.append("여성의류")
        elif any(tok in g for tok in ("남", "MALE", "MAN", "MEN")):
            tokens.append("남성의류")
        for part in re.split(r"[>/|,]+", str(category or "")):
            clean = part.strip()
            if clean and clean not in tokens:
                tokens.append(clean)
        return tokens

    @staticmethod
    def _upload_instant_images(page: Any, image_paths: list[str]) -> int:
        if not image_paths:
            return 0
        file_input = page.locator('input[type="file"][accept*="image"], input[type="file"]').first
        file_input.set_input_files(image_paths[:INSTANT_IMAGE_LIMIT])
        wait_fn = getattr(page, "wait_for_timeout", None)
        if callable(wait_fn):
            wait_fn(min(2500, 300 + len(image_paths) * 150))
        return len(image_paths[:INSTANT_IMAGE_LIMIT])

    @staticmethod
    def _fill_instant_form(
        page: Any,
        *,
        title: str,
        price_krw: int,
        description: str,
        condition_label: str,
        tags: list[str],
        category_tokens: list[str],
        free_shipping: bool = False,
    ) -> dict[str, bool]:
        """Populate title, category, condition, price, description, and tags on /products/new."""
        js = """({
            title, price, description, conditionLabel, tags, categoryTokens, freeShipping
        }) => {
            const setInputVal = (el, val) => {
                if (!el) return false;
                const proto = el.tagName === 'TEXTAREA'
                    ? window.HTMLTextAreaElement.prototype
                    : window.HTMLInputElement.prototype;
                const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
                if (setter) setter.call(el, String(val));
                else el.value = String(val);
                el.dispatchEvent(new Event('input', { bubbles: true }));
                el.dispatchEvent(new Event('change', { bubbles: true }));
                return true;
            };
            const res = {
                title: false, price: false, description: false,
                condition: false, category: false, shipping: false, tags: false
            };

            const titleEl = document.querySelector(
                'input[placeholder*="상품명"], input[name="name"], input[maxlength="40"]'
            );
            res.title = setInputVal(titleEl, title);

            const priceEl = document.querySelector(
                'input[placeholder*="가격"], input[name="price"], input[inputmode="numeric"]'
            );
            res.price = setInputVal(priceEl, price);

            const descEl = document.querySelector(
                'textarea[placeholder*="상품 설명"], textarea[placeholder*="내용"], textarea'
            );
            res.description = setInputVal(descEl, description);

            const clickByText = (textList) => {
                const els = Array.from(document.querySelectorAll('button, label, li, span'));
                for (const target of textList) {
                    const hit = els.find(el => (el.innerText || '').trim() === target);
                    if (hit) {
                        hit.click();
                        return true;
                    }
                }
                return false;
            };

            res.condition = clickByText([conditionLabel, '사용감 적음']);
            res.shipping = clickByText(
                freeShipping ? ['배송비 포함', '무료배송'] : ['배송비 별도']
            );

            const tagEl = document.querySelector(
                'input[placeholder*="태그"], input[name="keyword"]'
            );
            if (tagEl && Array.isArray(tags) && tags.length > 0) {
                for (const tag of tags) {
                    setInputVal(tagEl, tag);
                    tagEl.dispatchEvent(new KeyboardEvent('keydown', {
                        key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true
                    }));
                }
                res.tags = true;
            }
            return res;
        }"""
        evaluate = getattr(page, "evaluate", None)
        if not callable(evaluate):
            return {}
        result = evaluate(
            js,
            {
                "title": title[:INSTANT_TITLE_MAX_LEN],
                "price": int(price_krw),
                "description": description,
                "conditionLabel": condition_label,
                "tags": tags,
                "categoryTokens": category_tokens,
                "freeShipping": bool(free_shipping),
            },
        )
        out = dict(result) if isinstance(result, Mapping) else {}
        wait_fn = getattr(page, "wait_for_timeout", None)
        cat_clicked = False
        click_js = """(tok) => {
            const els = Array.from(document.querySelectorAll('button, label, li, span'));
            const hit = els.find(el => (el.innerText || '').trim() === tok);
            if (hit) { hit.click(); return true; }
            return false;
        }"""
        for tok in category_tokens:
            try:
                if evaluate(click_js, tok):
                    cat_clicked = True
                    if callable(wait_fn):
                        wait_fn(200)
            except Exception:
                continue
        out["category"] = cat_clicked
        return out

    def publish_instant(
        self,
        request: PublishRequest,
        *,
        submit: bool = True,
    ) -> PublishOutcome:
        """Publish a single SKU immediately on https://m.bunjang.co.kr/products/new."""
        sku = request.sku
        title = (request.title_override or sku.title or "").strip()[:INSTANT_TITLE_MAX_LEN]
        if not title:
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.FAILED,
                error_detail="상품명이 비어 있습니다.",
            )
        if request.price_krw <= 0:
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.FAILED,
                error_detail="등록 가격이 0원 이하입니다.",
            )
        image_paths = [str(Path(p)) for p in request.media_paths[:INSTANT_IMAGE_LIMIT]]
        if not image_paths:
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.FAILED,
                error_detail="등록할 상품 이미지가 없습니다.",
            )

        extra = request.extra_payload if isinstance(request.extra_payload, Mapping) else {}
        tags = self._normalize_instant_tags(extra.get("bunjang_tags") or extra.get("tags"))
        condition_label = self._map_instant_condition(
            str(extra.get("condition") or getattr(sku, "condition_grade", "") or "")
        )
        category_tokens = self._category_tokens(
            str(sku.category or ""),
            str(getattr(sku, "gender_target", "") or ""),
        )
        description = (request.body_override or sku.description or title).strip()
        free_shipping = bool(extra.get("free_shipping", False))

        self.transport.register_role_tabs(BUNJANG_ROLE_URLS)
        with self.transport.acquire_session("bunjang_instant_upload"):
            page = self.transport.acquire_role_page(
                "instant", BUNJANG_INSTANT_UPLOAD_URL, navigate=False
            )
            goto = getattr(page, "goto", None)
            if callable(goto):
                goto(BUNJANG_INSTANT_UPLOAD_URL)
            wait_fn = getattr(page, "wait_for_timeout", None)
            if callable(wait_fn):
                wait_fn(500)

            current_url = str(getattr(page, "url", "") or "")
            if "login" in current_url.casefold():
                return PublishOutcome(
                    succeeded=False,
                    verified=False,
                    listing_status=ListingStatus.FAILED,
                    error_detail="번개장터 로그인이 필요합니다. 로그인 후 다시 시도하세요.",
                )

            uploaded_count = self._upload_instant_images(page, image_paths)
            filled = self._fill_instant_form(
                page,
                title=title,
                price_krw=request.price_krw,
                description=description,
                condition_label=condition_label,
                tags=tags,
                category_tokens=category_tokens,
                free_shipping=free_shipping,
            )

            if not submit:
                return PublishOutcome(
                    succeeded=True,
                    verified=True,
                    listing_status=ListingStatus.DRAFT,
                    channel_payload={
                        "instant_upload": True,
                        "dry_run": True,
                        "uploaded_images": uploaded_count,
                        "filled": filled,
                    },
                )

            submit_btn = page.locator(
                'button:has-text("등록하기"), button[type="submit"]'
            ).last
            submit_btn.click()

            pid: str | None = None
            for _ in range(15):
                pid = self._extract_pid_from_url(str(getattr(page, "url", "") or ""))
                if pid:
                    break
                if callable(wait_fn):
                    wait_fn(400)

            if not pid:
                manage_page = self.transport.acquire_role_page(
                    "manage", BUNJANG_MANAGE_URL, navigate=True
                )
                recent_rows = (
                    self._managed_product_rows(
                        manage_page,
                        wait_for_rows=False,
                        max_rows=20,
                        lookback_days=2,
                    )
                    or []
                )
                norm_title = " ".join(title.split()).casefold()
                for remote_id, row_title, row_price in recent_rows:
                    if (
                        " ".join(row_title.split()).casefold() == norm_title
                        and row_price == request.price_krw
                    ):
                        pid = remote_id
                        break
                if not pid:
                    for remote_id, row_title, _row_price in recent_rows:
                        if " ".join(row_title.split()).casefold() == norm_title:
                            pid = remote_id
                            break

            if not pid:
                return PublishOutcome(
                    succeeded=False,
                    verified=False,
                    reconcile_required=True,
                    listing_status=ListingStatus.FAILED,
                    error_detail="단건 등록 제출 후 상품번호(PID)를 확인하지 못했습니다.",
                )

            return PublishOutcome(
                succeeded=True,
                verified=True,
                listing_status=ListingStatus.ACTIVE,
                remote_listing_id=pid,
                remote_url=f"https://m.bunjang.co.kr/products/{pid}",
                published_at=kst_now_iso(),
                channel_payload={
                    "instant_upload": True,
                    "bunjang_queue_status": "PUBLISHED",
                    "uploaded_images": uploaded_count,
                },
            )


__all__ = [
    "INSTANT_IMAGE_LIMIT",
    "INSTANT_TAG_MAX_COUNT",
    "INSTANT_TAG_MAX_LEN",
    "INSTANT_TITLE_MAX_LEN",
    "InstantUploadMixin",
]

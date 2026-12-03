"""Fail-closed FruitsFamily upload adapter over an injectable WebCDP page."""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import parse_qs, urljoin, urlsplit

from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.fruits.mapper import map_sku_to_fruits
from nnos.channels.fruits.selectors import (
    BRAND_ID_SELECTOR,
    BRAND_INPUT_SELECTOR,
    BRAND_NAME_SELECTOR,
    BRAND_SUGGESTION_HEADING_SELECTOR,
    BRAND_SUGGESTION_LABEL_SELECTOR,
    BRAND_SUGGESTION_OPTION_SELECTOR,
    BRAND_SUGGESTION_SECTIONS_SELECTOR,
    COLOR_OPTION_SELECTOR,
    DEFAULT_FRUITS_URL,
    DESCRIPTION_SELECTOR,
    ERROR_SELECTOR,
    FRUITS_BASE_URL,
    FRUITS_EDIT_SUBMIT_LABEL,
    FRUITS_EDIT_SUBMIT_SELECTOR,
    FRUITS_MANAGE_CARDS_SELECTOR,
    FRUITS_MANAGE_URL,
    FRUITS_PRODUCT_LINK_SELECTOR,
    FRUITS_PRODUCT_PRICE_SELECTOR,
    FRUITS_PRODUCT_TITLE_SELECTOR,
    FRUITS_SOLD_BADGE_SELECTOR,
    GENDER_OPTION_SELECTOR,
    IMAGE_DROPZONE_SELECTOR,
    IMAGE_UPLOAD_SELECTOR,
    ISLAND_SHIPPING_FEE_SELECTOR,
    OPTION_SELECTOR,
    PRICE_SELECTOR,
    SHIPPING_FEE_SELECTOR,
    SUBMIT_SELECTOR,
    TITLE_SELECTOR,
)
from nnos.config.paths import default_app_root
from nnos.domain.entities import ChannelListing
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.web_cdp import CdpPageHandle, WebCDPTransport


@runtime_checkable
class FruitsPageProtocol(Protocol):
    """Minimal Playwright-like page API injected by tests or the WebCDP connector."""

    @property
    def url(self) -> str: ...

    def goto(self, url: str) -> Any: ...

    def locator(self, selector: str) -> Any: ...

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> Any: ...

    def get_by_text(self, text: str, *, exact: bool = False) -> Any: ...

    def wait_for_function(
        self,
        expression: str,
        arg: Any = None,
        *,
        timeout: float = 30_000,
    ) -> Any: ...

    def screenshot(self, *, path: str, **kwargs: Any) -> Any: ...


class FruitsAdapter(ChannelAdapter[WebCDPTransport]):
    """FruitsFamily publisher; ambiguous post-submit outcomes are never retried."""

    def __init__(
        self,
        *,
        transport: WebCDPTransport,
        account_id: str = "default",
        preview_root: str | Path | None = None,
        page_resolver: Callable[[CdpPageHandle], FruitsPageProtocol] | None = None,
    ) -> None:
        super().__init__(
            channel_code=ChannelCode.FRUITS,
            account_id=account_id,
            transport=transport,
        )
        self._preview_root = (
            Path(preview_root)
            if preview_root is not None
            else default_app_root() / "fruits" / "previews"
        )
        self._page_resolver = page_resolver

    def _acquire_page(self) -> FruitsPageProtocol:
        handle = self.transport.acquire_primary_page()
        page: Any
        if self._page_resolver is not None:
            page = self._page_resolver(handle)
        else:
            raw_page: Any = getattr(handle, "raw_page", None)
            page = raw_page if raw_page is not None else handle
        if not isinstance(page, FruitsPageProtocol):
            raise TypeError("CDP page does not provide the injectable Fruits page contract.")
        return page

    @staticmethod
    def _fill(page: FruitsPageProtocol, selector: str, value: object) -> None:
        text = str(value)
        locator = page.locator(selector)
        locator.wait_for(state="visible", timeout=8000)
        locator.fill(text, timeout=8000)
        if locator.input_value(timeout=8000) != text:
            raise RuntimeError(f"입력값 검증 실패: {selector}")

    @staticmethod
    def _click_option(
        page: FruitsPageProtocol,
        name: str,
        value: str | bool,
        *,
        label_selector: str = OPTION_SELECTOR,
    ) -> None:
        """Scroll a custom label to center, click only if needed, then verify checked state."""
        if isinstance(value, bool):
            expected_value = "true" if value else "false"
            input_selector = f'input[name="{name}"][value="{expected_value}"]'
            target_input = f'input[name="{name}"][value="{expected_value}"]'
        else:
            quoted = json.dumps(value, ensure_ascii=False)
            input_selector = f'input[name="{name}"][value={quoted}]'
            target_input = input_selector
        label = f"{label_selector}:has({target_input})"
        option = page.locator(input_selector)
        option.wait_for(state="attached", timeout=8000)
        label_locator = page.locator(label)
        label_locator.wait_for(state="visible", timeout=8000)
        label_locator.evaluate("el => el.scrollIntoView({block: 'center'})")

        if bool(option.is_checked(timeout=8000)):
            return
        errors: list[Exception] = []
        for kwargs in ({"timeout": 8000}, {"timeout": 8000, "force": True}):
            try:
                label_locator.click(**kwargs)
            except Exception as exc:
                errors.append(exc)
            try:
                if bool(option.is_checked(timeout=8000)):
                    return
            except Exception as exc:
                errors.append(exc)
        try:
            label_locator.evaluate("el => el.click()")
        except Exception as exc:
            errors.append(exc)
        if bool(option.is_checked(timeout=8000)):
            return
        detail = f": {errors[-1]}" if errors else ""
        raise RuntimeError(f"{name} 옵션 선택 확인 실패 ({value!r}){detail}")

    @staticmethod
    def _form_errors(page: FruitsPageProtocol) -> list[str]:
        messages: list[str] = []
        nodes = page.locator(ERROR_SELECTOR)
        for index in range(nodes.count()):
            text = nodes.nth(index).inner_text().strip()
            if text:
                messages.append(text)
        return messages

    @staticmethod
    def _pick_brand(page: FruitsPageProtocol, values: dict[str, Any]) -> bool:
        query = str(values["brand_search_query"]).strip()
        if not query:
            return True
        search = page.locator(BRAND_INPUT_SELECTOR)
        search.wait_for(state="visible", timeout=8000)
        selected_brand = page.locator(BRAND_NAME_SELECTOR)
        brand_id = page.locator(BRAND_ID_SELECTOR)
        candidates = [
            str(candidate).strip()
            for candidate in values.get("brand_candidates", (query,))
            if str(candidate).strip()
        ]
        if query not in candidates:
            candidates.insert(0, query)
        # The captured form exposes recommendations inside the measured
        # "브랜드 추천" section only. Try English/Korean aliases independently;
        # never click arbitrary text elsewhere in the page.
        for candidate in dict.fromkeys(candidates):
            search.fill(candidate, timeout=8000)
            matches: list[Any] = []
            sections = page.locator(BRAND_SUGGESTION_SECTIONS_SELECTOR)
            for index in range(sections.count()):
                section = sections.nth(index)
                heading = section.locator(BRAND_SUGGESTION_HEADING_SELECTOR)
                if heading.count() != 1 or heading.inner_text().strip() != "브랜드 추천":
                    continue
                options = section.locator(BRAND_SUGGESTION_OPTION_SELECTOR)
                for option_index in range(options.count()):
                    option = options.nth(option_index)
                    label = option.locator(BRAND_SUGGESTION_LABEL_SELECTOR)
                    if (
                        label.count() == 1
                        and label.inner_text().strip().casefold() == candidate.casefold()
                    ):
                        matches.append(option)
            if len(matches) != 1 or not matches[0].is_visible():
                continue
            matches[0].click(timeout=8000)
            selected_value = (
                selected_brand.input_value(timeout=8000).strip()
                if selected_brand.count() == 1
                else ""
            )
            brand_value = (
                brand_id.input_value(timeout=8000).strip()
                if brand_id.count() == 1
                else ""
            )
            if brand_value and selected_value.casefold() == candidate.casefold():
                return True
            if brand_value and selected_value.casefold() in {
                alias.casefold() for alias in candidates
            }:
                return True
        return False

    def _fill_form(self, page: FruitsPageProtocol, values: dict[str, Any]) -> bool:
        """Fill fields in the tested operational order; return whether brand was verified."""
        page.locator(IMAGE_UPLOAD_SELECTOR).set_input_files(values["photos"])
        page.locator(IMAGE_DROPZONE_SELECTOR).wait_for(state="visible", timeout=8000)
        page.wait_for_function(
            "() => { const el = document.querySelector('.ImageUpload-dropzone'); "
            "return !!el && el.getAttribute('aria-busy') !== 'true'; }",
            timeout=90_000,
        )

        self._fill(page, TITLE_SELECTOR, values["title"])
        self._fill(page, DESCRIPTION_SELECTOR, values["description"])
        self._click_option(
            page,
            "gender",
            values["gender"],
            label_selector=GENDER_OPTION_SELECTOR,
        )
        self._click_option(page, "category", values["category"])
        self._click_option(page, "subCategory", values["subcategory"])
        self._click_option(page, "size", values["size"])
        self._click_option(page, "condition", values["condition"])
        self._click_option(
            page,
            "color_id",
            str(values["color_id"]),
            label_selector=COLOR_OPTION_SELECTOR,
        )

        self._fill(page, SHIPPING_FEE_SELECTOR, values["shipping_fee"])
        self._fill(page, ISLAND_SHIPPING_FEE_SELECTOR, values["shipping_fee_island"])
        self._fill(page, PRICE_SELECTOR, values["price"])
        self._click_option(page, "fee_assigned", values["fee_assigned"])
        self._click_option(page, "isNegotiable", values["is_negotiable"])
        return self._pick_brand(page, values)

    def _forensics(self, label: str) -> Any:
        try:
            return self.transport.capture_forensics(label)
        except Exception:
            return None

    def publish(self, request: PublishRequest) -> PublishOutcome:
        if request.channel_code != self.channel_code or request.account_id != self.account_id:
            raise ValueError("PublishRequest 채널/계정이 FruitsAdapter와 일치하지 않습니다.")
        dry_run = request.extra_payload.get("dry_run", True) is True
        values = map_sku_to_fruits(
            request.sku,
            photos=tuple(str(path) for path in request.media_paths),
            price_krw=request.price_krw,
            title_override=request.title_override,
            body_override=request.body_override,
            attributes=request.extra_payload,
        )
        if values["review_required"]:
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.DRAFT,
                error_detail="; ".join(values["review_reasons"]),
                channel_payload={"review_reasons": values["review_reasons"]},
            )

        submitted = False
        try:
            with self.transport.acquire_session("fruits_publish"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                if page.url.rstrip("/") != DEFAULT_FRUITS_URL.rstrip("/"):
                    page.goto(DEFAULT_FRUITS_URL)
                brand_selected = self._fill_form(page, values)
                errors = self._form_errors(page)
                if errors:
                    raise RuntimeError("폼 입력 오류: " + " / ".join(errors))
                if not brand_selected and not dry_run:
                    raise RuntimeError("브랜드 검색 결과/브랜드 ID 검증에 실패했습니다.")

                self._preview_root.mkdir(parents=True, exist_ok=True)
                preview_path = self._preview_root / f"fruits-preview-{request.sku.sku_id}.png"
                if dry_run:
                    # The upload button must remain untouched for preview-only requests.
                    page.screenshot(path=str(preview_path), full_page=True)
                    return PublishOutcome(
                        succeeded=False,
                        verified=False,
                        listing_status=ListingStatus.DRAFT,
                        channel_payload={
                            "dry_run": True,
                            "preview_screenshot": str(preview_path),
                            "brand_selected": brand_selected,
                        },
                    )

                previous_url = page.url
                submitted = True  # A click exception may still mean the browser sent it.
                page.locator(SUBMIT_SELECTOR).click(timeout=8000)
                page.wait_for_function(
                    "url => location.href !== url",
                    previous_url,
                    timeout=30_000,
                )
                remote_url = page.url
                remote_id = self._product_id_from_href(remote_url)
                if remote_id is None:
                    raise RuntimeError(
                        "제출 후 후루츠패밀리 상품 상세 URL/상품 ID를 확인하지 못했습니다."
                    )
                return PublishOutcome.verified_active(
                    remote_listing_id=remote_id,
                    remote_url=remote_url,
                    channel_payload={"dry_run": False},
                )
        except Exception as exc:
            if submitted:
                bundle = self._forensics("fruits_submit_unverified")
                return PublishOutcome.quarantine_reconcile(
                    error_detail=(
                        f"제출 후 완료를 검증하지 못했습니다. 자동 재시도하지 않습니다: {exc}"
                    ),
                    forensic_bundle=bundle,
                    channel_payload={"dry_run": False, "submission_attempted": True},
                )
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.DRAFT,
                error_detail=str(exc),
                forensic_bundle=self._forensics("fruits_publish_pre_submit_failure"),
                channel_payload={"dry_run": dry_run, "submission_attempted": False},
            )

    def health_check(self) -> TransportHealth:
        base = self.transport.check_transport()
        if not base.connected:
            return base
        try:
            with self.transport.acquire_session("fruits_health_check"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                if page.url.rstrip("/") != DEFAULT_FRUITS_URL.rstrip("/"):
                    page.goto(DEFAULT_FRUITS_URL)
                ready = all(
                    page.locator(selector).count() > 0
                    for selector in (
                        IMAGE_UPLOAD_SELECTOR,
                        TITLE_SELECTOR,
                        DESCRIPTION_SELECTOR,
                        PRICE_SELECTOR,
                        SUBMIT_SELECTOR,
                    )
                )
                return TransportHealth(
                    kind=TransportKind.WEB_CDP,
                    transport_id=self.transport.transport_id,
                    connected=True,
                    target_ready=ready,
                    endpoint=base.endpoint,
                    detail="후루츠패밀리 상품 등록 폼 확인"
                    if ready
                    else "후루츠패밀리 등록 폼 셀렉터를 확인하지 못했습니다.",
                    metadata={**base.metadata, "account_id": self.account_id},
                )
        except Exception as exc:
            return TransportHealth(
                kind=TransportKind.WEB_CDP,
                transport_id=self.transport.transport_id,
                connected=True,
                target_ready=False,
                endpoint=base.endpoint,
                detail=f"후루츠패밀리 화면 확인 실패: {exc}",
                metadata={**base.metadata, "account_id": self.account_id},
            )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        if (
            isinstance(new_price_krw, bool)
            or not isinstance(new_price_krw, int)
            or new_price_krw < 0
        ):
            raise ValueError("new_price_krw must be a non-negative integer KRW amount")
        product_id = self._product_id(listing.remote_listing_id, listing.remote_url)
        if product_id is None:
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=listing.remote_listing_id,
                error_detail="후루츠패밀리 상품 ID를 확인할 수 없어 가격을 변경하지 않았습니다.",
                metadata={"requested_price_krw": new_price_krw},
            )
        edit_url = f"{FRUITS_BASE_URL}/product/{product_id}/edit"
        attempted = False
        try:
            with self.transport.acquire_session("fruits_update_price"):
                self.transport.ensure_single_tab()
                page = self._acquire_page()
                page.goto(edit_url)
                if page.url.rstrip("/") != edit_url:
                    raise RuntimeError("후루츠패밀리 상품 편집 URL을 확인하지 못했습니다.")
                price = page.locator(PRICE_SELECTOR)
                if price.count() != 1:
                    raise RuntimeError("상품 편집 화면에서 #price를 정확히 하나 찾지 못했습니다.")
                price.wait_for(state="visible", timeout=8000)
                price.fill(str(new_price_krw), timeout=8000)
                if price.input_value(timeout=8000) != str(new_price_krw):
                    raise RuntimeError("후루츠패밀리 가격 입력값 검증에 실패했습니다.")
                submit = page.locator(FRUITS_EDIT_SUBMIT_SELECTOR)
                if submit.count() != 1 or submit.inner_text().strip() != FRUITS_EDIT_SUBMIT_LABEL:
                    raise RuntimeError("상품 편집 상단의 수정 버튼을 확인하지 못했습니다.")
                attempted = True
                submit.click(timeout=8000)
                page.wait_for_function(
                    "() => document.readyState === 'complete'",
                    timeout=30_000,
                )

                # Re-open the measured edit URL so verification reads the value
                # rendered by the server rather than the locally filled input.
                page.goto(edit_url)
                if page.url.rstrip("/") != edit_url:
                    raise RuntimeError("저장 후 상품 편집 화면을 다시 열지 못했습니다.")
                saved_price = page.locator(PRICE_SELECTOR)
                if saved_price.count() != 1:
                    raise RuntimeError("저장 후 #price 입력란을 확인하지 못했습니다.")
                if self._parse_krw(saved_price.input_value(timeout=8000)) != new_price_krw:
                    raise RuntimeError("저장 후 서버에서 읽은 가격이 요청값과 다릅니다.")
                return MutationOutcome.verified_ok(
                    remote_listing_id=product_id,
                    updated_price_krw=new_price_krw,
                    detail="후루츠패밀리 수정 버튼 저장 후 편집 화면 가격 반영을 확인했습니다.",
                    metadata={"product_id": product_id, "edit_url": edit_url},
                )
        except Exception as exc:
            return MutationOutcome.quarantine_reconcile(
                remote_listing_id=listing.remote_listing_id,
                error_detail=(
                    f"후루츠패밀리 가격 수정 {'후' if attempted else '전'} 검증 실패: {exc}"
                ),
                forensic_bundle=self._forensics("fruits_update_price_failed"),
                metadata={"product_id": product_id, "requested_price_krw": new_price_krw},
            )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        if not active_listings:
            return ()
        with self.transport.acquire_session("fruits_sync_sold"):
            self.transport.ensure_single_tab()
            page = self._acquire_page()
            page.goto(FRUITS_MANAGE_URL)
            manage_url = urlsplit(page.url)
            manage_query = parse_qs(manage_url.query)
            if (
                manage_url.scheme != "https"
                or manage_url.netloc.casefold() != "fruitsfamily.com"
                or manage_url.path != "/my"
                or manage_query.get("sort") != ["NEW"]
            ):
                raise RuntimeError("후루츠패밀리 판매자 상품 목록 URL을 확인하지 못했습니다.")
            by_remote_id = {
                item.remote_listing_id: item for item in active_listings if item.remote_listing_id
            }
            signals: list[SoldSignal] = []
            seen: set[str] = set()
            can_scroll = callable(getattr(page, "evaluate", None))
            stable_rounds = 0
            previous_card_count = -1
            for _round in range(40):
                cards = page.locator(FRUITS_MANAGE_CARDS_SELECTOR)
                card_count = cards.count()
                before_seen = len(seen)
                for index in range(card_count):
                    card = cards.nth(index)
                    badge = card.locator(FRUITS_SOLD_BADGE_SELECTOR)
                    if badge.count() == 0:
                        continue
                    if badge.count() != 1 or badge.inner_text().strip() != "SOLD":
                        continue
                    links = card.locator(FRUITS_PRODUCT_LINK_SELECTOR)
                    prices = card.locator(FRUITS_PRODUCT_PRICE_SELECTOR)
                    if links.count() != 1 or prices.count() != 1:
                        raise RuntimeError("SOLD 카드의 상품 링크/가격 DOM을 확인하지 못했습니다.")
                    href = links.get_attribute("href")
                    product_id = self._product_id_from_href(str(href or ""))
                    if product_id is None:
                        raise RuntimeError(f"SOLD 카드 상품 ID를 읽지 못했습니다: {href!r}")
                    if product_id in seen:
                        continue
                    seen.add(product_id)
                    price_text = prices.inner_text().strip()
                    title_locator = card.locator(FRUITS_PRODUCT_TITLE_SELECTOR)
                    title = title_locator.inner_text().strip() if title_locator.count() == 1 else ""
                    matched = by_remote_id.get(product_id)
                    remote_url = urljoin(FRUITS_BASE_URL, str(href))
                    signals.append(
                        SoldSignal(
                            channel_code=self.channel_code,
                            account_id=self.account_id,
                            remote_listing_id=product_id,
                            final_sold_price_krw=self._parse_krw(price_text),
                            sku_id=matched.sku_id if matched else None,
                            remote_url=(
                                matched.remote_url or remote_url if matched else remote_url
                            ),
                            raw_metadata={
                                "title": title,
                                "badge": "SOLD",
                                "price_text": price_text,
                            },
                        )
                    )
                if not can_scroll:
                    break
                evaluate = getattr(page, "evaluate", None)
                if not callable(evaluate):
                    break
                scroll_height = evaluate(
                    "() => { window.scrollTo(0, document.body.scrollHeight); "
                    "return document.body.scrollHeight; }"
                )
                wait_for_timeout = getattr(page, "wait_for_timeout", None)
                if callable(wait_for_timeout):
                    wait_for_timeout(350)
                next_card_count = page.locator(FRUITS_MANAGE_CARDS_SELECTOR).count()
                if len(seen) == before_seen and next_card_count == previous_card_count:
                    stable_rounds += 1
                else:
                    stable_rounds = 0
                previous_card_count = next_card_count
                if stable_rounds >= 3 or not scroll_height:
                    break
            return tuple(signals)

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        return MutationOutcome(
            succeeded=False,
            verified=False,
            reconcile_required=True,
            remote_listing_id=listing.remote_listing_id,
            detail="후루츠패밀리 삭제는 모바일 앱 전용 — 예외 승인함에서 처리",
            metadata={"reason": reason, "transport": "MobileADBTransport"},
        )

    @staticmethod
    def _parse_krw(value: str) -> int:
        digits = re.sub(r"\D", "", value)
        if not digits:
            raise ValueError(f"가격을 정수 원화로 읽지 못했습니다: {value!r}")
        return int(digits)

    @staticmethod
    def _product_id_from_href(href: str) -> str | None:
        resolved = urlsplit(urljoin(FRUITS_BASE_URL, href))
        expected = urlsplit(FRUITS_BASE_URL)
        if (
            resolved.scheme != expected.scheme
            or resolved.netloc.casefold() != expected.netloc.casefold()
        ):
            return None
        path = resolved.path
        match = re.fullmatch(r"/product/([A-Za-z0-9_-]+)(?:/[^/]*)?", path)
        return match.group(1) if match else None

    @classmethod
    def _product_id(cls, remote_id: str | None, remote_url: str | None) -> str | None:
        if remote_url:
            from_url = cls._product_id_from_href(remote_url)
            if from_url is not None:
                return from_url
        if remote_id and re.fullmatch(r"[A-Za-z0-9_-]+", remote_id):
            return remote_id
        return None


__all__ = ["FruitsAdapter", "FruitsPageProtocol"]

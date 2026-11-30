"""Fail-closed FruitsFamily upload adapter over an injectable WebCDP page."""

from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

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
    COLOR_OPTION_SELECTOR,
    DEFAULT_FRUITS_URL,
    DESCRIPTION_SELECTOR,
    ERROR_SELECTOR,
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
        search.fill(query, timeout=8000)
        option = page.get_by_role("option", name=query, exact=True)
        if option.count() == 1 and option.is_visible():
            option.click(timeout=8000)
        else:
            exact = page.get_by_text(query, exact=True)
            if exact.count() != 1 or not exact.is_visible():
                return False
            exact.click(timeout=8000)
        brand_id = page.locator(BRAND_ID_SELECTOR)
        return bool(brand_id.input_value(timeout=8000).strip())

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
                remote_id = remote_url.rstrip("/").rsplit("/", 1)[-1] or request.sku.sku_id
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
                        "제출 후 완료를 검증하지 못했습니다. "
                        f"자동 재시도하지 않습니다: {exc}"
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
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail=(
                "후루츠패밀리 가격 수정 UI/서버 반영이 미검증되어 "
                "자동 변경하지 않았습니다."
            ),
            metadata={"requested_price_krw": new_price_krw},
        )

    def sync_sold(
        self,
        active_listings: Sequence[ChannelListing] = (),
    ) -> tuple[SoldSignal, ...]:
        _ = active_listings
        return ()

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail=(
                "후루츠패밀리 판매중지 UI/서버 반영이 미검증되어 "
                "자동 변경하지 않았습니다."
            ),
            metadata={"reason": reason},
        )


__all__ = ["FruitsAdapter", "FruitsPageProtocol"]

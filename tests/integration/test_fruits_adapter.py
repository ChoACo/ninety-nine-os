"""Deterministic FruitsFamily WebCDP adapter tests using the captured upload DOM."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from nnos.channels.base import PublishRequest
from nnos.channels.fruits import FruitsAdapter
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
    FRUITS_EDIT_SUBMIT_LABEL,
    FRUITS_EDIT_SUBMIT_SELECTOR,
    FRUITS_MANAGE_CARDS_SELECTOR,
    FRUITS_MANAGE_URL,
    FRUITS_PRODUCT_LINK_SELECTOR,
    FRUITS_PRODUCT_PRICE_SELECTOR,
    FRUITS_PRODUCT_TITLE_SELECTOR,
    FRUITS_SOLD_BADGE_SELECTOR,
    GENDER_OPTION_SELECTOR,
    IMAGE_UPLOAD_SELECTOR,
    ISLAND_SHIPPING_FEE_SELECTOR,
    OPTION_SELECTOR,
    PRICE_SELECTOR,
    SHIPPING_FEE_SELECTOR,
    SUBMIT_SELECTOR,
    TITLE_SELECTOR,
)
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.transports.base import ForensicBundle, TransportHealth, TransportKind


class FakeLocator:
    def __init__(self, page: FakePage, selector: str) -> None:
        self.page = page
        self.selector = selector

    def wait_for(self, *, state: str, timeout: int = 0) -> None:
        _ = state, timeout

    def fill(self, value: str, *, timeout: int = 0) -> None:
        _ = timeout
        self.page.events.append(f"fill:{self.selector}")
        self.page.values[self.selector] = value

    def input_value(self, *, timeout: int = 0) -> str:
        _ = timeout
        return self.page.values.get(self.selector, "")

    def set_input_files(self, paths: object) -> None:
        _ = paths
        self.page.events.append("photos")

    def count(self) -> int:
        return 0 if self.selector == ERROR_SELECTOR else 1

    def nth(self, index: int) -> FakeLocator:
        _ = index
        return self

    def inner_text(self) -> str:
        if self.selector == BRAND_SUGGESTION_HEADING_SELECTOR:
            return "브랜드 추천"
        if self.selector == BRAND_SUGGESTION_LABEL_SELECTOR:
            return "Nike"
        return ""

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self.page, selector)

    def evaluate(self, expression: str) -> None:
        _ = expression

    def is_checked(self, *, timeout: int = 0) -> bool:
        _ = timeout
        return self.selector in self.page.checked

    def click(self, **kwargs: Any) -> None:
        _ = kwargs
        if self.selector == SUBMIT_SELECTOR:
            self.page.submit_clicks += 1
            self.page.events.append("submit")
            if self.page.navigate_after_submit:
                self.page.current_url = "https://fruitsfamily.com/product/listing-1"
            return
        if ":has(" in self.selector:
            start = self.selector.index(":has(") + len(":has(")
            target = self.selector[start:-1]
            self.page.checked.add(target)
            self.page.events.append(f"click-option:{target}")
        if self.selector == "brand-option":
            self.page.events.append("brand")
            self.page.values['input[name="brand_id"]'] = "brand-acme"
        if self.selector == BRAND_SUGGESTION_OPTION_SELECTOR:
            self.page.events.append("brand")
            self.page.values[BRAND_ID_SELECTOR] = "brand-nike"
            self.page.values[BRAND_NAME_SELECTOR] = "Nike"

    def is_visible(self) -> bool:
        return True


class FakePage:
    def __init__(self, *, navigate_after_submit: bool = True) -> None:
        self.current_url = DEFAULT_FRUITS_URL
        self.navigate_after_submit = navigate_after_submit
        self.submit_clicks = 0
        self.events: list[str] = []
        self.values: dict[str, str] = {}
        self.checked: set[str] = set()

    @property
    def url(self) -> str:
        return self.current_url

    def goto(self, url: str) -> None:
        self.current_url = url

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> FakeLocator:
        _ = role, name, exact
        return FakeLocator(self, "brand-option")

    def get_by_text(self, text: str, *, exact: bool = False) -> FakeLocator:
        _ = text, exact
        return FakeLocator(self, "missing-brand-text")

    def wait_for_function(
        self,
        expression: str,
        arg: Any = None,
        *,
        timeout: float = 30_000,
    ) -> None:
        _ = arg, timeout
        if "location.href !== url" in expression and not self.navigate_after_submit:
            raise TimeoutError("navigation not observed")

    def screenshot(self, *, path: str, **kwargs: Any) -> None:
        _ = kwargs
        Path(path).write_bytes(b"fake-png")


class FakeWebTransport:
    kind = TransportKind.WEB_CDP
    transport_id = "web_cdp:fruits:default"

    def __init__(self, page: FakePage) -> None:
        self.page = page
        self.session_count = 0
        self.health = TransportHealth(
            kind=TransportKind.WEB_CDP,
            transport_id=self.transport_id,
            connected=True,
            target_ready=True,
            endpoint="http://127.0.0.1:9222",
        )

    @contextmanager
    def acquire_session(self, purpose: str) -> Any:
        _ = purpose
        self.session_count += 1
        yield None

    def ensure_single_tab(self) -> None:
        return None

    def acquire_primary_page(self) -> FakePage:
        return self.page

    def check_transport(self) -> TransportHealth:
        return self.health

    def capture_forensics(self, label: str) -> ForensicBundle:
        return ForensicBundle(
            transport_id=self.transport_id,
            kind=TransportKind.WEB_CDP,
            label=label,
            bundle_dir=Path("."),
            captured_at="test",
        )


def _request(photo: Path, *, dry_run: bool = True) -> PublishRequest:
    sku = Sku(
        sku_id="sku-fruits",
        sku_code="NN-FR-001",
        content_uid="b" * 64,
        state=SkuState.ANALYZED,
        title="네이비 후드티",
        brand="Nike",
        size="M",
        category="상의",
        gender_target=GenderTarget.MEN,
        color="네이비",
        condition_grade="사용감 적음",
        description="상태 양호",
        base_list_price_krw=24_000,
    )
    return PublishRequest(
        sku=sku,
        channel_code=ChannelCode.FRUITS,
        account_id="default",
        price_krw=24_000,
        media_paths=(photo,),
        idempotency_key="fruits:sku-fruits",
        extra_payload={"dry_run": dry_run},
    )


def test_fruits_selectors_match_captured_dom() -> None:
    fixture = Path("tests/fixtures/dom/fruits_upload_dom.html")
    soup = BeautifulSoup(fixture.read_text(encoding="utf-8"), "html.parser")
    for selector in (
        IMAGE_UPLOAD_SELECTOR,
        TITLE_SELECTOR,
        DESCRIPTION_SELECTOR,
        PRICE_SELECTOR,
        GENDER_OPTION_SELECTOR,
        OPTION_SELECTOR,
        COLOR_OPTION_SELECTOR,
        SUBMIT_SELECTOR,
        ERROR_SELECTOR,
    ):
        assert soup.select_one(selector) is not None, selector


def test_fruits_management_edit_and_brand_selectors_match_snapshots() -> None:
    dom_root = Path("tests/fixtures/dom")
    manage = BeautifulSoup(
        (dom_root / "fruits_manage_dom.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    edit = BeautifulSoup(
        (dom_root / "fruits_edit_dom.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    brand = BeautifulSoup(
        (dom_root / "fruits_brand_dropdown_dom.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    assert FRUITS_MANAGE_URL == "https://fruitsfamily.com/my?sort=NEW"
    assert manage.select(FRUITS_MANAGE_CARDS_SELECTOR)
    sold_cards = [
        card
        for card in manage.select(FRUITS_MANAGE_CARDS_SELECTOR)
        if card.select_one(FRUITS_SOLD_BADGE_SELECTOR) is not None
    ]
    assert sold_cards
    assert sold_cards[0].select_one(FRUITS_PRODUCT_LINK_SELECTOR) is not None
    assert sold_cards[0].select_one(FRUITS_PRODUCT_PRICE_SELECTOR) is not None
    assert sold_cards[0].select_one(FRUITS_PRODUCT_TITLE_SELECTOR) is not None
    assert edit.select_one(PRICE_SELECTOR) is not None
    assert edit.select_one(FRUITS_EDIT_SUBMIT_SELECTOR).get_text(strip=True) == (
        FRUITS_EDIT_SUBMIT_LABEL
    )
    assert brand.select_one(BRAND_INPUT_SELECTOR) is not None
    brand_sections = brand.select(BRAND_SUGGESTION_SECTIONS_SELECTOR)
    brand_suggestions = [
        section
        for section in brand_sections
        if section.select_one(BRAND_SUGGESTION_HEADING_SELECTOR).get_text(strip=True)
        == "브랜드 추천"
    ]
    assert len(brand_suggestions) == 1
    assert brand_suggestions[0].select(BRAND_SUGGESTION_OPTION_SELECTOR)
    assert brand.select_one(BRAND_ID_SELECTOR) is not None


class _SoupLocator:
    def __init__(self, page: _CapturedBrandPage, elements: list[Any]) -> None:
        self.page = page
        self.elements = elements

    def count(self) -> int:
        return len(self.elements)

    def nth(self, index: int) -> _SoupLocator:
        return _SoupLocator(self.page, [self.elements[index]])

    def locator(self, selector: str) -> _SoupLocator:
        return _SoupLocator(
            self.page,
            [element for parent in self.elements for element in parent.select(selector)],
        )

    def inner_text(self) -> str:
        return self.elements[0].get_text(" ", strip=True) if self.elements else ""

    def wait_for(self, *, state: str, timeout: int = 0) -> None:
        _ = state, timeout

    def fill(self, value: str, *, timeout: int = 0) -> None:
        _ = timeout
        self.page.filled_query = value
        if self.elements:
            self.elements[0]["value"] = value

    def input_value(self, *, timeout: int = 0) -> str:
        _ = timeout
        if not self.elements:
            return ""
        element = self.elements[0]
        name = element.get("name")
        if name == "brand":
            return self.page.selected_brand
        if name == "brand_id":
            return self.page.selected_brand_id
        return str(element.get("value", ""))

    def is_visible(self) -> bool:
        return bool(self.elements)

    def click(self, **kwargs: Any) -> None:
        _ = kwargs
        if not self.elements:
            return
        label = self.elements[0]
        name = label.select_one(BRAND_SUGGESTION_LABEL_SELECTOR)
        if name is not None:
            self.page.clicked_labels.append(name.get_text(strip=True))
            self.page.selected_brand = name.get_text(strip=True)
            self.page.selected_brand_id = f"brand-{self.page.selected_brand}"


class _CapturedBrandPage:
    def __init__(self, fixture: BeautifulSoup) -> None:
        self.soup = fixture
        self.filled_query = ""
        self.selected_brand = ""
        self.selected_brand_id = ""
        self.clicked_labels: list[str] = []

    def locator(self, selector: str) -> _SoupLocator:
        return _SoupLocator(self, list(self.soup.select(selector)))


def test_brand_autocomplete_uses_measured_brand_suggestion_not_arbitrary_text() -> None:
    page = _CapturedBrandPage(
        BeautifulSoup(
            Path("tests/fixtures/dom/fruits_brand_dropdown_dom.html").read_text(encoding="utf-8"),
            "html.parser",
        )
    )

    selected = FruitsAdapter._pick_brand(page, {"brand_search_query": "Nike"})  # type: ignore[arg-type]

    assert selected
    assert page.filled_query == "Nike"
    assert page.clicked_labels == ["Nike"]
    assert page.selected_brand_id == "brand-Nike"


def test_brand_autocomplete_retries_korean_candidate_after_english_miss() -> None:
    soup = BeautifulSoup(
        Path("tests/fixtures/dom/fruits_brand_dropdown_dom.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    label = soup.select_one(BRAND_SUGGESTION_LABEL_SELECTOR)
    assert label is not None
    label.string = "나이키"
    page = _CapturedBrandPage(soup)

    selected = FruitsAdapter._pick_brand(
        page,
        {
            "brand_search_query": "NIKE",
            "brand_candidates": ["NIKE", "나이키"],
        },
    )  # type: ignore[arg-type]

    assert selected
    assert page.filled_query == "나이키"
    assert page.clicked_labels == ["나이키"]
    assert page.selected_brand_id == "brand-나이키"


class _FruitsOperationLocator:
    def __init__(
        self,
        page: _FruitsOperationPage,
        selector: str,
        *,
        card_index: int | None = None,
        index: int = 0,
    ) -> None:
        self.page = page
        self.selector = selector
        self.card_index = card_index
        self.index = index

    def count(self) -> int:
        if self.selector == FRUITS_MANAGE_CARDS_SELECTOR:
            return len(self.page.cards)
        if self.card_index is not None:
            card = self.page.cards[self.card_index]
            if self.selector == FRUITS_SOLD_BADGE_SELECTOR:
                return int(card["sold"])
            if self.selector in {
                FRUITS_PRODUCT_LINK_SELECTOR,
                FRUITS_PRODUCT_PRICE_SELECTOR,
                FRUITS_PRODUCT_TITLE_SELECTOR,
            }:
                return 1
        if self.selector == PRICE_SELECTOR:
            return int(self.page.edit_page)
        if self.selector == FRUITS_EDIT_SUBMIT_SELECTOR:
            return int(self.page.edit_page)
        if self.selector == ERROR_SELECTOR:
            return 0
        return 0

    def nth(self, index: int) -> _FruitsOperationLocator:
        return _FruitsOperationLocator(
            self.page,
            self.selector,
            card_index=index if self.selector == FRUITS_MANAGE_CARDS_SELECTOR else self.card_index,
            index=index,
        )

    def locator(self, selector: str) -> _FruitsOperationLocator:
        return _FruitsOperationLocator(self.page, selector, card_index=self.card_index)

    def wait_for(self, *, state: str, timeout: int = 0) -> None:
        _ = state, timeout

    def inner_text(self) -> str:
        if self.card_index is not None:
            card = self.page.cards[self.card_index]
            if self.selector == FRUITS_SOLD_BADGE_SELECTOR:
                return "SOLD" if card["sold"] else ""
            if self.selector == FRUITS_PRODUCT_PRICE_SELECTOR:
                return str(card["price"])
            if self.selector == FRUITS_PRODUCT_TITLE_SELECTOR:
                return str(card["title"])
        if self.selector == FRUITS_EDIT_SUBMIT_SELECTOR:
            return FRUITS_EDIT_SUBMIT_LABEL
        return ""

    def get_attribute(self, name: str) -> str | None:
        if (
            self.card_index is not None
            and name == "href"
            and self.selector == FRUITS_PRODUCT_LINK_SELECTOR
        ):
            return str(self.page.cards[self.card_index]["href"])
        return None

    def input_value(self, *, timeout: int = 0) -> str:
        _ = timeout
        return self.page.current_price if self.selector == PRICE_SELECTOR else ""

    def fill(self, value: str, *, timeout: int = 0) -> None:
        _ = timeout
        if self.selector == PRICE_SELECTOR:
            self.page.current_price = value

    def click(self, **kwargs: Any) -> None:
        _ = kwargs
        if self.selector == FRUITS_EDIT_SUBMIT_SELECTOR:
            self.page.submit_clicks += 1
            self.page.server_price = self.page.current_price

    def is_visible(self) -> bool:
        return self.count() > 0


class _FruitsOperationPage:
    def __init__(self, manage_fixture: BeautifulSoup) -> None:
        self.url = DEFAULT_FRUITS_URL
        self.cards: list[dict[str, Any]] = []
        self.server_price = "24000"
        self.current_price = self.server_price
        self.edit_page = False
        self.submit_clicks = 0
        self.goto_history: list[str] = []
        self.manage_fixture = manage_fixture
        self.scroll_batches: list[list[dict[str, Any]]] = []
        self._load_cards()

    def _load_cards(self) -> None:
        self.cards = []
        for card in self.manage_fixture.select(FRUITS_MANAGE_CARDS_SELECTOR):
            link = card.select_one(FRUITS_PRODUCT_LINK_SELECTOR)
            price = card.select_one(FRUITS_PRODUCT_PRICE_SELECTOR)
            title = card.select_one(FRUITS_PRODUCT_TITLE_SELECTOR)
            if link is None or price is None:
                continue
            self.cards.append(
                {
                    "href": link.get("href"),
                    "price": price.get_text(" ", strip=True),
                    "title": title.get_text(" ", strip=True) if title else "",
                    "sold": card.select_one(FRUITS_SOLD_BADGE_SELECTOR) is not None,
                }
            )

    def goto(self, url: str) -> None:
        self.url = url
        self.goto_history.append(url)
        self.edit_page = "/edit" in url
        if self.edit_page:
            self.current_price = self.server_price

    def evaluate(self, expression: str) -> int:
        _ = expression
        if self.scroll_batches:
            self.cards.extend(self.scroll_batches.pop(0))
        return 100

    def wait_for_timeout(self, timeout: float) -> None:
        _ = timeout

    def locator(self, selector: str) -> _FruitsOperationLocator:
        return _FruitsOperationLocator(self, selector)

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> _FruitsOperationLocator:
        _ = role, name, exact
        return _FruitsOperationLocator(self, "")

    def get_by_text(self, text: str, *, exact: bool = False) -> _FruitsOperationLocator:
        _ = text, exact
        return _FruitsOperationLocator(self, "")

    def wait_for_function(
        self,
        expression: str,
        arg: Any = None,
        *,
        timeout: float = 30_000,
    ) -> None:
        _ = expression, arg, timeout

    def screenshot(self, *, path: str, **kwargs: Any) -> None:
        _ = path, kwargs


def _fruits_listing(remote_id: str, remote_url: str | None = None) -> ChannelListing:
    return ChannelListing(
        listing_id=f"fruits-{remote_id}",
        sku_id="sku-fruits-live",
        channel_code=ChannelCode.FRUITS,
        account_id="default",
        listed_price_krw=24_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id=remote_id,
        remote_url=remote_url,
    )


def _operation_page() -> _FruitsOperationPage:
    fixture = BeautifulSoup(
        Path("tests/fixtures/dom/fruits_manage_dom.html").read_text(encoding="utf-8"),
        "html.parser",
    )
    return _FruitsOperationPage(fixture)


def test_sync_sold_reads_sold_badges_links_and_prices_from_my_page() -> None:
    page = _operation_page()
    expected = [card for card in page.cards if card["sold"]]
    adapter = FruitsAdapter(transport=FakeWebTransport(page))  # type: ignore[arg-type]

    signals = adapter.sync_sold((_fruits_listing("tracked-live"),))

    assert page.goto_history == [FRUITS_MANAGE_URL]
    assert len(signals) == len(expected)
    first_id = str(expected[0]["href"]).split("/")[2]
    assert signals[0].remote_listing_id == first_id
    assert signals[0].final_sold_price_krw == int(
        str(expected[0]["price"]).replace(",", "").replace("원", "")
    )
    assert signals[0].raw_metadata["badge"] == "SOLD"
    assert signals[0].raw_metadata["title"] == expected[0]["title"]


def test_sync_sold_scrolls_until_lazy_loaded_cards_are_scanned() -> None:
    page = _operation_page()
    page.scroll_batches = [[
        {"href": "/product/lazy-sold", "price": "31,000원", "title": "Lazy sold", "sold": True}
    ]]
    adapter = FruitsAdapter(transport=FakeWebTransport(page))  # type: ignore[arg-type]

    signals = adapter.sync_sold((_fruits_listing("tracked-live"),))

    assert "lazy-sold" in {signal.remote_listing_id for signal in signals}


def test_sync_sold_empty_tracked_listings_returns_without_opening_browser() -> None:
    page = _operation_page()
    transport = FakeWebTransport(page)
    adapter = FruitsAdapter(transport=transport)  # type: ignore[arg-type]

    assert adapter.sync_sold() == ()
    assert transport.session_count == 0
    assert page.goto_history == []


def test_update_price_uses_product_edit_price_and_top_update_button() -> None:
    page = _operation_page()
    adapter = FruitsAdapter(transport=FakeWebTransport(page))  # type: ignore[arg-type]

    outcome = adapter.update_price(
        _fruits_listing("4th4d", "https://fruitsfamily.com/product/4th4d/product-title"),
        22_000,
    )

    assert outcome.succeeded and outcome.verified
    assert outcome.updated_price_krw == 22_000
    assert page.goto_history == [
        "https://fruitsfamily.com/product/4th4d/edit",
        "https://fruitsfamily.com/product/4th4d/edit",
    ]
    assert page.submit_clicks == 1
    assert page.server_price == "22000"


def test_delist_is_quarantined_for_mobile_only_deletion() -> None:
    page = _operation_page()
    adapter = FruitsAdapter(transport=FakeWebTransport(page))  # type: ignore[arg-type]

    outcome = adapter.delist(_fruits_listing("4th4d"), reason="다른 채널 판매완료")

    assert not outcome.succeeded
    assert not outcome.verified
    assert outcome.reconcile_required
    assert outcome.detail == "후루츠패밀리 삭제는 모바일 앱 전용 — 예외 승인함에서 처리"
    assert page.goto_history == []


def test_dry_run_fills_preview_without_clicking_submit(tmp_path: Path) -> None:
    photo = tmp_path / "front.jpg"
    photo.write_bytes(b"image")
    page = FakePage()
    adapter = FruitsAdapter(
        transport=FakeWebTransport(page),  # type: ignore[arg-type]
        preview_root=tmp_path / "previews",
    )

    result = adapter.publish(_request(photo))

    assert result.succeeded is False
    assert result.listing_status.value == "DRAFT"
    assert result.channel_payload["dry_run"] is True
    assert Path(result.channel_payload["preview_screenshot"]).is_file()
    assert page.submit_clicks == 0


def test_form_fill_order_places_price_and_color_before_brand(tmp_path: Path) -> None:
    photo = tmp_path / "front.jpg"
    photo.write_bytes(b"image")
    page = FakePage()
    adapter = FruitsAdapter(
        transport=FakeWebTransport(page),  # type: ignore[arg-type]
        preview_root=tmp_path / "previews",
    )

    adapter.publish(_request(photo))

    def option_index(name: str) -> int:
        return next(
            i
            for i, event in enumerate(page.events)
            if event.startswith("click-option:") and f'name="{name}"' in event
        )

    ordered_steps = [
        page.events.index("photos"),
        page.events.index(f"fill:{TITLE_SELECTOR}"),
        page.events.index(f"fill:{DESCRIPTION_SELECTOR}"),
        option_index("gender"),
        option_index("category"),
        option_index("subCategory"),
        option_index("size"),
        option_index("condition"),
        option_index("color_id"),
        page.events.index(f"fill:{SHIPPING_FEE_SELECTOR}"),
        page.events.index(f"fill:{ISLAND_SHIPPING_FEE_SELECTOR}"),
        page.events.index(f"fill:{PRICE_SELECTOR}"),
        option_index("fee_assigned"),
        option_index("isNegotiable"),
        page.events.index(f"fill:{BRAND_INPUT_SELECTOR}"),
    ]
    assert ordered_steps == sorted(ordered_steps)


def test_submit_verification_failure_is_quarantined_without_retry(tmp_path: Path) -> None:
    photo = tmp_path / "front.jpg"
    photo.write_bytes(b"image")
    page = FakePage(navigate_after_submit=False)
    adapter = FruitsAdapter(
        transport=FakeWebTransport(page),  # type: ignore[arg-type]
        preview_root=tmp_path / "previews",
    )

    result = adapter.publish(_request(photo, dry_run=False))

    assert result.reconcile_required is True
    assert result.listing_status.value == "RECONCILE_REQUIRED"
    assert page.submit_clicks == 1

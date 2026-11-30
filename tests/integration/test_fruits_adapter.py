"""Deterministic FruitsFamily WebCDP adapter tests using the captured upload DOM."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

from bs4 import BeautifulSoup

from nnos.channels.base import PublishRequest
from nnos.channels.fruits import FruitsAdapter
from nnos.channels.fruits.selectors import (
    COLOR_OPTION_SELECTOR,
    DEFAULT_FRUITS_URL,
    DESCRIPTION_SELECTOR,
    ERROR_SELECTOR,
    GENDER_OPTION_SELECTOR,
    IMAGE_UPLOAD_SELECTOR,
    ISLAND_SHIPPING_FEE_SELECTOR,
    OPTION_SELECTOR,
    PRICE_SELECTOR,
    SHIPPING_FEE_SELECTOR,
    SUBMIT_SELECTOR,
    TITLE_SELECTOR,
)
from nnos.domain.entities import Sku
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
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
        return ""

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
        brand="Acme",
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
        page.events.index("brand"),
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

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any, cast

from bs4 import BeautifulSoup

from nnos.bootstrap import NnosRuntime
from nnos.channels.base import MutationOutcome
from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.selectors import (
    BUNJANG_PRODUCT_EDIT_URL_TEMPLATE,
    EDIT_DESCRIPTION_INPUT_SELECTOR,
    EDIT_MEDIA_DELETE_SELECTOR,
    EDIT_MEDIA_INPUT_SELECTOR,
    EDIT_MEDIA_ITEMS_SELECTOR,
    EDIT_PRICE_INPUT_SELECTOR,
    EDIT_SAVE_LABEL,
    EDIT_TAG_DELETE_SELECTOR,
    EDIT_TAG_INPUT_SELECTOR,
    EDIT_TITLE_INPUT_SELECTOR,
)
from nnos.channels.registry import ChannelRegistry
from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.normalization import normalize_product_title
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

FIXTURE = Path(__file__).parents[1] / "fixtures" / "bunjang_product_edit_dom.html"


class _EditLocator:
    def __init__(self, page: _EditPage, selector: str, index: int | None = None) -> None:
        self.page = page
        self.selector = selector
        self.index = index

    def count(self) -> int:
        if self.selector == EDIT_TITLE_INPUT_SELECTOR:
            return 1
        if self.selector == EDIT_PRICE_INPUT_SELECTOR:
            return 1
        if self.selector == EDIT_DESCRIPTION_INPUT_SELECTOR:
            return 1
        if self.selector == EDIT_TAG_INPUT_SELECTOR:
            return 1
        if self.selector == EDIT_MEDIA_INPUT_SELECTOR:
            return 1
        if self.selector == EDIT_TAG_DELETE_SELECTOR:
            return len(self.page.tags)
        if self.selector == EDIT_MEDIA_DELETE_SELECTOR:
            return len(self.page.media)
        if self.selector == EDIT_MEDIA_ITEMS_SELECTOR:
            return len(self.page.media)
        if self.selector == "save":
            return 1
        return 0

    @property
    def first(self) -> _EditLocator:
        return _EditLocator(self.page, self.selector, 0)

    def input_value(self) -> str:
        return self.page.fields[self.selector]

    def evaluate_all(self, _expression: str) -> list[str]:
        if self.selector != EDIT_TAG_DELETE_SELECTOR:
            raise AssertionError("evaluate_all used on an unexpected selector")
        return list(self.page.tags)

    def fill(self, value: str) -> None:
        self.page.fields[self.selector] = value

    def press(self, key: str) -> None:
        if key == "Enter" and self.selector == EDIT_TAG_INPUT_SELECTOR:
            value = self.page.fields[self.selector].strip().lstrip("#")
            if value:
                self.page.tags.append(value)
                self.page.fields[self.selector] = ""

    def set_input_files(self, paths: Sequence[str]) -> None:
        if self.selector != EDIT_MEDIA_INPUT_SELECTOR:
            raise AssertionError("set_input_files used on an unexpected selector")
        self.page.media = list(paths)

    def click(self) -> None:
        if self.selector == EDIT_TAG_DELETE_SELECTOR:
            if self.page.tags:
                self.page.tags.pop(self.index or 0)
            return
        if self.selector == EDIT_MEDIA_DELETE_SELECTOR:
            if self.page.media:
                self.page.media.pop(self.index or 0)
            return
        if self.selector == "save":
            self.page.persisted = self.page.snapshot()
            self.page.save_clicks += 1
            return
        raise AssertionError(f"Unexpected fixture-backed click: {self.selector}")


class _EditPage:
    def __init__(self, fixture_html: str) -> None:
        soup = BeautifulSoup(fixture_html, "html.parser")
        self.url = "https://seller.bunjang.co.kr/proshop/feature/products"
        self.fields = {
            EDIT_TITLE_INPUT_SELECTOR: str(soup.select_one(EDIT_TITLE_INPUT_SELECTOR)["value"]),
            EDIT_PRICE_INPUT_SELECTOR: str(soup.select_one(EDIT_PRICE_INPUT_SELECTOR)["value"]),
            EDIT_DESCRIPTION_INPUT_SELECTOR: str(
                soup.select_one(EDIT_DESCRIPTION_INPUT_SELECTOR).get_text()
            ),
            EDIT_TAG_INPUT_SELECTOR: "",
        }
        self.tags = [
            str(button["aria-label"]).removesuffix(" 삭제").lstrip("#")
            for button in soup.select(EDIT_TAG_DELETE_SELECTOR)
        ]
        self.media = [str(image.get("src", "")) for image in soup.select(EDIT_MEDIA_ITEMS_SELECTOR)]
        self.persisted: dict[str, Any] | None = None
        self.save_clicks = 0
        self.hidden_actions = 0

    def locator(self, selector: str) -> _EditLocator:
        return _EditLocator(self, selector)

    def get_by_role(self, role: str, *, name: str, exact: bool = False) -> _EditLocator:
        if role != "button" or name != EDIT_SAVE_LABEL or not exact:
            raise AssertionError(f"Unexpected role locator: {role=} {name=}")
        return _EditLocator(self, "save")

    def snapshot(self) -> dict[str, Any]:
        return {
            "fields": dict(self.fields),
            "tags": list(self.tags),
            "media": list(self.media),
        }

    def goto(self, url: str) -> None:
        self.url = url
        if self.persisted is not None:
            self.fields = dict(self.persisted["fields"])
            self.tags = list(self.persisted["tags"])
            self.media = list(self.persisted["media"])

    def wait_for_load_state(self, *_args: object, **_kwargs: object) -> None:
        return


class _EditTransport:
    def __init__(self, page: _EditPage) -> None:
        self.page = page

    @contextmanager
    def acquire_session(self, _reason: str) -> Iterator[None]:
        yield

    def ensure_single_tab(self) -> None:
        return

    def acquire_primary_page(self) -> _EditPage:
        return self.page


class _RemoteOpsAdapter(BunjangAdapter):
    def __init__(self) -> None:
        super().__init__(transport=cast(Any, object()))
        self.full_update_calls: list[tuple[str, bool, tuple[str, ...]]] = []
        self.hidden_results: dict[str, bool] = {}
        self.delete_results: dict[str, bool] = {}

    def update_listing_full(
        self,
        listing: ChannelListing,
        sku: Sku,
        media_paths: Sequence[str | Path],
        *,
        update_images: bool = True,
    ) -> MutationOutcome:
        self.full_update_calls.append(
            (sku.sku_id, update_images, tuple(str(path) for path in media_paths))
        )
        return MutationOutcome.verified_ok(
            remote_listing_id=listing.remote_listing_id,
            updated_price_krw=sku.base_list_price_krw,
        )

    def set_listing_hidden(
        self, listing: ChannelListing, *, hidden: bool
    ) -> MutationOutcome:
        success = self.hidden_results.get(listing.remote_listing_id or "", True)
        if success:
            return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail="injected hidden-state failure",
        )

    def delete_listing_remote(self, listing: ChannelListing) -> MutationOutcome:
        success = self.delete_results.get(listing.remote_listing_id or "", True)
        if success:
            return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)
        return MutationOutcome.quarantine_reconcile(
            remote_listing_id=listing.remote_listing_id,
            error_detail="injected remote-delete failure",
        )


def _runtime(db: Any, adapter: _RemoteOpsAdapter) -> NnosRuntime:
    registry = ChannelRegistry()
    registry.register(adapter)
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = db
    runtime.channel_registry = registry
    return runtime


def _add_sku_and_listing(
    db: Any,
    *,
    suffix: str,
    status: ListingStatus = ListingStatus.ACTIVE,
    dirty_fields: list[str] | None = None,
) -> tuple[str, ChannelListing]:
    attributes: dict[str, Any] = {
        "bunjang_hidden": status == ListingStatus.DELISTED,
        "bunjang_sync_dirty": bool(dirty_fields),
        "bunjang_dirty_fields": list(dirty_fields or []),
        "hashtags": ["데일리", "신상"],
    }
    sku = SkuRepository(db).create_sku(
        sku_code=f"BJ-PR62-{suffix}",
        content_uid=f"pr62-{suffix}",
        state=SkuState.LISTED,
        title=f"원장 상품 {suffix}",
        description="원장 상세 설명입니다. 사진과 상태를 확인해 주세요.",
        base_list_price_krw=31_000,
        attributes=attributes,
    )
    listing = ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=f"900000{suffix[-2:]}",
        remote_url=f"https://m.bunjang.co.kr/products/900000{suffix[-2:]}",
        listed_price_krw=20_000,
        listing_status=status,
    )
    return sku.sku_id, listing


def test_update_listing_full_uses_captured_edit_dom_without_changing_visibility(
    tmp_path: Path,
) -> None:
    html = FIXTURE.read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    assert len(soup.select(EDIT_MEDIA_DELETE_SELECTOR)) == 5
    assert len(soup.select(EDIT_MEDIA_INPUT_SELECTOR)) == 1
    assert len(soup.select(EDIT_TITLE_INPUT_SELECTOR)) == 1
    assert len(soup.select(EDIT_PRICE_INPUT_SELECTOR)) == 1
    assert len(soup.select(EDIT_DESCRIPTION_INPUT_SELECTOR)) == 1
    assert len(soup.select(EDIT_TAG_INPUT_SELECTOR)) == 1
    assert len(soup.select(EDIT_TAG_DELETE_SELECTOR)) == 4
    save_buttons = sum(
        button.get_text(strip=True) == EDIT_SAVE_LABEL for button in soup.select("button")
    )
    assert save_buttons == 1

    image_paths = (tmp_path / "front.jpg", tmp_path / "back.jpg")
    for path in image_paths:
        path.write_bytes(b"fixture image")
    sku = Sku(
        sku_id="sku-full-edit",
        sku_code="BJ-FULL-EDIT",
        content_uid="full-edit-content",
        state=SkuState.LISTED,
        title="  [M] 나이키 긴팔 맨투맨 추가 설명이 이어지는 긴 제목입니다  ",
        brand="나이키",
        category="맨투맨",
        description="원장에 기록된 상세 설명입니다. 상태와 치수를 확인해 주세요.",
        base_list_price_krw=37_000,
        attributes={"hashtags": ["남성의류", "코튼"]},
    )
    listing = ChannelListing(
        listing_id="listing-full-edit",
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.DELISTED,
        remote_listing_id="456217261",
    )
    page = _EditPage(html)
    adapter = BunjangAdapter(transport=cast(Any, _EditTransport(page)))

    outcome = adapter.update_listing_full(listing, sku, image_paths, update_images=True)

    expected_title = normalize_product_title(sku.title, max_length=40)
    expected_tags = build_bunjang_hashtags(
        brand=sku.brand,
        category=sku.category,
        title=expected_title,
        material=sku.material,
        features=sku.attributes.get("features", ()),
        gender_target=sku.gender_target,
        hashtags=sku.attributes.get("hashtags", ()),
    )[:5]
    assert outcome.succeeded and outcome.verified
    assert page.save_clicks == 1
    assert page.fields[EDIT_TITLE_INPUT_SELECTOR] == expected_title
    assert len(expected_title) <= 40
    assert page.fields[EDIT_PRICE_INPUT_SELECTOR] == f"{sku.base_list_price_krw:,}"
    assert page.fields[EDIT_DESCRIPTION_INPUT_SELECTOR] == sku.description
    assert page.tags == expected_tags
    assert page.media == [str(path) for path in image_paths]
    assert page.hidden_actions == 0
    assert page.url == BUNJANG_PRODUCT_EDIT_URL_TEMPLATE.format(pid=listing.remote_listing_id)


def test_push_bunjang_updates_clears_dirty_state_and_skips_clean_images(
    ledger_db: Any,
) -> None:
    sku_id, listing = _add_sku_and_listing(
        ledger_db, suffix="PUSH-01", dirty_fields=["title", "description"]
    )
    adapter = _RemoteOpsAdapter()
    runtime = _runtime(ledger_db, adapter)

    result = runtime.push_bunjang_updates([sku_id])

    updated = SkuRepository(ledger_db).get_sku(sku_id)
    saved_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)
    assert result["applied_sku_ids"] == [sku_id]
    assert updated is not None
    assert updated.attributes["bunjang_sync_dirty"] is False
    assert updated.attributes["bunjang_dirty_fields"] == []
    assert (
        saved_listing is not None
        and saved_listing.listed_price_krw == updated.base_list_price_krw
    )
    assert adapter.full_update_calls == [(sku_id, False, ())]


def test_unhide_and_remote_delete_keep_per_sku_failures_isolated(ledger_db: Any) -> None:
    unhide_ok, ok_listing = _add_sku_and_listing(
        ledger_db, suffix="UNHIDE-01", status=ListingStatus.DELISTED
    )
    unhide_fail, fail_listing = _add_sku_and_listing(
        ledger_db, suffix="UNHIDE-02", status=ListingStatus.DELISTED
    )
    delete_ok, delete_ok_listing = _add_sku_and_listing(ledger_db, suffix="DELETE-01")
    delete_fail, delete_fail_listing = _add_sku_and_listing(ledger_db, suffix="DELETE-02")
    adapter = _RemoteOpsAdapter()
    adapter.hidden_results[fail_listing.remote_listing_id or ""] = False
    adapter.delete_results[delete_fail_listing.remote_listing_id or ""] = False
    runtime = _runtime(ledger_db, adapter)

    unhide_result = runtime.set_bunjang_hidden_batch(
        [unhide_ok, unhide_fail], hidden=False
    )
    ok_after = ListingRepository(ledger_db).get_listing(ok_listing.listing_id)
    fail_after = ListingRepository(ledger_db).get_listing(fail_listing.listing_id)
    ok_sku = SkuRepository(ledger_db).get_sku(unhide_ok)
    fail_sku = SkuRepository(ledger_db).get_sku(unhide_fail)
    assert unhide_result["changed_sku_ids"] == [unhide_ok]
    assert unhide_result["failed_count"] == 1
    assert ok_after is not None and ok_after.listing_status == ListingStatus.ACTIVE
    assert fail_after is not None and fail_after.listing_status == ListingStatus.DELISTED
    assert ok_sku is not None and ok_sku.attributes["bunjang_hidden"] is False
    assert fail_sku is not None and fail_sku.attributes["bunjang_hidden"] is True

    delete_result = runtime.delete_bunjang_remote_and_ledger([delete_ok, delete_fail])
    assert delete_result["deleted_sku_ids"] == [delete_ok]
    assert delete_result["failed_count"] == 1
    assert ListingRepository(ledger_db).get_listing(delete_ok_listing.listing_id) is None
    assert ListingRepository(ledger_db).get_listing(delete_fail_listing.listing_id) is not None
    assert SkuRepository(ledger_db).get_sku(delete_ok) is not None
    assert SkuRepository(ledger_db).get_sku(delete_fail) is not None

"""PR-84: root-cause fixes for Bunjang CDP raw_page unwrapping, queue sync, and ledger recovery."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.bulk_upload import BulkUploadMixin
from nnos.channels.bunjang.exporter import sanitize_bunjang_title
from nnos.channels.bunjang.selectors import BULK_UPLOAD_QUEUE_URL, BULK_UPLOAD_URL
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang.publish_mixin import BunjangPublishMixin
from nnos.transports.web_cdp import WebCDPTransport, _PlaywrightPageAdapter


class _FakeRawPlaywrightPage:
    """Simulates a real Playwright Page wrapped inside _PlaywrightPageAdapter."""

    def __init__(self, *, url: str, body_text: str, rows: list[dict[str, str]]) -> None:
        self.url = url
        self._body_text = body_text
        self._rows = rows
        self.goto_calls: list[str] = []
        self.timeout_ms: int | None = None
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def set_default_timeout(self, ms: int) -> None:
        self.timeout_ms = ms

    def goto(self, url: str) -> None:
        self.goto_calls.append(url)
        self.url = url

    def wait_for_load_state(self, _state: str, timeout: int = 10_000) -> None:
        return None

    def wait_for_timeout(self, _ms: int) -> None:
        return None

    def get_by_role(self, *_args: object, **_kwargs: object) -> object:
        return SimpleNamespace(count=lambda: 0)

    def locator(self, selector: str) -> object:
        if selector == "body":
            return SimpleNamespace(inner_text=lambda: self._body_text)
        return SimpleNamespace(count=lambda: len(self._rows))

    def evaluate(self, _script: str) -> list[dict[str, str]]:
        return list(self._rows)


class _AdapterTransport:
    """Returns a REAL _PlaywrightPageAdapter from acquire_role_page (exact runtime behavior)."""

    def __init__(
        self, raw_bulk: _FakeRawPlaywrightPage, raw_manage: _FakeRawPlaywrightPage
    ) -> None:
        self._pages = {
            "bulk": _PlaywrightPageAdapter(raw_bulk),
            "manage": _PlaywrightPageAdapter(raw_manage),
        }

    def register_role_tabs(self, _urls: object) -> None:
        return None

    @contextmanager
    def acquire_session(self, _name: str):
        yield

    def acquire_role_page(
        self, role: str, target_url: str | None = None, *, navigate: bool = False
    ):
        handle = self._pages[role]
        if navigate and target_url and handle.url != target_url:
            handle.goto(target_url)
        return handle


class _RuntimeLikeAdapter(BunjangAdapter):
    def __init__(
        self,
        transport: _AdapterTransport,
        managed_rows: list[tuple[str, str, int]],
    ) -> None:
        self._transport = transport
        self._timeout_ms = 15_000
        self._managed_rows = managed_rows

    def _managed_product_rows(
        self,
        page: object,
        *,
        wait_for_rows: bool = False,
        max_rows: int = 20,
        lookback_days: int = 2,
    ) -> list[tuple[str, str, int]]:
        # Must receive the unwrapped raw Playwright Page, never _PlaywrightPageAdapter!
        assert not isinstance(page, _PlaywrightPageAdapter)
        return list(self._managed_rows)


class _FakeService(BunjangPublishMixin):
    def __init__(self, db: LedgerDatabase, adapter: BunjangAdapter) -> None:
        self.db = db
        self.unit_of_work = LedgerUnitOfWork(db)
        self.channel_registry = SimpleNamespace(
            list_by_channel=lambda ch: [adapter] if ch == ChannelCode.BUNJANG else []
        )


def test_read_snapshot_unwraps_real_playwright_page_adapter_and_fails_loud() -> None:
    raw = _FakeRawPlaywrightPage(
        url=BULK_UPLOAD_URL,
        body_text="전체 등록 예정 2 오늘 등록 완료 1 / 50 이번달 등록 완료 95 / 1000",
        rows=[
            {
                "scheduled_date": "2026.12.15",
                "title": "[1] OLIVE DES OLIVE 데 후드 코트",
                "category": "코트",
                "details": "사이즈: 1",
                "raw_text": "2026.12.15 [1] OLIVE DES OLIVE 데 후드 코트 코트",
            }
        ],
    )
    wrapped = _PlaywrightPageAdapter(raw)

    snap = BulkUploadMixin.read_registration_queue_snapshot(wrapped)
    assert raw.goto_calls == [BULK_UPLOAD_QUEUE_URL]
    assert snap["total_scheduled"] == 2
    assert snap["today_completed"] == 1
    assert len(snap["rows"]) == 1
    assert snap["rows"][0]["title"] == "[1] OLIVE DES OLIVE 데 후드 코트"

    with pytest.raises(RuntimeError, match="raw Playwright Page"):
        BulkUploadMixin.read_registration_queue_snapshot(SimpleNamespace(url=BULK_UPLOAD_QUEUE_URL))


def test_sync_queue_unwraps_real_adapter_and_recovers_unlinked_studio_drafts(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "recover.sqlite3")
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    studio_repo = StudioWorkspaceRepository(db)

    with db.write_transaction():
        queued_draft = sku_repo.create_sku(
            content_uid="uid-rec-1",
            sku_code="NN-REC-1",
            title="[38] M·U SPORTS 체크 패턴 스커트",
            brand="MU SPORTS",
            base_list_price_krw=35000,
            state=SkuState.ANALYZED,
        )
        exposed_draft = sku_repo.create_sku(
            content_uid="uid-rec-2",
            sku_code="NN-REC-2",
            title="[26(67)] Discovery Expedition 디스커버리",
            brand="Discovery",
            base_list_price_krw=32000,
            state=SkuState.PHOTOGRAPHED,
        )

    raw_bulk = _FakeRawPlaywrightPage(
        url=BULK_UPLOAD_URL,
        body_text="전체 등록 예정 2 오늘 등록 완료 1 / 50 이번달 등록 완료 95 / 1000",
        rows=[
            {
                "scheduled_date": "2026.12.15",
                "title": "[38] M U SPORTS 체크 패턴 스커트",
                "category": "스커트",
                "details": "사이즈: 38",
                "raw_text": "2026.12.15 [38] M U SPORTS 체크 패턴 스커트",
            },
            {
                "scheduled_date": "2026.12.15",
                "title": "[XL] 번장 단독 수동 업로드 상품",
                "category": "상의",
                "details": "사이즈: XL",
                "raw_text": "2026.12.15 [XL] 번장 단독 수동 업로드 상품",
            },
        ],
    )
    raw_manage = _FakeRawPlaywrightPage(
        url="https://seller.bunjang.co.kr/products", body_text="", rows=[]
    )
    transport = _AdapterTransport(raw_bulk, raw_manage)
    adapter = _RuntimeLikeAdapter(
        transport,
        managed_rows=[("389900112", "[26(67)] Discovery Expedition 디스커버리", 32000)],
    )
    service = _FakeService(db, adapter)

    result = service.sync_bunjang_registration_queue(lookback_days=2)

    assert raw_bulk.goto_calls == [BULK_UPLOAD_QUEUE_URL]
    assert result["live_queue_count"] == 2
    assert result["unmatched_live_count"] == 1
    assert result["adopted_sku_ids"] == [queued_draft.sku_id]
    assert result["promoted_sku_ids"] == [exposed_draft.sku_id]

    unlisted_ids = {row.sku_id for row in studio_repo.list_workspace_skus("UNLISTED")}
    assert queued_draft.sku_id not in unlisted_ids
    assert exposed_draft.sku_id not in unlisted_ids

    updated_exposed = sku_repo.get_sku(exposed_draft.sku_id)
    assert updated_exposed is not None
    assert updated_exposed.state == SkuState.LISTED
    assert updated_exposed.attributes.get("bunjang_pid") == "389900112"
    active_listings = listing_repo.list_for_sku(exposed_draft.sku_id)
    assert len(active_listings) == 1
    assert active_listings[0].remote_listing_id == "389900112"
    assert active_listings[0].listing_status == ListingStatus.ACTIVE
    db.close()


def test_web_cdp_acquire_role_page_navigates_from_upload_subpath_to_queue_url(
    tmp_path: Path,
) -> None:
    raw = _FakeRawPlaywrightPage(url=BULK_UPLOAD_URL, body_text="", rows=[])
    wrapped = _PlaywrightPageAdapter(raw)

    class _FakeBrowserHandle:
        endpoint = "http://127.0.0.1:54321"

        def is_connected(self) -> bool:
            return True

        def pages(self):
            return (wrapped,)

        def new_page(self):
            return wrapped

    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        profile_root=tmp_path,
        target_url=BULK_UPLOAD_URL,
    )
    transport._active_handle = _FakeBrowserHandle()
    transport._role_pages["bulk"] = wrapped
    transport.connect_handle = lambda: transport._active_handle  # type: ignore[method-assign]

    page = transport.acquire_role_page("bulk", BULK_UPLOAD_QUEUE_URL, navigate=True)
    assert page is wrapped
    assert raw.goto_calls == [BULK_UPLOAD_QUEUE_URL]


def test_sanitize_bunjang_title_strips_middle_dot_and_preserves_length() -> None:
    cleaned = sanitize_bunjang_title("[38] M·U SPORTS 체크 패턴 캐릭터 장식 스커트")
    assert "·" not in cleaned
    assert cleaned.startswith("[38] M U SPORTS")
    assert len(cleaned) <= 40

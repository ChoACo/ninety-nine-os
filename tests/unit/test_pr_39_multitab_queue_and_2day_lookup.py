"""Unit tests for PR-39: multi-tab CDP role pool, queue-first 2-day lookup, and queue monitor."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from datetime import timedelta
from pathlib import Path
from typing import Any

from PyQt6.QtWidgets import QApplication, QWidget

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.bulk_upload import BulkUploadMixin
from nnos.channels.bunjang.proshop_common import ProshopCommonMixin
from nnos.channels.bunjang.selectors import (
    BULK_UPLOAD_QUEUE_URL,
    BUNJANG_INSTANT_UPLOAD_URL,
    BUNJANG_MANAGE_URL,
    BUNJANG_ORDERING_URL,
    BUNJANG_ROLE_URLS,
)
from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.views.bunjang_queue_view import BunjangQueueView
from nnos.hud.views.bunjang_workspace_view import BunjangWorkspaceView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.bunjang_service import BunjangServiceMixin
from nnos.transports.web_cdp import WebCDPTransport

_APP: QApplication | None = None


def _app() -> QApplication:
    global _APP
    inst = QApplication.instance()
    if isinstance(inst, QApplication):
        _APP = inst
        return inst
    _APP = QApplication([])
    return _APP


class _FakePage:
    def __init__(self, url: str = "about:blank") -> None:
        self.url = url
        self._closed = False
        self.visited: list[str] = []

    def is_closed(self) -> bool:
        return self._closed

    def close(self) -> None:
        self._closed = True

    def goto(self, url: str, **_kwargs: Any) -> None:
        self.url = url
        self.visited.append(url)


class _FakeBrowserHandle:
    def __init__(self, pages: list[_FakePage] | None = None) -> None:
        self._pages: list[_FakePage] = list(pages or [_FakePage("about:blank")])
        self._connected = True

    def is_connected(self) -> bool:
        return self._connected

    def pages(self) -> list[_FakePage]:
        return list(self._pages)

    def new_page(self) -> _FakePage:
        p = _FakePage("about:blank")
        self._pages.append(p)
        return p

    def close(self) -> None:
        self._connected = False


def test_role_urls_define_four_dedicated_bunjang_tabs() -> None:
    assert set(BUNJANG_ROLE_URLS.keys()) == {"sync", "bulk", "manage", "instant"}
    assert BUNJANG_ROLE_URLS["sync"] == BUNJANG_ORDERING_URL
    assert BUNJANG_ROLE_URLS["bulk"] == BULK_UPLOAD_QUEUE_URL
    assert BUNJANG_ROLE_URLS["manage"] == BUNJANG_MANAGE_URL
    assert BUNJANG_ROLE_URLS["instant"] == BUNJANG_INSTANT_UPLOAD_URL


def test_web_cdp_role_pool_warms_and_preserves_role_tabs(tmp_path: Path) -> None:
    handle = _FakeBrowserHandle([_FakePage("about:blank")])
    transport = WebCDPTransport(
        channel_name="bunjang",
        account_id="default",
        target_url=BUNJANG_MANAGE_URL,
        profile_root=tmp_path / "profile",
        owned_hosts=("seller.bunjang.co.kr", "m.bunjang.co.kr"),
    )
    transport._active_handle = handle  # noqa: SLF001
    transport._active_thread_id = threading.get_ident()  # noqa: SLF001
    transport.connect_handle = lambda: handle  # type: ignore[method-assign]

    progress_events: list[tuple[int, int, str]] = []
    warmed = transport.warm_role_tabs(
        BUNJANG_ROLE_URLS,
        stagger_sec=0.0,
        progress_callback=lambda cur, tot, msg: progress_events.append((cur, tot, msg)),
    )

    assert set(warmed.keys()) == {"sync", "bulk", "manage", "instant"}
    assert len(handle.pages()) == 4
    assert all(not p.is_closed() for p in handle.pages())
    assert len(progress_events) == 8

    # Adding an unowned duplicate tab should prune only the extra tab, not the 4 role tabs
    extra = handle.new_page()
    extra.url = "https://seller.bunjang.co.kr/proshop/feature/extra"
    transport._prune_handle_pages()  # noqa: SLF001

    assert extra.is_closed() is True
    for role in ("sync", "bulk", "manage", "instant"):
        assert transport._role_pages[role].is_closed() is False  # noqa: SLF001

    # Re-acquiring the same role reuses the exact same tab object
    sync_page_again = transport.acquire_role_page("sync", navigate=False)
    assert sync_page_again is transport._role_pages["sync"]  # noqa: SLF001


def test_read_registration_queue_snapshot_parses_proshop_counters() -> None:
    class _FakeBodyLocator:
        def inner_text(self) -> str:
            return (
                "상품 일괄등록 등록 대기 목록 "
                "전체 등록 예정 12 오늘 등록 예정 12 이번달 등록 예정 12 "
                "오늘 등록 완료 4 / 50 이번달 등록 완료 168 / 1000 "
                "[M] Carhartt 카하트 후드티"
            )

    class _FakeQueuePage:
        url = BULK_UPLOAD_QUEUE_URL

        def locator(self, _selector: str) -> _FakeBodyLocator:
            return _FakeBodyLocator()

    snap = BulkUploadMixin.read_registration_queue_snapshot(_FakeQueuePage())
    assert snap["total_scheduled"] == 12
    assert snap["today_scheduled"] == 12
    assert snap["month_scheduled"] == 12
    assert snap["today_completed"] == 4
    assert snap["today_limit"] == 50
    assert snap["month_completed"] == 168
    assert snap["month_limit"] == 1000
    assert "carhartt" in snap["body_folded"]


def test_apply_recent_date_filter_uses_kst_two_day_window() -> None:
    captured: list[dict[str, str]] = []

    class _FakeManagePage:
        def evaluate(self, _script: str, arg: dict[str, str]) -> bool:
            captured.append(dict(arg))
            return True

        def wait_for_timeout(self, _ms: int) -> None:
            return None

    applied = ProshopCommonMixin._apply_recent_date_filter(_FakeManagePage(), lookback_days=2)
    assert applied is True
    assert len(captured) == 1
    today = kst_now().date()
    expected_start = (today - timedelta(days=1)).isoformat()
    expected_end = today.isoformat()
    assert captured[0] == {"startDate": expected_start, "endDate": expected_end}


def test_sync_bunjang_registration_queue_keeps_queued_and_promotes_instant_published(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    uow = LedgerUnitOfWork(db)

    with db.write_transaction():
        sku_queued = sku_repo.create_sku(
            sku_code="NN-QUEUE-01",
            content_uid="uid-queue-01",
            title="[M] ZARA 여성 브이넥 크롭 니트",
            brand="ZARA",
            base_list_price_krw=18000,
            attributes={
                "bunjang_queue_status": "QUEUED",
                "bunjang_queued_at": "2026-12-13T10:00:00",
            },
        )
        sku_instant = sku_repo.create_sku(
            sku_code="NN-INSTANT-02",
            content_uid="uid-instant-02",
            state=SkuState.ANALYZED,
            title="[M] Carhartt 카하트 후드티",
            brand="Carhartt",
            base_list_price_krw=27000,
            attributes={
                "bunjang_queue_status": "QUEUED",
                "bunjang_queued_at": "2026-12-13T10:01:00",
            },
        )
        listing_repo.create_listing(
            sku_id=sku_instant.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listing_status=ListingStatus.DRAFT,
            listed_price_krw=27000,
        )

    class _StubTransport:
        def register_role_tabs(self, _urls: Any) -> None:
            return None

        def acquire_session(self, _name: str) -> Any:
            return nullcontext()

        def acquire_role_page(
            self,
            role: str,
            url: str | None = None,
            *,
            navigate: bool = False,
        ) -> _FakePage:
            return _FakePage(url or "")

    class _StubAdapter(BunjangAdapter):
        def __init__(self) -> None:
            self._transport = _StubTransport()  # type: ignore[assignment]
            self.lookback_seen: list[int | None] = []

        def read_registration_queue_snapshot(self, _page: Any) -> dict[str, Any]:
            return {
                "total_scheduled": 1,
                "today_scheduled": 1,
                "month_scheduled": 1,
                "today_completed": 1,
                "today_limit": 50,
                "month_completed": 169,
                "month_limit": 1000,
                "body_folded": "[m] zara 여성 브이넥 크롭 니트",
            }

        def _managed_product_rows(
            self,
            _page: Any,
            *,
            wait_for_rows: bool = False,
            max_rows: int | None = None,
            lookback_days: int | None = None,
        ) -> list[tuple[str, str, int]]:
            self.lookback_seen.append(lookback_days)
            return [("399912345", "[M] Carhartt 카하트 후드티", 27000)]

    stub_adapter = _StubAdapter()

    class _StubRegistry:
        def list_by_channel(self, channel: ChannelCode) -> list[Any]:
            return [stub_adapter] if channel == ChannelCode.BUNJANG else []

    class _Harness(BunjangServiceMixin):
        def __init__(self) -> None:
            self.db = db
            self.unit_of_work = uow
            self.channel_registry = _StubRegistry()

    result = _Harness().sync_bunjang_registration_queue(lookback_days=2)

    assert stub_adapter.lookback_seen == [2]
    assert result["promoted_count"] == 1
    assert result["still_queued_count"] == 1
    assert result["promoted_sku_ids"] == [sku_instant.sku_id]
    assert result["still_queued_sku_ids"] == [sku_queued.sku_id]

    updated_instant = sku_repo.get_sku(sku_instant.sku_id)
    assert updated_instant is not None
    assert updated_instant.state == SkuState.LISTED
    assert updated_instant.attributes["bunjang_pid"] == "399912345"
    assert updated_instant.attributes["bunjang_queue_status"] == "PUBLISHED"

    updated_queued = sku_repo.get_sku(sku_queued.sku_id)
    assert updated_queued is not None
    assert updated_queued.attributes["bunjang_queue_status"] == "QUEUED"


def test_bunjang_queue_view_renders_queued_skus_and_mounts_in_workspace(tmp_path: Path) -> None:
    _app()
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    sku_repo = SkuRepository(db)
    with db.write_transaction():
        sku_repo.create_sku(
            sku_code="NN-Q-100",
            content_uid="uid-q-100",
            title="[L] Ralph Lauren 랄프로렌 셔츠",
            brand="Ralph Lauren",
            base_list_price_krw=32000,
            attributes={
                "bunjang_queue_status": "QUEUED",
                "bunjang_queued_at": "2026-12-13T11:30:00",
            },
        )

    queue_view = BunjangQueueView(db, runtime=None)
    assert queue_view.table.rowCount() == 1
    assert queue_view.table.item(0, 0).text() == "NN-Q-100"
    assert "1벌" in queue_view.quota_label.text()

    workspace = BunjangWorkspaceView(
        QWidget(),
        QWidget(),
        QWidget(),
        QWidget(),
        studio_view=QWidget(),
        queue_view=queue_view,
    )
    tab_titles = [workspace.tabText(i) for i in range(workspace.count())]
    assert "⏳ 번장 등록 대기열" in tab_titles

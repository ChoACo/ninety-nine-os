"""PR-22.2 BAND parser, scheduling, owned-account sync, and login regression tests."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from nnos.channels.band.post_content import band_post_body
from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.channels.base import SoldSignal
from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.intelligence.band_market_learner import (
    detect_gender,
    diagnose_unsold_posts,
    parse_band_posts_html,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import (
    CashflowService,
    CashflowServiceMixin,
    pending_band_daily_sync_slot,
)


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "pr-22-2.sqlite3")
    yield db
    db.close()


def _html(post_id: str, body: str, comments: str = "", *, counts: str = "읽음 12 · 댓글 0") -> str:
    return f"""
    <article class="postLayoutView">
      <div class="cContentsCard">
        <div data-viewname="DPostAuthorView">
          <a class="text" href="/band/72376285/post/{post_id}">게시글</a>
          <span class="authorName">다미네 구제</span></div>
        <time datetime="2026-12-08T20:00:00+09:00">2026.12.08</time>
        <div data-viewname="DPostTextView">
          <div class="postText _postText"><p class="txtBody">{body}</p></div>
        </div>
        <div data-viewname="DPostPhotoListView"><img src="https://img.example/item.jpg"></div>
        <div class="postCount">{counts}</div>
        <div data-viewname="DPostCountView">
          <button class="comment _commentCountBtn"><span class="count">0</span></button>
        </div>
        <div data-viewname="DPostCommentMainView">
          <div data-viewname="DCommentListCollectionView">{comments}</div>
        </div>
      </div>
    </article>
    """


def test_realistic_band_card_parse_bid_notice_reads_and_gender() -> None:
    html = _html(
        "winner-1",
        "정품 프라다원단 방풍 점퍼 7.000 남 24년 새상급",
        '<li class="commentItem">@베가 11</li>',
    ) + _html("notice-1", "좋은아침 고맙습니다 업뎃")
    posts = parse_band_posts_html(html, now=datetime(2026, 12, 9, 21, tzinfo=KST))
    assert len(posts) == 1
    post = posts[0]
    assert post.post_url.endswith("/winner-1")
    assert post.list_price_krw == 7_000
    assert post.sold_price_krw == 11_000
    assert post.is_sold == 1
    assert post.read_count == 12
    assert post.comment_count == 1
    assert post.author_name == "다미네 구제"
    assert post.gender_target == "MEN"
    assert post.photo_urls == ("https://img.example/item.jpg",)
    assert {"정품", "프라다원단", "방풍", "24년", "새상급"}.issubset(post.feature_tags)

    member_bids = parse_band_posts_html(
        _html(
            "member-bids",
            "남 점퍼 5.000",
            '<li class="commentItem">5</li><li class="commentItem">10</li>'
            '<li class="commentItem">16</li>',
        )
    )[0]
    assert member_bids.sold_price_krw == 16_000

    unsold_html = _html("unsold-1", "여성 자켓 55 사이즈 5.000", counts="읽음 12 · 댓글 0")
    unsold = parse_band_posts_html(unsold_html)[0]
    assert unsold.read_count == 12
    assert unsold.comment_count == 0
    assert unsold.is_sold == 0
    assert unsold.gender_target == "WOMEN"
    assert diagnose_unsold_posts([unsold])[0].unsold_reason == "브랜드·디자인 약세"
    low_exposure = parse_band_posts_html(
        _html("unsold-low", "여성 자켓 55 사이즈 5.000", counts="읽음 3 · 댓글 0")
    )[0]
    assert diagnose_unsold_posts([low_exposure])[0].unsold_reason == "노출부족"
    assert detect_gender("아이 아동복 130~155") == "KIDS"
    assert detect_gender("자켓 5살") == "KIDS"
    assert detect_gender("남 점퍼") == "MEN"
    assert detect_gender("다미네 여성") == "WOMEN"


@pytest.mark.parametrize(
    ("now", "last", "expected"),
    [
        (datetime(2026, 12, 9, 21, 30, tzinfo=KST), "", "2026-12-09"),
        (datetime(2026, 12, 9, 23, 0, tzinfo=KST), "2026-12-09", None),
        (datetime(2026, 12, 10, 3, 0, tzinfo=KST), "2026-12-08", "2026-12-09"),
        (datetime(2026, 12, 10, 3, 0, tzinfo=KST), "2026-12-09", None),
    ],
)
def test_pending_daily_slot_catchup_and_dedup(now, last, expected) -> None:
    assert pending_band_daily_sync_slot(now, last) == expected


def test_band_body_has_only_clean_title_and_formatted_price(ledger_db) -> None:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="PR22-2-body",
        content_uid="pr22-2-body-content",
        title="[당일발송] [급매] [36] BOSS 배색 스트라이프 셔츠 블라우스",
        brand="BOSS",
        size="36",
        category="블라우스",
    )

    assert band_post_body(sku, 5_000) == (
        "[36] BOSS 배색 스트라이프 셔츠 블라우스\n5,000"
    )
    assert band_post_body(sku, 5_000).count("\n") == 1

    SkuRepository(ledger_db).update_sku(
        sku.sku_id,
        expected_lock_version=sku.lock_version,
        attributes={
            "cashflow_backup": {"title": "[당일발송] 원본\n상품 제목"}
        },
    )
    restored = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert restored is not None
    assert band_post_body(restored, 5_000) == "원본 상품 제목\n5,000"
    assert band_post_body(restored, 5_000).splitlines() == ["원본 상품 제목", "5,000"]


def test_reconcile_reads_only_two_owned_accounts_and_hides_not_deletes(ledger_db) -> None:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="PR22-2-1",
        content_uid="pr22-2-content",
        title="다미네 구제 정품 자켓",
        brand="테스트",
        size="M",
        category="아우터",
        band_list_price_krw=7_000,
    )
    listings = ListingRepository(ledger_db)
    band_listing = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=7_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="band-post-key",
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="bunjang-123",
    )
    signal = SoldSignal(
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="band-post-key",
        final_sold_price_krw=11_000,
        sku_id=sku.sku_id,
    )

    class Adapter:
        def __init__(self, account_id: str, signals=()):
            self.account_id = account_id
            self.signals = signals
            self.scans = 0

        def sync_sold(self, targets):
            self.scans += 1
            return self.signals

    default = Adapter("default", [signal])
    slot2 = Adapter("slot2")
    leader = Adapter("leader", [signal])
    hidden_calls = []

    class Runtime(CashflowServiceMixin):
        db = ledger_db
        channel_registry = None

        def set_bunjang_hidden_batch(self, sku_ids, *, hidden):
            hidden_calls.append((list(sku_ids), hidden))
            return {"changed_sku_ids": list(sku_ids), "failed": []}

    runtime = Runtime()
    result = CashflowService(ledger_db).reconcile_band_sales_and_hide_bunjang(
        band_adapters=[default, slot2, leader],
        hide_callback=runtime.set_bunjang_hidden_batch,
        auto_mode=True,
    )
    assert default.scans == slot2.scans == 1
    assert leader.scans == 0
    assert hidden_calls == [([sku.sku_id], True)]
    assert result["bunjang_hidden"] == [sku.sku_id]
    sold = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert sold is not None and sold.state is SkuState.SOLD
    assert sold.sold_channel is ChannelCode.BAND
    assert sold.final_sold_price == 11_000
    assert listings.get_listing(band_listing.listing_id).listing_status is ListingStatus.SOLD_HERE


def test_open_login_reopens_connected_session_in_visible_mode() -> None:
    calls = []

    class Session:
        def status(self):
            calls.append("status")
            return {"connected": True}

        def close(self):
            calls.append("close")

        def open(self, *, background):
            calls.append(("open", background))
            return {"connected": True}

    account = SimpleNamespace(id="default")
    bridge = ShellBandBridge.__new__(ShellBandBridge)
    bridge.accounts_store = SimpleNamespace(
        load=lambda: [account], session=lambda _account: Session()
    )
    assert bridge.open_account_login(1).endswith("로그인 창 열림")
    assert calls == ["status", "close", ("open", False)]

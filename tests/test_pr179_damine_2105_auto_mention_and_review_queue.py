"""PR-179: Damine 21:05 auto winner-mention scheduler, '지금막' stripping & manual review queue."""

from __future__ import annotations

from datetime import date
from pathlib import Path

from nnos.channels.band.bid_parser import RawBandComment
from nnos.channels.band.shell_band.band_winner_mention import (
    is_damine_notice_card_text,
    is_simple_bid_comment,
    is_today_band_card_text,
    parse_damine_auction_bid_krw,
    parse_post_starting_price_krw,
    resolve_live_damine_winner,
)


def test_parse_bid_strips_jigeummak_and_routes_bare_one_to_simple_bid():
    assert parse_damine_auction_bid_krw("5 지금막") == 5_000
    assert parse_damine_auction_bid_krw("6 지금 막") == 6_000
    assert parse_damine_auction_bid_krw("1") is None
    for token in ("ㄱ", "1", "ㅈㅇ", "저", "저요", "ㅁ", "손", "줄", "찜", "ㅇ"):
        assert is_simple_bid_comment(token) is True
        assert is_simple_bid_comment(f"{token} 지금막") is True
    assert is_simple_bid_comment("5") is False
    assert is_simple_bid_comment("가슴단면 몇인가요?") is False


def test_simple_bid_flags_needs_review_with_selectable_candidates():
    comments = [
        RawBandComment(author="구매자A", body="ㄱ", is_seller_account=False, sequence=0),
        RawBandComment(author="구매자B", body="ㅈㅇ", is_seller_account=False, sequence=1),
    ]
    res = resolve_live_damine_winner(comments, starting_price_krw=5_000)
    assert res["has_winner"] is True
    assert res["needs_review"] is True
    assert res["buyer_nickname"] == "구매자A"
    assert res["winning_price_krw"] == 5_000
    assert [c["author"] for c in res["candidates"]] == ["구매자A", "구매자B"]


def test_simple_bid_after_numeric_bid_flags_needs_review():
    comments = [
        RawBandComment(author="구매자A", body="6", is_seller_account=False, sequence=0),
        RawBandComment(author="구매자B", body="1", is_seller_account=False, sequence=1),
    ]
    res = resolve_live_damine_winner(comments, starting_price_krw=5_000)
    assert res["has_winner"] is True
    assert res["needs_review"] is True
    assert [c["author"] for c in res["candidates"]] == ["구매자A", "구매자B"]
    assert res["candidates"][1]["is_simple_bid"] is True


def test_clear_higher_numeric_bid_after_simple_bid_auto_wins():
    comments = [
        RawBandComment(author="구매자A", body="ㄱ", is_seller_account=False, sequence=0),
        RawBandComment(author="구매자B", body="8", is_seller_account=False, sequence=1),
    ]
    res = resolve_live_damine_winner(comments, starting_price_krw=5_000)
    assert res["has_winner"] is True
    assert res["needs_review"] is False
    assert res["buyer_nickname"] == "구매자B"
    assert res["winning_price_krw"] == 8_000
    assert res["amount_token"] == "8"


def test_today_date_filter_notice_filter_and_starting_price():
    today = date(2026, 12, 16)
    assert is_today_band_card_text("2026년 12월 16일 오전 5:10 게시글 ...", today_kst=today) is True
    assert not is_today_band_card_text(
        "2026년 12월 15일 오후 1:20 게시글 ...", today_kst=today
    )
    assert is_today_band_card_text("공동리더 다미네 3시간 전 [150] 폴햄", today_kst=today) is True
    assert is_damine_notice_card_text("마감했습니다 ~~^^ 낙찰된옷은 당일 입금부탁해요") is True
    assert is_damine_notice_card_text("[150] 폴햄 키즈 맨투맨 5,000") is False
    assert parse_post_starting_price_krw("[150] 폴햄 키즈 맨투맨 7,000 더보기") == 7_000
    assert parse_post_starting_price_krw("가격 미기재 테스트글") == 5_000


def test_hub_daemon_and_api_server_wire_2105_scheduler_and_review_queue():
    daemon_src = Path("src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    api_src = Path("src/nnos/hub/api_server.py").read_text(encoding="utf-8")

    assert "def _maybe_run_damine_2105_winner_mentions(self)" in daemon_src
    assert "self._maybe_run_damine_2105_winner_mentions()" in daemon_src
    assert "def run_damine_auto_close_winner_mentions(" in daemon_src
    assert "def list_damine_winner_review_queue(" in daemon_src
    assert "def resolve_damine_winner_review_item(" in daemon_src
    assert '"damine_winner_mention_2105"' in daemon_src

    assert '["band", "winner-mention", "review-queue"]' in api_src
    assert '["band", "winner-mention", "auto-close"]' in api_src
    assert 'daemon.resolve_damine_winner_review_item(' in api_src


def test_extract_band_card_date_supports_past_target_date_and_full_day_limit():
    from nnos.channels.band.shell_band.band_winner_mention import (
        extract_band_card_date,
    )

    today = date(2026, 12, 16)
    assert extract_band_card_date("2026년 12월 16일 오전 5:10 게시글", today_kst=today) == date(
        2026, 12, 16
    )
    assert extract_band_card_date("2026년 12월 15일 오후 1:20 게시글", today_kst=today) == date(
        2026, 12, 15
    )
    daemon_src = Path("src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "max_posts: int = 300" in daemon_src
    assert 'target_date: str = ""' in daemon_src


def test_five_damine_uploader_urls_and_four_tab_pool_configured():
    from nnos.channels.band.shell_band.band_winner_mention import (
        DAMINE_MAX_POSTS_PER_UPLOADER,
        DAMINE_PARALLEL_TABS,
        DAMINE_UPLOADER_POST_URLS,
    )

    assert len(DAMINE_UPLOADER_POST_URLS) == 5
    assert len(set(DAMINE_UPLOADER_POST_URLS)) == 5
    assert all(
        u.startswith("https://www.band.us/band/72376285/member/")
        for u in DAMINE_UPLOADER_POST_URLS
    )
    assert DAMINE_MAX_POSTS_PER_UPLOADER == 60
    assert DAMINE_PARALLEL_TABS == 4


def test_single_simple_bid_auto_wins_at_starting_price():
    comments = [
        RawBandComment(author="구매자A", body="ㄱ", is_seller_account=False, sequence=0),
    ]
    res = resolve_live_damine_winner(comments, starting_price_krw=5_000)
    assert res["has_winner"] is True
    assert res["needs_review"] is False
    assert res["buyer_nickname"] == "구매자A"
    assert res["winning_price_krw"] == 5_000
    assert res["amount_token"] == "5"

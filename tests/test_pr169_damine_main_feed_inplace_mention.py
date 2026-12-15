from __future__ import annotations

from pathlib import Path

from nnos.channels.band.shell_band.band_winner_mention import (
    DAMINE_MAIN_FEED_URL,
    WinnerMentionTarget,
    post_winner_mention_in_card,
)


def test_damine_main_feed_url_targets_all_posts_feed() -> None:
    assert DAMINE_MAIN_FEED_URL == "https://www.band.us/band/72376285/post"
    assert "/my/post" not in DAMINE_MAIN_FEED_URL


def test_daemon_uses_main_feed_card_inplace_flow() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    daemon_src = (repo_root / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "DAMINE_MAIN_FEED_URL" in daemon_src
    assert "_find_matching_main_feed_card" in daemon_src
    assert "post_winner_mention_in_card(" in daemon_src


def test_post_winner_mention_in_card_scopes_editor_to_card() -> None:
    from test_pr168_damine_winner_mention_test_engine import _FakePage

    page = _FakePage(has_mention_popup=True)
    target = WinnerMentionTarget(
        "post-1",
        DAMINE_MAIN_FEED_URL,
        "Test",
        "정수철",
        8_000,
    )
    res = post_winner_mention_in_card(page, page, target, require_mention_tag=True)
    assert res.status == "POSTED"
    assert res.mention_selected is True
    assert res.comment_text == "@정수철 8"
    assert "보내기" in page.clicks


def test_allow_seller_bids_for_single_post_test_only() -> None:
    from nnos.channels.band.bid_parser import RawBandComment
    from nnos.channels.band.shell_band.band_winner_mention import resolve_live_damine_winner

    comments = [
        RawBandComment(author="다미네_업로드전용(문의X)", body="6", sequence=0),
        RawBandComment(author="다미네_업로드_전용(문의X)", body="6", sequence=1),
    ]
    prod = resolve_live_damine_winner(comments, allow_seller_bids=False)
    assert prod["has_winner"] is False

    test_res = resolve_live_damine_winner(comments, allow_seller_bids=True)
    assert test_res["has_winner"] is True
    assert test_res["buyer_nickname"] == "다미네_업로드전용(문의X)"
    assert test_res["winning_price_krw"] == 6_000
    assert test_res["amount_token"] == "6"


def test_parse_damine_bid_strips_relative_time_tail() -> None:
    from nnos.channels.band.shell_band.band_winner_mention import parse_damine_auction_bid_krw

    assert parse_damine_auction_bid_krw("6 5분 전") == 6_000
    assert parse_damine_auction_bid_krw("12 방금") == 12_000
    assert parse_damine_auction_bid_krw("8 1시간 전") == 8_000


def test_parse_comments_from_comment_view_html_time_anchored() -> None:
    from nnos.channels.band.shell_band.band_winner_mention import (
        parse_comments_from_comment_view_html,
        resolve_live_damine_winner,
    )

    sample_html = """
    <div data-viewname="DCommentListCollectionView">
      <div class="cCommentItem">
        <div class="authorBox">
          <span class="badge">공동리더</span>
          <strong class="uName">다미네_2 ~ 문의X</strong>
        </div>
        <div class="bodyBox">
          <p class="txt">6</p>
          <time class="time">12분 전</time>
        </div>
      </div>
      <div class="cCommentItem">
        <div class="authorBox">
          <span class="badge">공동리더</span>
          <strong class="uName">다미네_업로드_전용(문의X)</strong>
        </div>
        <div class="bodyBox">
          <p class="txt">6</p>
          <time class="time">12분 전</time>
        </div>
      </div>
    </div>
    """
    comments = parse_comments_from_comment_view_html(sample_html)
    assert len(comments) == 2
    assert comments[0].author == "다미네_2 ~ 문의X"
    assert comments[0].body == "6"
    assert comments[1].author == "다미네_업로드_전용(문의X)"
    assert comments[1].body == "6"

    winner = resolve_live_damine_winner(comments, allow_seller_bids=True)
    assert winner["has_winner"] is True
    assert winner["buyer_nickname"] == "다미네_2 ~ 문의X"
    assert winner["winning_price_krw"] == 6_000
    assert winner["amount_token"] == "6"


def test_parse_comments_strips_gSrOnly_and_display_none_from_live_band_dom():
    from nnos.channels.band.shell_band.band_winner_mention import (
        parse_comments_from_comment_view_html,
        resolve_live_damine_winner,
    )

    live_html = """
    <div data-viewname="DCommentListCollectionView" class="sCommentList">
      <div data-viewname="DCommentLayoutView" class="cComment -commentSimple">
        <div data-viewname="DCommentView">
          <div class="itemWrap">
            <div class="writeInfo">
              <a data-viewname="DProfileImageView" href="#">
                <span class="profileInner"><span class="gSrOnly">공동리더</span></span>
                <span class="gNewIcon _newProfileIcon" style="display: none;">
                  <span class="gSrOnly">프로필 업데이트한 멤버</span>
                </span>
              </a>
              <button type="button">다미네_업로드_전용(문의X)</button>
            </div>
            <p class="txt">5</p>
            <time>1시간 전</time>
          </div>
        </div>
        <div data-viewname="DCommentView">
          <div class="itemWrap">
            <div class="writeInfo">
              <a data-viewname="DProfileImageView" href="#">
                <span class="profileInner"><span class="gSrOnly">공동리더</span></span>
                <span class="gNewIcon _newProfileIcon" style="display: none;">
                  <span class="gSrOnly">프로필 업데이트한 멤버</span>
                </span>
              </a>
              <button type="button">다미네_2 ~ 문의X</button>
            </div>
            <p class="txt">6</p>
            <time>12분 전</time>
          </div>
        </div>
        <div data-viewname="DCommentView">
          <div class="itemWrap">
            <div class="writeInfo">
              <a data-viewname="DProfileImageView" href="#">
                <span class="profileInner"><span class="gSrOnly">공동리더</span></span>
                <span class="gNewIcon _newProfileIcon" style="display: none;">
                  <span class="gSrOnly">프로필 업데이트한 멤버</span>
                </span>
              </a>
              <button type="button">다미네_업로드_전용(문의X)</button>
            </div>
            <p class="txt">6</p>
            <time>12분 전</time>
          </div>
        </div>
      </div>
    </div>
    """
    comments = parse_comments_from_comment_view_html(live_html)
    assert [(c.author, c.body) for c in comments] == [
        ("다미네_업로드_전용(문의X)", "5"),
        ("다미네_2 ~ 문의X", "6"),
        ("다미네_업로드_전용(문의X)", "6"),
    ]
    winner = resolve_live_damine_winner(comments, allow_seller_bids=True)
    assert winner["has_winner"] is True
    assert winner["buyer_nickname"] == "다미네_2 ~ 문의X"
    assert winner["winning_price_krw"] == 6000
    assert winner["amount_token"] == "6"


def test_parse_comments_handles_nested_display_none_without_none_attrs_error():
    from nnos.channels.band.shell_band.band_winner_mention import (
        parse_comments_from_comment_view_html,
    )

    nested_html = """
    <div data-viewname="DCommentListCollectionView">
      <div data-viewname="DCommentView">
        <div style="display: none;">
          <span style="color: red;">숨김 중첩 텍스트</span>
        </div>
        <button>다미네_2 ~ 문의X</button>
        <p>6</p>
        <time>3분 전</time>
      </div>
    </div>
    """
    comments = parse_comments_from_comment_view_html(nested_html)
    assert [(c.author, c.body) for c in comments] == [("다미네_2 ~ 문의X", "6")]

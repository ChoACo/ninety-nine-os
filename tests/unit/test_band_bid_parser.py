"""PR-3.2 unit tests for the Naver Band highest-bid comment parser."""

from __future__ import annotations

from pathlib import Path

import pytest
from bs4 import BeautifulSoup

from nnos.channels.band.bid_parser import (
    BandBidParser,
    ParsedBidResult,
    RawBandComment,
)
from nnos.channels.band.selectors import (
    MY_POST_LIST_SELECTOR,
    MY_WRITING_VIEW_SELECTOR,
    canonicalize_post_url,
)

FIXTURES_DIR = Path(__file__).resolve().parents[1] / "fixtures" / "dom"
LISTED_PRICE = 5_000


def _comment(
    author: str,
    body: str,
    *,
    seller: bool = False,
    sequence: int = 0,
) -> RawBandComment:
    return RawBandComment(
        author=author,
        body=body,
        is_seller_account=seller,
        sequence=sequence,
    )


def _resolve(
    comments: list[RawBandComment],
    *,
    listed_price_krw: int = LISTED_PRICE,
) -> ParsedBidResult:
    return BandBidParser.resolve_highest_bid(
        comments,
        listed_price_krw=listed_price_krw,
    )


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        # Plain Arabic / comma / dot-thousands formats.
        ("12000", 12_000),
        ("12,000", 12_000),
        ("12.000", 12_000),
        ("12000원", 12_000),
        ("12,500원", 12_500),
        ("12500", 12_500),
        ("1,000", 1_000),
        ("2,000,000", 2_000_000),
        ("1,999,900", 1_999_900),
        ("5.000", 5_000),
        ("12000 원에 살게요", 12_000),
        ("15,000원 입금했습니다", 15_000),
        # Korean 만/천/백 shorthand.
        ("1만2천", 12_000),
        ("1만 5천원", 15_000),
        ("2만", 20_000),
        ("8천", 8_000),
        ("만오천", 15_000),
        ("이만", 20_000),
        ("삼만오천", 35_000),
        ("만5천", 15_000),
        ("12만5천", 125_000),
        ("구만", 90_000),
        ("십오만", 150_000),
        ("1만2천5백", 12_500),
        ("2만 5천원", 25_000),
        # 만원 decimal shorthand (listed price is 5,000 KRW).
        ("1.2", 12_000),
        ("1.5", 15_000),
        ("2.3", 23_000),
        ("1.2 참여", 12_000),
        ("1.5만", 15_000),
        ("2.5", 25_000),
        ("0.8", 8_000),
        ("12.5", 125_000),
        ("1.2만원", 12_000),
        # Rejected amounts: not 100-KRW steps or outside the range.
        ("12050", None),
        ("999", None),
        ("2,000,100", None),
        ("12000.5", None),
        ("0.09", None),
        # Multiple candidates inside one comment: highest valid wins.
        ("12000원 13000원", 13_000),
        ("12000 13000", 13_000),
        # Phone / account noise masking.
        ("010-1234-5678", None),
        ("010 1234 5678 12000", 12_000),
        ("01012345678", None),
        ("계좌 1002-345-678901", None),
        ("010-1234-5678 12000", 12_000),
        # Clothing size / measurement masking.
        ("100 사이즈입니다", None),
        ("105호", None),
        ("95/100/105 사이즈", None),
        ("총장 100cm", None),
        ("95cm", None),
        ("100 사이즈 12000", 12_000),
        ("총장 100cm 12000원", 12_000),
        ("어깨 45cm입니다", None),
        # Clock / date / ordinal / quantity masking.
        ("10시에 거래 가능", None),
        ("3월 2일", None),
        ("2번째", None),
        ("12일", None),
        ("2개 12000", 12_000),
        ("100% 12000", 12_000),
        # Ordinary inquiries must never become a price.
        ("실측 문의", None),
        ("총장 몇cm인가요?", None),
        ("네고 가능할까요?", None),
        ("사이즈 어떻게 되나요?", None),
        ("아직 판매 중인가요?", None),
        ("택포인가요?", None),
        ("배송비 포함인가요?", None),
    ],
)
def test_normalize_bid_amount_matrix(body: str, expected: int | None) -> None:
    assert (
        BandBidParser.normalize_bid_amount(body, listed_price_krw=LISTED_PRICE) == expected
    )


def test_decimal_shorthand_requires_listed_price_floor() -> None:
    assert (
        BandBidParser.normalize_bid_amount("1.2", listed_price_krw=2_500) is None
    )
    assert (
        BandBidParser.normalize_bid_amount("1.2", listed_price_krw=3_000) == 12_000
    )


@pytest.mark.parametrize("cancel_word", ["취소", "패스", "죄송"])
def test_immediate_cancellation_invalidates_latest_bid(cancel_word: str) -> None:
    result = _resolve(
        [
            _comment("구매자A", "12000"),
            _comment("구매자A", f"{cancel_word}요"),
            _comment("구매자B", "13000"),
        ]
    )
    assert result.is_sold is True
    assert result.final_sold_price == 13_000
    assert result.price_source == "HIGHEST_BID"
    assert result.winning_bidder_name == "구매자B"
    assert result.cancelled_bid_count == 1


def test_cancellation_pops_only_the_latest_bid_of_that_author() -> None:
    result = _resolve(
        [
            _comment("구매자A", "12000"),
            _comment("구매자A", "13000"),
            _comment("구매자A", "취소합니다"),
        ]
    )
    assert result.is_sold is True
    assert result.final_sold_price == 12_000
    assert result.winning_bidder_name == "구매자A"
    assert result.valid_bid_count == 1


def test_cancellation_is_not_applied_after_an_intervening_comment() -> None:
    result = _resolve(
        [
            _comment("구매자A", "12000"),
            _comment("구매자A", "네 가능합니다"),
            _comment("구매자A", "취소"),
        ]
    )
    assert result.final_sold_price == 12_000
    assert result.cancelled_bid_count == 0


def test_cancellation_by_another_author_does_not_invalidate_bid() -> None:
    result = _resolve(
        [
            _comment("구매자A", "12000"),
            _comment("구매자B", "취소"),
        ]
    )
    assert result.final_sold_price == 12_000
    assert result.winning_bidder_name == "구매자A"


def test_cancellation_without_prior_bid_is_harmless() -> None:
    result = _resolve(
        [
            _comment("구매자A", "취소요"),
            _comment("구매자B", "13000"),
        ]
    )
    assert result.final_sold_price == 13_000
    assert result.cancelled_bid_count == 0


def test_seller_comments_are_excluded_from_bidding() -> None:
    result = _resolve(
        [
            _comment("판매자", "90000", seller=True),
            _comment("구매자", "12000"),
        ]
    )
    assert result.is_sold is True
    assert result.final_sold_price == 12_000
    assert result.winning_bidder_name == "구매자"


def test_seller_only_bid_does_not_trigger_sale() -> None:
    result = _resolve([_comment("판매자", "12000", seller=True)])
    assert result.is_sold is False
    assert result.price_source == "NONE"


def test_seller_claim_is_not_a_fixed_price_sale() -> None:
    result = _resolve([_comment("판매자", "구매 문의 주세요", seller=True)])
    assert result.is_sold is False


@pytest.mark.parametrize(
    "body",
    [
        "구매할게요",
        "저요!",
        "찜했어요",
        "참여합니다",
        "입금했어요",
        "택포로 주세요",
        "줄게요",
        "구매 희망합니다",
    ],
)
def test_fixed_claim_fallback_uses_listed_price(body: str) -> None:
    result = _resolve([_comment("구매자", body)])
    assert result.is_sold is True
    assert result.final_sold_price == LISTED_PRICE
    assert result.price_source == "FIXED_CLAIM_FALLBACK"
    assert result.winning_comment_text == body


def test_standalone_jul_is_a_claim_but_striped_pattern_is_not() -> None:
    assert _resolve([_comment("구매자", "줄")]).price_source == "FIXED_CLAIM_FALLBACK"
    assert _resolve([_comment("구매자", "줄!")]).price_source == "FIXED_CLAIM_FALLBACK"
    assert _resolve([_comment("구매자", "줄무늬입니다")]).is_sold is False
    assert _resolve([_comment("구매자", "줄여주세요")]).is_sold is False


def test_valid_bid_beats_claim_keyword_in_same_comment() -> None:
    result = _resolve([_comment("구매자", "12000 구매할게요")])
    assert result.is_sold is True
    assert result.final_sold_price == 12_000
    assert result.price_source == "HIGHEST_BID"


def test_invalid_number_plus_claim_keyword_falls_back_to_listed_price() -> None:
    result = _resolve([_comment("구매자", "12050 구매할게요")])
    assert result.is_sold is True
    assert result.final_sold_price == LISTED_PRICE
    assert result.price_source == "FIXED_CLAIM_FALLBACK"


def test_highest_of_multiple_valid_bids_wins() -> None:
    result = _resolve(
        [
            _comment("구매자A", "1만2천"),
            _comment("구매자B", "1.5"),
            _comment("구매자C", "13,500"),
        ]
    )
    assert result.final_sold_price == 15_000
    assert result.winning_bidder_name == "구매자B"
    assert result.valid_bid_count == 3


@pytest.mark.parametrize(
    "body",
    [
        "실측 문의",
        "총장 몇cm인가요?",
        "네고 가능할까요?",
        "사이즈 어떻게 되나요?",
        "아직 판매 중인가요?",
        "배송비 포함인가요?",
    ],
)
def test_ordinary_inquiry_never_marks_sold(body: str) -> None:
    result = _resolve([_comment("문의자", body)])
    assert result.is_sold is False
    assert result.final_sold_price is None
    assert result.price_source == "NONE"


def test_comments_considered_excludes_seller_comments() -> None:
    result = _resolve(
        [
            _comment("판매자", "설명", seller=True),
            _comment("구매자", "12000"),
            _comment("문의자", "실측 문의"),
        ]
    )
    assert result.comments_considered == 2


def test_invalid_bid_bounds_raise() -> None:
    with pytest.raises(ValueError):
        BandBidParser.resolve_highest_bid(
            [],
            listed_price_krw=5_000,
            min_bid_krw=2_000,
            max_bid_krw=1_000,
        )
    with pytest.raises(TypeError):
        BandBidParser.resolve_highest_bid([], listed_price_krw=5_000, min_bid_krw=True)


EXPANDED_CARD_HTML = """
<article class="cContentsCard _postMainWrap">
  <div data-viewname="DPostCommentMainView" id="aria_comment_toggle_view1">
    <div data-viewname="DCommentListCollectionView" class="sCommentList">
      <div class="commentItem" data-viewname="DCommentView">
        <span class="commentWriter"><a href="/profile/seller" class="text">판매자</a></span>
        <div class="commentText">12000</div>
      </div>
      <div class="commentItem" data-viewname="DCommentView">
        <span class="commentWriter"><a href="/profile/buyer1" class="text">구매자A</a></span>
        <div class="commentText">1만 5천원</div>
      </div>
      <div class="commentItem" data-viewname="DCommentView">
        <span class="commentWriter"><a href="/profile/buyer2" class="text">구매자B</a></span>
        <div class="commentText">총장 100cm 14000원</div>
      </div>
    </div>
    <div class="_commentInputRegion"></div>
  </div>
  <div class="commentText">999999</div>
</article>
"""


def test_extract_comments_from_expanded_card_html() -> None:
    comments = BandBidParser.extract_comments_from_expanded_card_html(
        EXPANDED_CARD_HTML,
        seller_identities=["판매자"],
    )
    assert [comment.author for comment in comments] == ["판매자", "구매자A", "구매자B"]
    assert [comment.body for comment in comments] == [
        "12000",
        "1만 5천원",
        "총장 100cm 14000원",
    ]
    assert [comment.is_seller_account for comment in comments] == [True, False, False]
    assert [comment.sequence for comment in comments] == [0, 1, 2]

    result = BandBidParser.resolve_highest_bid(comments, listed_price_krw=LISTED_PRICE)
    assert result.is_sold is True
    assert result.final_sold_price == 15_000
    assert result.winning_bidder_name == "구매자A"


def test_extract_comments_uses_class_fallbacks_and_list_items() -> None:
    html = """
    <div data-viewname="DPostCommentMainView">
      <ul data-viewname="DCommentListCollectionView">
        <li class="commentItem">
          <a class="name" href="/profile/1">구매자A</a>
          <p class="txtComment">12000</p>
        </li>
        <li class="commentItem">
          <a class="name" href="/profile/2">구매자B</a>
          <p class="txtComment">13000</p>
        </li>
      </ul>
    </div>
    """
    comments = BandBidParser.extract_comments_from_expanded_card_html(html)
    assert [(comment.author, comment.body) for comment in comments] == [
        ("구매자A", "12000"),
        ("구매자B", "13000"),
    ]


def test_extract_comments_supports_plain_list_items() -> None:
    html = """
    <div data-viewname="DPostCommentMainView">
      <ul data-viewname="DCommentListCollectionView">
        <li>
          <span class="commentWriter"><a href="/profile/1">구매자A</a></span>
          <div class="commentText">12000</div>
        </li>
        <li>
          <span class="commentWriter"><a href="/profile/2">구매자B</a></span>
          <div class="commentText">13000</div>
        </li>
      </ul>
    </div>
    """
    comments = BandBidParser.extract_comments_from_expanded_card_html(html)
    assert [(comment.author, comment.body) for comment in comments] == [
        ("구매자A", "12000"),
        ("구매자B", "13000"),
    ]


def test_extract_comments_tags_normalized_seller_identity() -> None:
    html = """
    <div data-viewname="DPostCommentMainView">
      <div data-viewname="DCommentListCollectionView">
        <div data-viewname="DCommentView">
          <span class="commentWriter"><a href="/profile/1">판 매 자</a></span>
          <div class="commentText">설명</div>
        </div>
      </div>
    </div>
    """
    comments = BandBidParser.extract_comments_from_expanded_card_html(
        html,
        seller_identities=["@판매자"],
    )
    assert comments[0].is_seller_account is True


def test_extract_comments_includes_nested_reply_bids() -> None:
    html = """
    <div data-viewname="DPostCommentMainView">
      <div data-viewname="DCommentListCollectionView">
        <div class="commentItem" data-viewname="DCommentView">
          <span class="commentWriter"><a href="/profile/1">구매자A</a></span>
          <div class="commentText">12000</div>
          <div class="commentReplyList">
            <div class="commentItem" data-viewname="DCommentView">
              <span class="commentWriter"><a href="/profile/2">구매자B</a></span>
              <div class="commentText">13000</div>
            </div>
          </div>
        </div>
      </div>
    </div>
    """
    comments = BandBidParser.extract_comments_from_expanded_card_html(html)
    assert [(comment.author, comment.body) for comment in comments] == [
        ("구매자A", "12000"),
        ("구매자B", "13000"),
    ]
    result = BandBidParser.resolve_highest_bid(comments, listed_price_krw=LISTED_PRICE)
    assert result.final_sold_price == 13_000
    assert result.winning_bidder_name == "구매자B"


def test_extract_comments_ignores_content_outside_collection() -> None:
    html = """
    <article>
      <div data-viewname="DCommentListCollectionView">
        <div data-viewname="DCommentView">
          <span class="commentWriter"><a href="/profile/1">구매자</a></span>
          <div class="commentText">12000</div>
        </div>
      </div>
      <div class="commentText">999999</div>
    </article>
    """
    comments = BandBidParser.extract_comments_from_expanded_card_html(html)
    assert len(comments) == 1
    assert comments[0].body == "12000"


def test_collapsed_collection_returns_no_comments() -> None:
    html = """
    <div data-viewname="DPostCommentMainView">
      <div data-viewname="DCommentListCollectionView"></div>
    </div>
    """
    assert BandBidParser.extract_comments_from_expanded_card_html(html) == []


def test_html_without_comment_boundary_returns_no_comments() -> None:
    html = '<article><div class="commentText">12000</div></article>'
    assert BandBidParser.extract_comments_from_expanded_card_html(html) == []


def test_production_collapsed_snapshot_is_safe_and_uses_verified_boundaries() -> None:
    html = (FIXTURES_DIR / "band_my_posts_dom.html").read_text(encoding="utf-8")
    soup = BeautifulSoup(html, "html.parser")
    assert soup.select_one(MY_WRITING_VIEW_SELECTOR) is not None
    assert soup.select_one(MY_POST_LIST_SELECTOR) is not None
    # The snapshot was captured before the comment toggle was expanded.
    assert BandBidParser.extract_comments_from_expanded_card_html(html) == []


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://band.us/band/72376285/post/104222",
            "https://www.band.us/band/72376285/post/104222",
        ),
        (
            "https://www.band.us/band/72376285/post/104222/",
            "https://www.band.us/band/72376285/post/104222",
        ),
        (
            "/band/72376285/post/104222?from=feed",
            "https://www.band.us/band/72376285/post/104222",
        ),
        ("https://example.com/band/72376285/post/104222", None),
        ("javascript:alert(1)", None),
        ("https://band.us/band/72376285", None),
    ],
)
def test_canonicalize_post_url(url: str, expected: str | None) -> None:
    assert canonicalize_post_url(url) == expected


def test_parsed_bid_result_fail_closed_validation() -> None:
    with pytest.raises(ValueError):
        ParsedBidResult(is_sold=True, final_sold_price=None, price_source="NONE")
    with pytest.raises(ValueError):
        ParsedBidResult(is_sold=False, final_sold_price=12_000, price_source="NONE")

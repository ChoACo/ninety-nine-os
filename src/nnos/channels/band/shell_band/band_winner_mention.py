"""Post winner acknowledgements to confirmed BAND auction posts (Damine account 1)."""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Literal
from urllib.parse import urlsplit

from nnos.channels.band.bid_parser import BandBidParser, RawBandComment

logger = logging.getLogger(__name__)

DAMINE_MAIN_FEED_URL = "https://www.band.us/band/72376285/post"
DAMINE_UPLOADER_POST_URLS: tuple[str, ...] = (
    "https://www.band.us/band/72376285/member/ILKVHKTMUIHJSKGNDT53ENHKPA%3D%3D%3D%3D%3D%3D/post",
    "https://www.band.us/band/72376285/member/TZYEJM22Q5NYH355HA33ZFM2TM%3D%3D%3D%3D%3D%3D/post",
    "https://www.band.us/band/72376285/member/JFZ2RSN2F7LJQGRVDOYM4RMF7U%3D%3D%3D%3D%3D%3D/post",
    "https://www.band.us/band/72376285/member/QFP3HU2WEQYAIOLVOPWLV2GNKM%3D%3D%3D%3D%3D%3D/post",
    "https://www.band.us/band/72376285/member/RILC3RFS26V5MVSZPBJRRK3K7E%3D%3D%3D%3D%3D%3D/post",
)
DAMINE_MAX_POSTS_PER_UPLOADER = 120
DAMINE_PARALLEL_TABS = 2

_THOUSAND_UNIT_BID_RE = re.compile(
    r"^\s*(?P<num>\d{1,3}(?:\.\d)?)\s*(?:요|원|입찰|입찰요|이요|합니다|할게요|할께요)?\s*[!~.]*\s*$"
)
_KST = timezone(timedelta(hours=9))
_RELATIVE_TIME_TAIL_RE = re.compile(
    r"(?:지금\s*막|방금(?:\s*전)?|\d+\s*(?:초|분|시간|일)\s*전|\d{4}\.\d{1,2}\.\d{1,2}(?:\s*\d{1,2}:\d{2})?)"
)
_ROLE_BADGE_PREFIX_RE = re.compile(r"^(?:공동리더|리더|멤버)\s+")
_CANCEL_WORDS: tuple[str, ...] = ("취소", "패스", "죄송")
_DEFAULT_SELLER_PREFIXES: tuple[str, ...] = ("다미네",)
_SIMPLE_BID_TOKENS: frozenset[str] = frozenset(
    {
        "ㄱ",
        "ㄱㄱ",
        "1",
        "ㅈㅇ",
        "저",
        "저요",
        "ㅁ",
        "손",
        "줄",
        "줄요",
        "줄서요",
        "찜",
        "ㅇ",
        "ㅇㅇ",
        "입찰",
        "참여",
    }
)
_SIMPLE_BID_STRIP_RE = re.compile(r"[\s!~.^❤️♡♥]+")
_POST_PRICE_RE = re.compile(r"(?<!\d)([1-9]\d{0,2}(?:,\d{3})+)(?!\d)")
_BAND_KOREAN_DATE_RE = re.compile(r"(20\d{2})년\s*(\d{1,2})월\s*(\d{1,2})일")
_NOTICE_KEYWORDS: tuple[str, ...] = (
    "마감했습니다",
    "마감합니다",
    "공지사항",
    "입금안내",
    "배송안내",
    "당일 입금부탁",
)


@dataclass(frozen=True, slots=True)
class WinnerMentionTarget:
    post_uid: str
    post_url: str
    title: str
    buyer_nickname: str
    winning_price_krw: int


@dataclass(frozen=True, slots=True)
class WinnerMentionResult:
    post_url: str
    buyer_nickname: str
    winning_price_krw: int
    mention_selected: bool
    status: Literal["POSTED", "SKIPPED", "FAILED", "DRY_RUN"]
    error: str = ""
    amount_token: str = ""
    comment_text: str = ""
    diagnostics: dict[str, Any] = field(default_factory=dict)


def assert_damine_leader_scope(store_profile_id: str, account_id: str) -> None:
    """Hard boundary for the Damine store's account-1 leader operation."""
    if store_profile_id != "damine" or account_id != "default":
        raise PermissionError(
            "낙찰자 @멘션 댓글 등록은 다미네옷가게 계정 1(리더) 전용입니다."
        )


def _price_from_row(row: Mapping[str, Any]) -> int:
    value = row.get("winning_price_krw", row.get("sold_price_krw", 0))
    try:
        return int(value or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


def format_bid_amount_token(winning_price_krw: int) -> str:
    """Format a KRW or thousand-unit bid into Damine's short numeric token (e.g. 12000 -> '12')."""
    price = int(winning_price_krw or 0)
    if price <= 0:
        raise ValueError("낙찰 금액은 0보다 커야 합니다.")
    if price < 1_000:
        return str(price)
    if price % 1_000 == 0:
        return str(price // 1_000)
    return f"{price / 1_000:g}"


def format_winner_mention_comment(buyer_nickname: str, winning_price_krw: int) -> str:
    """Format Damine's compact ``@닉네임 금액`` winner mention without extra text or '원'."""
    nickname = str(buyer_nickname or "").strip().lstrip("@")
    if not nickname:
        raise ValueError("낙찰자 닉네임이 비어 있습니다.")
    return f"@{nickname} {format_bid_amount_token(winning_price_krw)}"


def parse_damine_auction_bid_krw(body: str) -> int | None:
    """Parse both standard KRW bids and Damine thousand-unit shorthand (e.g. '8' -> 8000)."""
    text = _RELATIVE_TIME_TAIL_RE.sub(" ", str(body or "")).strip()
    text = " ".join(text.split())
    if not text:
        return None
    if any(word in text for word in _CANCEL_WORDS):
        return None

    m = _THOUSAND_UNIT_BID_RE.match(text)
    if m is not None:
        raw_num = float(m.group("num"))
        if 2.0 <= raw_num <= 500.0:
            krw = int(round(raw_num * 1_000))
            if krw >= 1_000 and krw % 100 == 0:
                return krw

    return BandBidParser.normalize_bid_amount(text, listed_price_krw=5_000)


def _is_seller_comment(
    comment: RawBandComment,
    seller_keys: set[str],
) -> bool:
    author = str(comment.author or "").strip()
    norm = author.casefold()
    if any(norm.startswith(prefix) for prefix in _DEFAULT_SELLER_PREFIXES):
        return True
    if not author:
        return bool(comment.is_seller_account)
    return norm in seller_keys


def is_simple_bid_comment(body: str) -> bool:
    """Return True for non-numeric shorthand bid comments ('ㄱ', '1', 'ㅈㅇ', '저', 'ㅁ', etc.)."""
    cleaned = _RELATIVE_TIME_TAIL_RE.sub(" ", str(body or "")).strip()
    if not cleaned or any(word in cleaned for word in _CANCEL_WORDS):
        return False
    token = _SIMPLE_BID_STRIP_RE.sub("", cleaned)
    return token in _SIMPLE_BID_TOKENS


def parse_post_starting_price_krw(post_text: str, *, default_krw: int = 5_000) -> int:
    """Extract Damine product starting price (e.g. '5,000') from post card text."""
    for match in _POST_PRICE_RE.finditer(str(post_text or "")):
        raw = int(match.group(1).replace(",", ""))
        if 1_000 <= raw <= 500_000 and raw % 100 == 0:
            return raw
    return int(default_krw)


def extract_band_card_date(card_text: str, *, today_kst: date | None = None) -> date | None:
    """Extract the KST date of a BAND main-feed card from its header timestamp."""
    ref_day = today_kst or datetime.now(_KST).date()
    head = " ".join(str(card_text or "").split())[:120]
    m = _BAND_KOREAN_DATE_RE.search(head)
    if m is not None:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    if re.search(r"(?:지금\s*막|방금|\d+\s*(?:초|분|시간)\s*전)", head):
        return ref_day
    return None


def is_today_band_card_text(card_text: str, *, today_kst: date | None = None) -> bool:
    """Return True if a BAND main-feed card's timestamp header belongs to today (KST)."""
    target_day = today_kst or datetime.now(_KST).date()
    return extract_band_card_date(card_text, today_kst=target_day) == target_day


def is_damine_notice_card_text(card_text: str) -> bool:
    """Return True if a BAND card is a closing/shipping notice rather than a product post."""
    head = " ".join(str(card_text or "").split())[:220]
    return any(kw in head for kw in _NOTICE_KEYWORDS)


def resolve_live_damine_winner(
    comments: Sequence[RawBandComment],
    *,
    seller_identities: Sequence[str] = (),
    allow_seller_bids: bool = False,
    starting_price_krw: int = 5_000,
    expected_comment_count: int = 0,
) -> dict[str, Any]:
    """Resolve highest valid bidder (first-come on tie), or flag ambiguous posts for review."""
    seller_keys = {
        str(identity or "").strip().casefold()
        for identity in seller_identities
        if str(identity or "").strip()
    }
    start_price = max(1_000, int(starting_price_krw or 5_000))
    # (author, bid_krw, seq, body, is_simple)
    active_bids: list[tuple[str, int, int, str, bool]] = []
    candidates: list[dict[str, Any]] = []
    seller_comments: list[str] = []
    non_seller_comment_count = 0
    max_numeric_seen = 0
    simple_after_numeric = False

    for idx, comment in enumerate(comments):
        author = str(comment.author or "").strip()
        body = str(comment.body or "").strip()
        is_seller = _is_seller_comment(comment, seller_keys)
        if is_seller:
            if body:
                seller_comments.append(body)
            if not allow_seller_bids or body.startswith("@"):
                continue
        if not author or not body:
            continue
        non_seller_comment_count += 1
        if any(word in body for word in _CANCEL_WORDS):
            for rev_i in range(len(active_bids) - 1, -1, -1):
                if active_bids[rev_i][0] == author:
                    active_bids.pop(rev_i)
                    break
            continue

        bid_krw = parse_damine_auction_bid_krw(body)
        if bid_krw is not None and bid_krw > 0:
            active_bids.append((author, bid_krw, idx, body, False))
            if bid_krw > max_numeric_seen:
                max_numeric_seen = bid_krw
            candidates.append(
                {
                    "author": author,
                    "body": body,
                    "parsed_bid_krw": bid_krw,
                    "is_simple_bid": False,
                    "suggested_price_krw": bid_krw,
                    "sequence": idx,
                }
            )
            continue

        if is_simple_bid_comment(body):
            if max_numeric_seen > 0:
                simple_after_numeric = True
            active_bids.append((author, start_price, idx, body, True))
            candidates.append(
                {
                    "author": author,
                    "body": body,
                    "parsed_bid_krw": None,
                    "is_simple_bid": True,
                    "suggested_price_krw": max(start_price, max_numeric_seen),
                    "sequence": idx,
                }
            )

    expected_cnt = max(0, int(expected_comment_count or 0))
    comments_incomplete = expected_cnt > len(comments)

    if not active_bids:
        seller_already_mentioned = any("@" in text for text in seller_comments)
        needs_review = False
        review_reason = ""
        if not seller_already_mentioned:
            if expected_cnt > 0 and len(comments) == 0:
                needs_review = True
                review_reason = (
                    f"댓글 배지({expected_cnt}건)가 있으나 댓글 본문을 추출하지 못해 "
                    "수동 낙찰 확인이 필요합니다."
                )
            elif non_seller_comment_count > 0:
                needs_review = True
                review_reason = (
                    f"고객 댓글 {non_seller_comment_count}건이 있으나 입찰 금액을 "
                    "자동 판별하지 못해 수동 낙찰 확인이 필요합니다."
                )
        return {
            "has_winner": False,
            "buyer_nickname": "",
            "winning_price_krw": 0,
            "amount_token": "",
            "already_posted": seller_already_mentioned,
            "needs_review": needs_review,
            "review_reason": review_reason,
            "starting_price_krw": start_price,
            "candidates": candidates,
            "comment_count": len(comments),
            "non_seller_comment_count": non_seller_comment_count,
            "bid_count": 0,
            "tie_detected": False,
            "tied_bidders": [],
            "tie_rule_applied": "",
            "tie_summary": "",
        }

    # Explicit tie-breaking rule: highest bid wins; on equal highest bid,
    # FIRST_COME_FIRST_SERVED (earliest sequence index wins).
    best_author, best_krw, _best_seq, best_body, best_is_simple = max(
        active_bids,
        key=lambda item: (item[1], -item[2]),
    )
    amount_token = format_bid_amount_token(best_krw)
    tied_bidders: list[str] = []
    for bidder_author, bidder_krw, _seq, _b, _s in active_bids:
        if bidder_krw == best_krw and bidder_author not in tied_bidders:
            tied_bidders.append(bidder_author)
    tie_detected = len(tied_bidders) >= 2
    tie_rule_applied = "FIRST_COME_FIRST_SERVED" if tie_detected else ""
    tie_summary = (
        f"동일 최고가({amount_token}) {len(tied_bidders)}명 경합"
        f"({', '.join(tied_bidders)}) → 선착순 1순위 @{best_author} 낙찰"
        if tie_detected
        else ""
    )

    already_posted = any(
        f"@{best_author}" in text or (best_author in text and amount_token in text)
        for text in seller_comments
    )
    # Require manual confirmation whenever a simple-bid token ('ㄱ','1','ㅈㅇ','저','ㅁ')
    # would win OR appeared after a numeric bid, OR when a tie occurs with incomplete comments.
    needs_review = False
    review_reason = ""
    if not already_posted:
        if tie_detected and comments_incomplete:
            needs_review = True
            review_reason = (
                f"동일 최고가({amount_token}) 경합이나 댓글 {len(comments)}/{expected_cnt}건만 "
                "불러와 선착순 수동 확인이 필요합니다."
            )
        elif simple_after_numeric:
            needs_review = True
            review_reason = (
                "숫자 입찰 이후 단순 표기(ㄱ/1/ㅈㅇ/저/ㅁ 등) 댓글이 있어 "
                "수동 낙찰자 선택이 필요합니다."
            )
        elif best_is_simple and len(active_bids) >= 2:
            needs_review = True
            review_reason = (
                "단순 표기(ㄱ/1/ㅈㅇ/저/ㅁ 등) 입찰 댓글이 여러 건 경합 중이라 "
                "수동 낙찰자 확인이 필요합니다."
            )

    return {
        "has_winner": True,
        "buyer_nickname": best_author,
        "winning_price_krw": best_krw,
        "amount_token": amount_token,
        "winning_comment_body": best_body,
        "already_posted": already_posted,
        "needs_review": needs_review,
        "review_reason": review_reason,
        "starting_price_krw": start_price,
        "candidates": candidates,
        "comment_count": len(comments),
        "non_seller_comment_count": non_seller_comment_count,
        "bid_count": len(active_bids),
        "tie_detected": tie_detected,
        "tied_bidders": tied_bidders,
        "tie_rule_applied": tie_rule_applied,
        "tie_summary": tie_summary,
    }


_COMMENT_NOISE_LINES: frozenset[str] = frozenset(
    {
        "공동리더",
        "리더",
        "멤버",
        "답글쓰기",
        "답글",
        "좋아요",
        "표정짓기",
        "댓글쓰기",
        "신고",
        "더보기",
        "댓글 옵션",
        "글 옵션",
        "프로필",
        "프로필 이미지",
    }
)


_DISPLAY_NONE_RE = re.compile(r"display\s*:\s*none", re.IGNORECASE)


def _strip_hidden_comment_nodes(root: Any) -> None:
    """Remove screen-reader (.gSrOnly), avatar badge, and display:none elements before reading text."""
    for sel in (
        ".gSrOnly",
        ".blind",
        ".screen_out",
        "._newProfileIcon",
        '[data-viewname="DProfileImageView"]',
        "script",
        "style",
        '[aria-hidden="true"]',
    ):
        for el in list(root.select(sel)):
            if getattr(el, "attrs", None) is not None:
                el.decompose()
    for el in list(root.find_all(style=True)):
        attrs = getattr(el, "attrs", None)
        if not isinstance(attrs, dict):
            continue
        if _DISPLAY_NONE_RE.search(str(attrs.get("style") or "")):
            el.decompose()


def _extract_comment_from_container(
    container: Any,
    *,
    seller_keys: set[str],
    sequence: int,
) -> RawBandComment | None:
    lines = [
        ln.strip()
        for ln in container.get_text("\n", strip=True).splitlines()
        if ln.strip()
        and ln.strip() not in _COMMENT_NOISE_LINES
        and not _RELATIVE_TIME_TAIL_RE.fullmatch(ln.strip())
    ]
    if len(lines) < 2:
        return None
    author = _ROLE_BADGE_PREFIX_RE.sub("", lines[0]).strip()
    body = _RELATIVE_TIME_TAIL_RE.sub(" ", " ".join(lines[1:])).strip()
    body = " ".join(body.split())
    if not author or not body:
        return None
    return RawBandComment(
        author=author,
        body=body,
        is_seller_account=author.casefold() in seller_keys,
        sequence=sequence,
    )


def expand_all_card_comments(page: Any, card: Any, *, max_clicks: int = 25) -> int:
    """Expand compact '-commentSimple' previews and '이전 댓글 더보기' buttons inside a feed card."""
    clicks = 0
    try:
        has_simple = card.locator(".cComment.-commentSimple").count() > 0
        has_views = (
            card.locator(
                '[data-viewname="DCommentListCollectionView"] [data-viewname="DCommentView"]'
            ).count()
            > 0
        )
        needs_expand = has_simple or not has_views
    except Exception:
        needs_expand = True

    if needs_expand:
        expanded = False
        try:
            toggle = card.locator(
                "button.commentToggle._commentToggleBtn, "
                "button._commentToggleBtn, button._commentCountBtn"
            )
            for idx in range(toggle.count()):
                btn = toggle.nth(idx)
                if btn.is_visible() and btn.is_enabled():
                    try:
                        btn.evaluate("el => el.click()")
                    except Exception:
                        btn.click(timeout=2000)
                    clicks += 1
                    expanded = True
                    try:
                        page.wait_for_timeout(500)
                    except Exception:
                        pass
                    break
        except Exception:
            pass
        if not expanded:
            for label in ("댓글쓰기", "댓글 쓰기"):
                try:
                    btns = card.get_by_role("button", name=label, exact=True)
                    for idx in range(btns.count()):
                        btn = btns.nth(idx)
                        if btn.is_visible() and btn.is_enabled():
                            try:
                                btn.evaluate("el => el.click()")
                            except Exception:
                                btn.click(timeout=2000)
                            clicks += 1
                            expanded = True
                            try:
                                page.wait_for_timeout(500)
                            except Exception:
                                pass
                            break
                    if expanded:
                        break
                except Exception:
                    continue

    more_selectors = (
        'button:has-text("이전 댓글")',
        'a:has-text("이전 댓글")',
        'button:has-text("댓글 더보기")',
        'button:has-text("댓글 모두 보기")',
        "button._moreCommentBtn",
        "._btnMoreComment",
    )
    for _ in range(max_clicks):
        clicked_more = False
        for sel in more_selectors:
            try:
                loc = card.locator(sel)
                if loc.count() > 0 and loc.first.is_visible():
                    btn = loc.first
                    try:
                        btn.evaluate("el => el.click()")
                    except Exception:
                        btn.click(timeout=2000)
                    clicks += 1
                    clicked_more = True
                    try:
                        page.wait_for_timeout(450)
                    except Exception:
                        pass
                    break
            except Exception:
                continue
        if not clicked_more:
            break
    return clicks


def parse_comments_from_comment_view_html(
    html: str,
    *,
    seller_identities: Sequence[str] = (),
) -> list[RawBandComment]:
    """DCommentView-first & time-anchored BeautifulSoup comment extractor for BAND main-feed DOM."""
    from bs4 import BeautifulSoup, Tag

    if not html:
        return []
    soup = BeautifulSoup(str(html), "html.parser")
    root = (
        soup.select_one('[data-viewname="DCommentListCollectionView"]')
        or soup.select_one('[data-viewname="DPostCommentMainView"]')
        or soup
    )
    _strip_hidden_comment_nodes(root)
    seller_keys = {
        str(identity or "").strip().casefold()
        for identity in seller_identities
        if str(identity or "").strip()
    }

    # Primary: explicit BAND comment view containers ([data-viewname="DCommentView"]).
    comment_views = root.select('[data-viewname="DCommentView"]')
    if comment_views:
        comments: list[RawBandComment] = []
        for view in comment_views:
            parsed = _extract_comment_from_container(
                view,
                seller_keys=seller_keys,
                sequence=len(comments),
            )
            if parsed is not None:
                comments.append(parsed)
        if comments:
            return comments

    # Fallback: locate every leaf relative-time node ('12분 전', '방금', '<time>', etc.).
    time_nodes: list[Tag] = []
    for node in root.find_all(["time", "span", "em", "p", "a", "div"]):
        if not isinstance(node, Tag):
            continue
        if node.find(["time"]):
            continue
        txt = " ".join(node.get_text(" ", strip=True).split())
        if not txt or len(txt) > 32:
            continue
        if _RELATIVE_TIME_TAIL_RE.fullmatch(txt):
            child_match = any(
                isinstance(ch, Tag)
                and _RELATIVE_TIME_TAIL_RE.fullmatch(" ".join(ch.get_text(" ", strip=True).split()))
                for ch in node.find_all(recursive=False)
            )
            if not child_match:
                time_nodes.append(node)

    comments = []
    seen_containers: set[int] = set()
    for tnode in time_nodes:
        cur = tnode.parent
        best: Tag | None = None
        for _ in range(7):
            if not isinstance(cur, Tag) or cur is root:
                break
            full_txt = cur.get_text("\n", strip=True)
            if "표정짓기" in full_txt or "댓글을 남겨주세요" in full_txt:
                break
            time_hits = len(_RELATIVE_TIME_TAIL_RE.findall(full_txt))
            if time_hits > 1:
                break
            lines = [
                ln.strip()
                for ln in full_txt.splitlines()
                if ln.strip()
                and ln.strip() not in _COMMENT_NOISE_LINES
                and not _RELATIVE_TIME_TAIL_RE.fullmatch(ln.strip())
            ]
            if len(lines) >= 2:
                best = cur
            cur = cur.parent
        if best is None or id(best) in seen_containers:
            continue
        seen_containers.add(id(best))
        parsed = _extract_comment_from_container(
            best,
            seller_keys=seller_keys,
            sequence=len(comments),
        )
        if parsed is not None:
            comments.append(parsed)
    return comments


def extract_live_winner_from_scope(
    scope: Any,
    *,
    seller_identities: Sequence[str] = (),
    allow_seller_bids: bool = False,
    starting_price_krw: int = 5_000,
    expected_comment_count: int = 0,
) -> dict[str, Any]:
    """Read the expanded comment collection from a BAND post card or page and resolve winner."""
    html = ""
    for selector in (
        '[data-viewname="DPostCommentMainView"]',
        '[data-viewname="DCommentListCollectionView"]',
    ):
        try:
            loc = scope.locator(selector)
            if loc.count() > 0:
                html = loc.first.inner_html()
                if html and "DCommentListCollectionView" in html:
                    break
        except Exception:
            continue
    if not html:
        try:
            html = scope.inner_html()
        except Exception:
            try:
                html = scope.content()
            except Exception:
                html = ""

    comments = parse_comments_from_comment_view_html(
        html,
        seller_identities=seller_identities,
    )
    if not comments:
        comments = BandBidParser.extract_comments_from_expanded_card_html(
            html,
            seller_identities=seller_identities,
        )

    result = resolve_live_damine_winner(
        comments,
        seller_identities=seller_identities,
        allow_seller_bids=allow_seller_bids,
        starting_price_krw=starting_price_krw,
        expected_comment_count=expected_comment_count,
    )
    result["extracted_comments"] = [
        {"author": c.author, "body": c.body} for c in comments[:12]
    ]
    if not result.get("has_winner") and html:
        result["debug_comment_html"] = " ".join(html.split())[:600]
    return result


def extract_live_winner_from_post_page(
    page: Any,
    *,
    seller_identities: Sequence[str] = (),
    allow_seller_bids: bool = False,
) -> dict[str, Any]:
    """Backwards-compatible alias for extracting the live winner from a page or card."""
    return extract_live_winner_from_scope(
        page,
        seller_identities=seller_identities,
        allow_seller_bids=allow_seller_bids,
    )


def build_winner_mention_targets(
    rows: Sequence[Mapping[str, Any]],
) -> tuple[WinnerMentionTarget, ...]:
    """Build mention targets from confirmed rows with a known buyer and price."""
    from nnos.services.band_settlement_service import extract_winner_nickname

    targets: list[WinnerMentionTarget] = []
    for row in rows:
        status = str(row.get("status_label") or "")
        if not (
            row.get("confirmed")
            or row.get("is_sold")
            or status in {"낙찰 확정", "판매확정 완료"}
        ):
            continue
        price = _price_from_row(row)
        if price <= 0:
            continue
        nickname = extract_winner_nickname(
            str(row.get("comments_summary") or row.get("winning_or_last_comment") or ""),
            sold_price_krw=price,
            explicit_buyer=str(
                row.get("buyer_nickname") or row.get("explicit_buyer") or ""
            ),
        )
        if nickname == "미확인 낙찰자":
            continue
        targets.append(
            WinnerMentionTarget(
                post_uid=str(row.get("post_uid") or ""),
                post_url=str(row.get("post_url") or ""),
                title=str(row.get("title") or row.get("matched_sku_title") or "상품명 미상"),
                buyer_nickname=nickname,
                winning_price_krw=price,
            )
        )
    return tuple(targets)


def _first_visible_editor(scope: Any) -> Any:
    selectors = (
        '[data-viewname="DPostCommentMainView"] textarea',
        '[data-viewname="DPostCommentMainView"] [contenteditable="true"]',
        'textarea[placeholder*="댓글"]',
        '[contenteditable="true"][placeholder*="댓글"]',
        '[contenteditable="true"][aria-label*="댓글"]',
        '[data-placeholder*="댓글"]',
        "textarea",
        '[contenteditable="true"]',
    )
    for selector in selectors:
        matches = scope.locator(selector)
        for index in range(matches.count()):
            editor = matches.nth(index)
            if editor.is_visible() and editor.is_enabled():
                return editor
    raise RuntimeError("밴드 댓글 입력창을 찾을 수 없습니다.")


def _ensure_comment_editor_visible(page: Any, scope: Any) -> Any:
    """Return the visible comment editor inside ``scope``, clicking '댓글쓰기' only if collapsed."""
    try:
        return _first_visible_editor(scope)
    except RuntimeError:
        pass
    for label in ("댓글쓰기", "댓글 쓰기"):
        try:
            btns = scope.get_by_role("button", name=label, exact=True)
            for idx in range(btns.count()):
                btn = btns.nth(idx)
                if btn.is_visible() and btn.is_enabled():
                    btn.click()
                    try:
                        page.wait_for_timeout(500)
                    except Exception:
                        pass
                    return _first_visible_editor(scope)
        except Exception:
            continue
    return _first_visible_editor(scope)


_MENTION_POPUP_CONTAINER_SELECTORS: tuple[str, ...] = (
    ".mention_target_wrap._mentionTargetList",
    "._mentionTargetList",
    "ul._targetMentionUl",
    ".lyAutoComplete._mentionListParent",
    ".lyAutoComplete",
    ".mentions-autocomplete-list",
    "[role='listbox']",
    ".mentionLayer",
    ".mentionList",
    ".cMentionList",
    ".uMentionList",
    ".lyMention",
    ".ly_mention",
    ".suggestList",
    ".autocomplete",
    ".autoComplete",
    '[data-viewname*="Mention"]',
    '[data-viewname*="Suggest"]',
)

_MENTION_POPUP_ITEM_SELECTORS: tuple[str, ...] = (
    "ul._targetMentionUl li",
    "._mentionTargetList li",
    ".lyAutoComplete li",
    "ul._targetMentionUl button, ul._targetMentionUl a",
    ".mentions-autocomplete-list li",
    ".mentions-autocomplete-list button",
    ".mentions-autocomplete-list a",
    "[role='listbox'] [role='option']",
    "[role='option']",
    ".mentionLayer li, .mentionLayer button, .mentionLayer a",
    ".mentionList li, .mentionList button, .mentionList a",
    ".cMentionList li, .uMentionList li, .lyMention li, .ly_mention li",
    ".suggestList li, .suggestList button",
    ".autocomplete li, .autoComplete li",
    '[data-viewname*="Mention"] li',
    '[data-viewname*="Mention"] button',
    '[data-viewname*="Mention"] a',
    '[data-viewname*="Suggest"] li, [data-viewname*="Suggest"] button',
)


def _click_mention_option(option: Any) -> bool:
    """Reliably click a visible BAND @mention autocomplete option without blur race."""
    try:
        option.scroll_into_view_if_needed()
    except Exception:
        pass
    try:
        option.click(timeout=3000)
        return True
    except TypeError:
        option.click()
        return True
    except Exception:
        pass
    try:
        option.evaluate(
            """el => {
                el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true }));
                el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true }));
                el.click();
            }"""
        )
        return True
    except Exception:
        return False


def _scroll_mention_popup(page: Any, *, step_px: int = 200) -> bool:
    """Scroll a visible @mention autocomplete popup container down to reveal more members."""
    try:
        return bool(
            page.evaluate(
                """([selectors, step]) => {
                    for (const sel of selectors) {
                        const nodes = document.querySelectorAll(sel);
                        for (const el of nodes) {
                            if (!(el.offsetWidth || el.offsetHeight)) continue;
                            const maxScroll = el.scrollHeight - el.clientHeight;
                            if (maxScroll > 2 && el.scrollTop < maxScroll - 2) {
                                const before = el.scrollTop;
                                el.scrollTop = Math.min(maxScroll, el.scrollTop + step);
                                if (el.scrollTop > before) return true;
                            }
                        }
                    }
                    return false;
                }""",
                [list(_MENTION_POPUP_CONTAINER_SELECTORS), int(step_px)],
            )
        )
    except Exception:
        return False


def _select_mention_suggestion(page: Any, nickname: str) -> bool:
    """Click an exact nickname strictly inside a visible BAND @mention autocomplete popup."""
    clean_nick = str(nickname or "").strip().lstrip("@")
    if not clean_nick:
        return False

    for selector in _MENTION_POPUP_ITEM_SELECTORS:
        options = page.locator(selector)
        for index in range(options.count()):
            option = options.nth(index)
            if not option.is_visible():
                continue
            text = " ".join(option.inner_text().split()).lstrip("@")
            if text == clean_nick or text.startswith(f"{clean_nick} "):
                if _click_mention_option(option):
                    return True

    # Secondary check: exact text match STRICTLY inside a visible mention popup container
    # (never fall back to arbitrary page links, comment previews, or profile anchors).
    for container_sel in _MENTION_POPUP_CONTAINER_SELECTORS:
        containers = page.locator(container_sel)
        for c_idx in range(containers.count()):
            container = containers.nth(c_idx)
            if not container.is_visible():
                continue
            for label in (clean_nick, f"@{clean_nick}"):
                matches = container.get_by_text(label, exact=True)
                for index in range(matches.count()):
                    match = matches.nth(index)
                    if not match.is_visible():
                        continue
                    if _click_mention_option(match):
                        return True
    return False


def _wait_and_select_mention(
    page: Any,
    nickname: str,
    *,
    attempts: int = 20,
    interval_ms: int = 200,
    max_scroll_steps: int = 6,
) -> bool:
    scrolls_done = 0
    for attempt in range(max(1, attempts)):
        if _select_mention_suggestion(page, nickname):
            return True
        if attempt >= 3 and scrolls_done < max_scroll_steps:
            if _scroll_mention_popup(page):
                scrolls_done += 1
        try:
            page.wait_for_timeout(interval_ms)
        except Exception:
            break
    return False


def _verify_mention_tag_inserted(
    page: Any,
    scope: Any,
    editor: Any,
    nickname: str,
) -> bool:
    """Verify BAND actually attached a real @mention tag in DOM (not plain text)."""
    clean_nick = str(nickname or "").strip().lstrip("@")
    if not clean_nick:
        return False

    evaluate_fn = getattr(editor, "evaluate", None)
    if callable(evaluate_fn):
        try:
            verified = evaluate_fn(
                """(el, nick) => {
                    const norm = s =>
                        String(s || '').replace(/\\s+/g, ' ').trim().replace(/^@+/, '');
                    const target = norm(nick);
                    const root =
                        el.closest('.mentions-input-box')
                        || el.closest('form')
                        || el.closest('[data-viewname="DPostCommentMainView"]')
                        || el.parentElement
                        || document;
                    const mirrorSelectors = [
                        '.mentions strong',
                        '.mentions b',
                        '.mentions span[data-mention]',
                        '.mentions [class*="mention" i]',
                        '[data-mention]',
                        '[data-member-no]',
                        'strong[class*="mention" i]',
                        'span[class*="mention" i]',
                    ];
                    for (const sel of mirrorSelectors) {
                        const nodes = root.querySelectorAll(sel);
                        for (const node of nodes) {
                            const txt = norm(node.textContent || node.innerText || '');
                            if (
                                txt === target
                                || txt.startsWith(target + ' ')
                                || txt.includes(target)
                            ) {
                                return true;
                            }
                        }
                    }
                    if (el.isContentEditable) {
                        const inlineNodes = el.querySelectorAll('strong, b, span, a, mark');
                        for (const node of inlineNodes) {
                            const txt = norm(node.textContent || node.innerText || '');
                            if (txt === target || txt.startsWith(target + ' ')) {
                                return true;
                            }
                        }
                    }
                    const hiddenInputs = root.querySelectorAll(
                        'input[name*="mention" i], input[data-mention], textarea[data-mention]'
                    );
                    for (const inp of hiddenInputs) {
                        if (String(inp.value || '').includes(target)) {
                            return true;
                        }
                    }
                    return false;
                }""",
                clean_nick,
            )
            if isinstance(verified, bool):
                return verified
        except Exception as exc:
            logger.debug("Mention DOM verify via editor.evaluate failed: %s", exc)
            return False

    # Lightweight mock fallback when editor does not implement .evaluate()
    locator_fn = getattr(scope, "locator", None)
    if callable(locator_fn):
        try:
            mirror = locator_fn(".mentions strong, .mentions b, [data-mention]")
            if mirror.count() > 0:
                for idx in range(mirror.count()):
                    txt = " ".join(str(mirror.nth(idx).inner_text() or "").split()).lstrip("@")
                    if clean_nick in txt:
                        return True
                return False
        except Exception:
            pass
    return True


def _type_mention_query(editor: Any, query: str, *, delay: int = 55) -> None:
    """Type '@' + member query and emit a trusted Shift keyup for BAND's _use_keyup_event."""
    clean_query = str(query or "").strip().lstrip("@")
    try:
        editor.click()
    except Exception:
        pass
    try:
        editor.type("@", delay=40)
        if clean_query:
            editor.type(clean_query, delay=delay)
    except Exception:
        editor.fill(f"@{clean_query}")
    # Playwright's insertText for Hangul/IME characters does not emit a trusted keyup event,
    # which BAND's textarea._use_keyup_event requires to populate ul._targetMentionUl.
    try:
        editor.press("Shift")
    except Exception:
        pass


def _collect_mention_diagnostics(page: Any) -> dict[str, Any]:
    """Capture lightweight DOM clues when @mention popup selection fails."""
    try:
        info = page.evaluate(
            """() => {
                const nodes = Array.from(document.querySelectorAll(
                    '.mentions-autocomplete-list, .mentions-autocomplete-list li, [role="listbox"], [role="option"], [class*="mention" i], '
                    + '[class*="suggest" i], [data-viewname*="Mention" i]'
                ));
                return nodes.slice(0, 8).map(el => ({
                    tag: el.tagName,
                    cls: (el.className || '').toString().slice(0, 80),
                    viewname: el.getAttribute('data-viewname') || '',
                    visible: !!(el.offsetWidth || el.offsetHeight),
                    text: (el.innerText || '').trim().slice(0, 80),
                }));
            }"""
        )
        return {"mention_dom_candidates": info}
    except Exception:
        return {}


def _comment_submit_button(page: Any, editor: Any, *, scope: Any | None = None) -> Any:
    form = editor.locator("xpath=ancestor::form[1]")
    scopes: list[Any] = []
    if form.count():
        scopes.append(form.first)
    if scope is not None and scope is not page:
        scopes.append(scope)
    scopes.append(page)
    for label in ("보내기", "등록", "댓글 등록", "게시"):
        for candidate_scope in scopes:
            buttons = candidate_scope.get_by_role("button", name=label, exact=True)
            for index in range(buttons.count()):
                button = buttons.nth(index)
                if button.is_visible() and button.is_enabled():
                    return button
    for selector in (
        'button[type="submit"]',
        'button[aria-label*="보내기"]',
        'button[aria-label*="등록"]',
        ".btnSubmit",
        "._sendBtn",
    ):
        for candidate_scope in scopes:
            buttons = candidate_scope.locator(selector)
            for index in range(buttons.count()):
                button = buttons.nth(index)
                if button.is_visible() and button.is_enabled():
                    return button
    raise RuntimeError("밴드 댓글 등록 버튼을 찾을 수 없습니다.")


def _clear_editor(editor: Any) -> None:
    try:
        editor.click()
        editor.press("Control+A")
        editor.press("Backspace")
    except Exception:
        try:
            editor.fill("")
        except Exception:
            pass


def _editor_text_value(editor: Any) -> str:
    try:
        val = editor.input_value()
        if isinstance(val, str):
            return val
    except Exception:
        pass
    try:
        txt = editor.inner_text()
        if isinstance(txt, str):
            return txt
    except Exception:
        pass
    return ""


def _submit_mention_within_scope(
    page: Any,
    scope: Any,
    target: WinnerMentionTarget,
    *,
    require_mention_tag: bool = True,
    dry_run: bool = False,
    skip_if_already_posted: bool = False,
    seller_identities: Sequence[str] = (),
    max_attempts: int = 3,
) -> WinnerMentionResult:
    """Type ``@닉네임 금액`` inside ``scope`` (main feed card or post page) and submit."""
    mention_selected = False
    amount_token = format_bid_amount_token(target.winning_price_krw)
    comment_text = format_winner_mention_comment(
        target.buyer_nickname, target.winning_price_krw
    )
    clean_nick = str(target.buyer_nickname or "").strip().lstrip("@")
    try:
        if skip_if_already_posted:
            live = extract_live_winner_from_scope(
                scope, seller_identities=seller_identities
            )
            if live.get("already_posted"):
                return WinnerMentionResult(
                    target.post_url,
                    target.buyer_nickname,
                    target.winning_price_krw,
                    False,
                    "SKIPPED",
                    "이미 낙찰 댓글이 등록되어 있어 건너뛰었습니다.",
                    amount_token=amount_token,
                    comment_text=comment_text,
                )

        editor = _ensure_comment_editor_visible(page, scope)
        try:
            editor.scroll_into_view_if_needed()
        except Exception:
            pass

        # Build progressive query strategies across retries:
        # 1) full nickname, 2) first token (if spaces) or 2-3 char prefix (with popup scroll),
        # 3) slower full nickname retry.
        query_plan: list[tuple[str, int, int]] = [(clean_nick, 55, 18)]
        if " " in clean_nick:
            first_token = clean_nick.split()[0]
            if first_token and first_token != clean_nick:
                query_plan.append((first_token, 55, 18))
        elif len(clean_nick) >= 3:
            prefix = clean_nick[:2]
            if prefix != clean_nick:
                query_plan.append((prefix, 65, 20))
        query_plan.append((clean_nick, 80, 22))
        attempts_to_run = query_plan[: max(1, int(max_attempts or 3))]

        last_fail_reason = "밴드 @멘션 태그 자동완성을 선택하지 못해 등록을 중단했습니다."
        for attempt_idx, (query_text, type_delay, poll_attempts) in enumerate(attempts_to_run):
            if attempt_idx > 0:
                try:
                    page.wait_for_timeout(550)
                except Exception:
                    pass
                editor = _ensure_comment_editor_visible(page, scope)
            _clear_editor(editor)
            _type_mention_query(editor, query_text, delay=type_delay)

            clicked = _wait_and_select_mention(
                page,
                clean_nick,
                attempts=poll_attempts,
                interval_ms=200,
                max_scroll_steps=8,
            )
            if not clicked:
                last_fail_reason = "밴드 @멘션 태그 자동완성을 선택하지 못해 등록을 중단했습니다."
                continue

            try:
                page.wait_for_timeout(250)
            except Exception:
                pass
            editor = _first_visible_editor(scope)
            if not require_mention_tag or _verify_mention_tag_inserted(
                page, scope, editor, clean_nick
            ):
                mention_selected = True
                break
            last_fail_reason = (
                "밴드 @멘션 자동완성 클릭 후 실제 멘션 태그가 입력창에 반영되지 않아 "
                "평문 등록을 차단했습니다."
            )

        if require_mention_tag and not mention_selected:
            diag = _collect_mention_diagnostics(page)
            diag["attempts"] = len(attempts_to_run)
            _clear_editor(editor)
            return WinnerMentionResult(
                target.post_url,
                target.buyer_nickname,
                target.winning_price_krw,
                False,
                "FAILED",
                last_fail_reason,
                amount_token=amount_token,
                comment_text=comment_text,
                diagnostics=diag,
            )

        editor = _first_visible_editor(scope)
        editor.press("End")
        current_text = _editor_text_value(editor)
        suffix = amount_token if current_text.endswith(" ") else f" {amount_token}"
        editor.type(suffix, delay=30)

        if dry_run:
            _clear_editor(editor)
            return WinnerMentionResult(
                target.post_url,
                target.buyer_nickname,
                target.winning_price_krw,
                mention_selected,
                "DRY_RUN",
                amount_token=amount_token,
                comment_text=comment_text,
            )

        submit_btn = _comment_submit_button(page, editor, scope=scope)
        submit_btn.click()
        try:
            page.wait_for_timeout(900)
        except Exception:
            pass

        # Verify submission actually cleared the editor (or appeared in DOM) on real
        # Playwright pages; prevents false "POSTED" when a click is swallowed by BAND UI.
        if hasattr(page, "main_frame"):
            def _is_submitted() -> bool:
                try:
                    remaining = _editor_text_value(editor).strip()
                    if not remaining:
                        return True
                except Exception:
                    return True
                try:
                    live_after = extract_live_winner_from_scope(
                        scope, seller_identities=seller_identities
                    )
                    if live_after.get("already_posted"):
                        return True
                except Exception:
                    pass
                return False

            if not _is_submitted():
                logger.warning(
                    "BAND winner comment editor still non-empty after first submit click "
                    "(%s); retrying submit once.",
                    target.post_url,
                )
                try:
                    _comment_submit_button(page, editor, scope=scope).click()
                    page.wait_for_timeout(900)
                except Exception:
                    pass
                if not _is_submitted():
                    return WinnerMentionResult(
                        target.post_url,
                        target.buyer_nickname,
                        target.winning_price_krw,
                        mention_selected,
                        "FAILED",
                        "댓글 등록 버튼 클릭 후 전송 완료가 확인되지 않아 수동 확인으로 전환했습니다.",
                        amount_token=amount_token,
                        comment_text=comment_text,
                    )

        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            mention_selected,
            "POSTED",
            amount_token=amount_token,
            comment_text=comment_text,
        )
    except Exception as exc:
        logger.warning("BAND winner comment failed for %s", target.post_url, exc_info=True)
        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            mention_selected,
            "FAILED",
            f"{type(exc).__name__}: {exc}",
            amount_token=amount_token,
            comment_text=comment_text,
        )


def post_winner_mention_in_card(
    page: Any,
    card: Any,
    target: WinnerMentionTarget,
    *,
    require_mention_tag: bool = True,
    dry_run: bool = False,
    skip_if_already_posted: bool = False,
    seller_identities: Sequence[str] = (),
    max_attempts: int = 3,
) -> WinnerMentionResult:
    """Post ``@닉네임 금액`` directly inside a post card on BAND's main all-posts feed."""
    return _submit_mention_within_scope(
        page,
        card,
        target,
        require_mention_tag=require_mention_tag,
        dry_run=dry_run,
        skip_if_already_posted=skip_if_already_posted,
        seller_identities=seller_identities,
        max_attempts=max_attempts,
    )


def post_winner_mention_comment(
    page: Any,
    target: WinnerMentionTarget,
    *,
    require_mention_tag: bool = True,
    dry_run: bool = False,
    skip_if_already_posted: bool = False,
    seller_identities: Sequence[str] = (),
    already_loaded: bool = False,
    max_attempts: int = 3,
) -> WinnerMentionResult:
    """Navigate to one post URL, select the real BAND @mention tag, append amount, and post."""
    parts = urlsplit(target.post_url)
    if (
        parts.scheme not in {"http", "https"}
        or (parts.hostname or "").casefold() not in {"band.us", "www.band.us"}
    ):
        return WinnerMentionResult(
            target.post_url,
            target.buyer_nickname,
            target.winning_price_krw,
            False,
            "FAILED",
            "ValueError: 밴드 게시물 URL이 올바르지 않습니다.",
        )
    if not already_loaded:
        page.goto(target.post_url, wait_until="domcontentloaded")
    try:
        page.wait_for_selector(
            '[data-viewname="DPostCommentMainView"], textarea, button:has-text("댓글쓰기")',
            timeout=6500,
        )
    except Exception:
        pass
    try:
        page.wait_for_timeout(700)
    except Exception:
        pass
    try:
        expand_all_card_comments(page, page)
    except Exception:
        pass
    return _submit_mention_within_scope(
        page,
        page,
        target,
        require_mention_tag=require_mention_tag,
        dry_run=dry_run,
        skip_if_already_posted=skip_if_already_posted,
        seller_identities=seller_identities,
        max_attempts=max_attempts,
    )


def _default_page_poster(
    target: WinnerMentionTarget, *, background: bool
) -> WinnerMentionResult:
    from nnos.channels.band.shell_band.band_accounts import BandAccounts
    from nnos.channels.band.shell_band.band_session import acquire_band_page

    accounts = BandAccounts()
    account = next((item for item in accounts.load() if item.id == "default"), None)
    if account is None:
        raise RuntimeError("밴드 계정 1 프로필을 찾을 수 없습니다.")
    session = accounts.session(account)
    from playwright.sync_api import sync_playwright

    with session.on_demand(background=background) as state:
        if not state.get("connected"):
            raise RuntimeError("밴드 계정 1 전용 Chrome 연결을 확인하지 못했습니다.")
        with sync_playwright() as playwright:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            try:
                page = acquire_band_page(browser.contexts[0], target.post_url)
                page.set_default_timeout(15_000)
                return post_winner_mention_comment(page, target)
            finally:
                browser.close()


def post_winner_mentions_batch(
    targets: Sequence[WinnerMentionTarget],
    *,
    store_profile_id: str,
    account_id: str = "default",
    page_poster: Callable[[WinnerMentionTarget], WinnerMentionResult] | None = None,
    background: bool = False,
) -> tuple[WinnerMentionResult, ...]:
    """Post sequentially after validating the immutable store/account boundary."""
    assert_damine_leader_scope(store_profile_id, account_id)
    results: list[WinnerMentionResult] = []
    for target in targets:
        try:
            result = (
                page_poster(target)
                if page_poster is not None
                else _default_page_poster(target, background=background)
            )
            results.append(result)
        except Exception as exc:
            results.append(
                WinnerMentionResult(
                    target.post_url,
                    target.buyer_nickname,
                    target.winning_price_krw,
                    False,
                    "FAILED",
                    f"{type(exc).__name__}: {exc}",
                )
            )
    return tuple(results)


__all__ = [
    "DAMINE_MAIN_FEED_URL",
    "DAMINE_MAX_POSTS_PER_UPLOADER",
    "DAMINE_PARALLEL_TABS",
    "DAMINE_UPLOADER_POST_URLS",
    "WinnerMentionResult",
    "WinnerMentionTarget",
    "assert_damine_leader_scope",
    "build_winner_mention_targets",
    "expand_all_card_comments",
    "extract_band_card_date",
    "extract_live_winner_from_post_page",
    "extract_live_winner_from_scope",
    "format_bid_amount_token",
    "is_damine_notice_card_text",
    "is_simple_bid_comment",
    "is_today_band_card_text",
    "parse_post_starting_price_krw",
    "format_winner_mention_comment",
    "parse_damine_auction_bid_krw",
    "post_winner_mention_comment",
    "post_winner_mention_in_card",
    "post_winner_mentions_batch",
    "resolve_live_damine_winner",
]

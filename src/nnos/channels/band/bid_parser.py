"""Naver Band highest-bid comment parser (Layer 3).

PR-3.2 turns the expanded ``DCommentListCollectionView`` of a seller's own post
into a conservative sale decision:

* seller-authored comments never bid;
* a bid followed immediately by ``취소``/``패스``/``죄송`` from the same author
  is withdrawn;
* phone numbers, bank accounts, clothing sizes, clock times, dates, and
  ordinals are masked before any price extraction;
* Korean secondhand price slang (``1만2천``, ``만오천``, ``1.2``) is normalized
  to an integer KRW amount in ``[min_bid_krw, max_bid_krw]`` with 100-KRW steps;
* ordinary questions (``실측 문의``, ``총장 몇cm인가요?``) never produce a false
  ``is_sold=True``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from bs4 import BeautifulSoup, Tag

from nnos.channels.band.selectors import (
    COMMENT_AUTHOR_SELECTORS,
    COMMENT_BODY_SELECTORS,
    COMMENT_COLLECTION_SELECTOR,
    COMMENT_ITEM_SELECTORS,
    DCOMMENT_LIST_COLLECTION_VIEW_NAME,
)

DEFAULT_MIN_BID_KRW = 1_000
DEFAULT_MAX_BID_KRW = 2_000_000
BID_STEP_KRW = 100

PriceSource = Literal["HIGHEST_BID", "FIXED_CLAIM_FALLBACK", "NONE"]

_CANCEL_KEYWORDS: tuple[str, ...] = ("취소", "패스", "죄송")
_CLAIM_PATTERN = re.compile(
    r"구매|찜|저요|참여|입금|택포|줄(?:게|께|래|수)"
    r"|(?<![가-힣A-Za-z0-9])줄(?![가-힣A-Za-z0-9])"
)
_AUTHOR_NOISE: frozenset[str] = frozenset(
    {
        "공동리더",
        "리더",
        "멤버",
        "프로필",
        "프로필 이미지",
        "profile",
        "profile image",
    }
)
_KOREAN_DIGITS: dict[str, int] = {
    "일": 1,
    "이": 2,
    "삼": 3,
    "사": 4,
    "오": 5,
    "육": 6,
    "칠": 7,
    "팔": 8,
    "구": 9,
}
_UNIT_VALUES: dict[str, int] = {"백": 100, "천": 1_000, "만": 10_000}

_PHONE_RE = re.compile(r"(?<![\d-])0\d{1,2}[-.\s]?\d{3,4}[-.\s]?\d{4}(?![\d-])")
_GROUPED_ACCOUNT_RE = re.compile(r"(?<![\d-])\d{2,6}-\d{2,6}-\d{2,7}(?![\d-])")
_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{10,}(?!\d)")
_DATE_RE = re.compile(r"(?<!\d)\d{4}\s*[./-]\s*\d{1,2}\s*[./-]\s*\d{1,2}(?!\d)")
_CLOCK_RE = re.compile(r"(?<!\d)\d{1,2}\s*:\s*\d{2}(?!\d)")
_SIZE_RANGE_RE = re.compile(
    r"(?<!\d)\d{2,3}(?:\s*[/,\-]\s*\d{2,3})+\s*(?:사이즈|호|cm|센티?|인치)(?!\d)",
    re.IGNORECASE,
)
_SIZE_SINGLE_RE = re.compile(
    r"(?<!\d)\d{2,3}\s*(?:사이즈|호|cm|센티?|인치)(?!\d)",
    re.IGNORECASE,
)
_SIZE_PREFIX_RE = re.compile(
    r"(?:사이즈|size)\s*[:：]?\s*\d{2,3}(?:\s*[/,\-]\s*\d{2,3})*",
    re.IGNORECASE,
)
_MEASUREMENT_RE = re.compile(
    r"(?:총장|총길이|기장|어깨|가슴|허리|밑단|소매|팔길이)\s*[:：]?\s*"
    r"\d{2,3}(?:\s*(?:cm|센티?|인치))?(?!\d)",
    re.IGNORECASE,
)
_TEMPORAL_RE = re.compile(r"(?<!\d)\d{1,4}\s*(?:시|월|일|번|년|분|초|주)(?!\d)")
_QUANTITY_RE = re.compile(r"(?<!\d)\d{1,3}\s*(?:개|명|벌|장|켤레|프로|%)(?!\d)")
_UNIT_EXPRESSION_RE = re.compile(
    r"(?<![0-9일이삼사오육칠팔구십])"
    r"(?:(?P<num>\d+(?:\.\d+)?|[일이삼사오육칠팔구십]+)\s*)?"
    r"(?P<unit>만|천|백)"
    r"(?=\s|$|원|,|\.|[!?~)\]}]|[일이삼사오육칠팔구십]|\d)"
)
_PLAIN_NUMBER_RE = re.compile(r"(?<!\d)(?P<num>\d+(?:\.\d+)?)(?!\d)")


@dataclass(frozen=True, slots=True)
class RawBandComment:
    """One rendered comment from an expanded BAND card."""

    author: str
    body: str
    is_seller_account: bool = False
    sequence: int = 0
    author_profile_url: str = ""

    def __post_init__(self) -> None:
        if self.sequence < 0:
            raise ValueError("RawBandComment.sequence must be >= 0")


@dataclass(frozen=True, slots=True)
class ParsedBidResult:
    """Conservative highest-bid resolution for a single BAND post."""

    is_sold: bool
    final_sold_price: int | None
    price_source: PriceSource
    winning_bidder_name: str = ""
    winning_comment_text: str = ""
    valid_bid_count: int = 0
    cancelled_bid_count: int = 0
    comments_considered: int = 0

    def __post_init__(self) -> None:
        if self.is_sold:
            if self.final_sold_price is None:
                raise ValueError("A sold result requires final_sold_price")
            if self.final_sold_price < 0:
                raise ValueError("final_sold_price must be >= 0 KRW")
            if self.price_source == "NONE":
                raise ValueError("A sold result cannot use price_source='NONE'")
        else:
            if self.final_sold_price is not None:
                raise ValueError("An unsold result must not carry final_sold_price")
            if self.price_source != "NONE":
                raise ValueError("An unsold result must use price_source='NONE'")
        if self.valid_bid_count < 0 or self.cancelled_bid_count < 0:
            raise ValueError("Bid counters must be >= 0")


@dataclass(frozen=True, slots=True)
class _BidCandidate:
    amount_krw: int
    author: str
    body: str
    sequence: int


@dataclass(frozen=True, slots=True)
class _UnitPart:
    amount: Decimal
    start: int
    end: int


class BandBidParser:
    """Stateless parser/resolver for BAND comment auctions."""

    @staticmethod
    def extract_comments_from_expanded_card_html(
        article_html: str,
        *,
        seller_identities: Iterable[str] = (),
    ) -> list[RawBandComment]:
        """Extract author/body pairs from an expanded ``DCommentListCollectionView``.

        The parser intentionally scopes itself to the comment collection. A
        collapsed snapshot (the production ``band_my_posts_dom.html`` fixture)
        therefore returns an empty list instead of inferring a sale from an
        unrelated ``.count`` badge elsewhere on the page.
        """

        soup = BeautifulSoup(str(article_html or ""), "html.parser")
        collection = soup.select_one(COMMENT_COLLECTION_SELECTOR)
        if collection is None:
            collection = soup.select_one(
                f'[data-viewname="{DCOMMENT_LIST_COLLECTION_VIEW_NAME}"]'
            )
        if collection is None:
            return []

        seller_keys = {
            normalized
            for identity in seller_identities
            if (normalized := _normalize_identity(identity))
        }
        comments: list[RawBandComment] = []
        for node in _comment_item_nodes(collection):
            author, profile_url = _extract_author(node)
            body = _extract_body(node, author)
            if not author and not body:
                continue
            comments.append(
                RawBandComment(
                    author=author,
                    body=body,
                    is_seller_account=bool(author)
                    and _normalize_identity(author) in seller_keys,
                    sequence=len(comments),
                    author_profile_url=profile_url,
                )
            )
        return comments

    @staticmethod
    def normalize_bid_amount(
        body: str,
        *,
        listed_price_krw: int,
        min_bid_krw: int = DEFAULT_MIN_BID_KRW,
        max_bid_krw: int = DEFAULT_MAX_BID_KRW,
    ) -> int | None:
        """Return the highest valid bid amount in ``body`` or ``None``.

        ``listed_price_krw`` gates the ``1.2 -> 12,000`` 만원 shorthand: a item
        listed below 3,000 KRW is too cheap for that interpretation.
        """

        _validate_bid_bounds(listed_price_krw, min_bid_krw, max_bid_krw)
        text = _prepare_text(body)
        unit_amounts, text_without_units = _unit_expression_amounts(text)
        candidates = [
            *unit_amounts,
            *_plain_number_amounts(
                text_without_units,
                listed_price_krw=listed_price_krw,
            ),
        ]
        valid = [
            amount
            for candidate in candidates
            if (amount := _valid_amount(candidate, min_bid_krw, max_bid_krw)) is not None
        ]
        return max(valid) if valid else None

    @classmethod
    def resolve_highest_bid(
        cls,
        comments: Sequence[RawBandComment],
        *,
        listed_price_krw: int,
        min_bid_krw: int = DEFAULT_MIN_BID_KRW,
        max_bid_krw: int = DEFAULT_MAX_BID_KRW,
    ) -> ParsedBidResult:
        """Resolve the winning bid, a fixed-price claim, or no sale at all."""

        _validate_bid_bounds(listed_price_krw, min_bid_krw, max_bid_krw)
        considered = [comment for comment in comments if not comment.is_seller_account]
        valid_bids: list[_BidCandidate] = []
        bids_by_author: dict[str, list[_BidCandidate]] = {}
        last_comment_kind: dict[str, str] = {}
        cancelled_count = 0

        for fallback_sequence, comment in enumerate(considered):
            author_key = _author_key(comment, fallback_sequence)
            body = _normalize_body(comment.body)
            if not body:
                last_comment_kind[author_key] = "other"
                continue
            if _contains_any(body, _CANCEL_KEYWORDS):
                author_bids = bids_by_author.get(author_key, [])
                if last_comment_kind.get(author_key) == "bid" and author_bids:
                    withdrawn = author_bids.pop()
                    valid_bids.remove(withdrawn)
                    cancelled_count += 1
                last_comment_kind[author_key] = "cancel"
                continue
            amount = cls.normalize_bid_amount(
                body,
                listed_price_krw=listed_price_krw,
                min_bid_krw=min_bid_krw,
                max_bid_krw=max_bid_krw,
            )
            if amount is None:
                last_comment_kind[author_key] = "other"
                continue
            bid = _BidCandidate(
                amount_krw=amount,
                author=comment.author,
                body=comment.body,
                sequence=comment.sequence,
            )
            valid_bids.append(bid)
            bids_by_author.setdefault(author_key, []).append(bid)
            last_comment_kind[author_key] = "bid"

        if valid_bids:
            winner = max(valid_bids, key=lambda candidate: candidate.amount_krw)
            return ParsedBidResult(
                is_sold=True,
                final_sold_price=winner.amount_krw,
                price_source="HIGHEST_BID",
                winning_bidder_name=winner.author,
                winning_comment_text=winner.body,
                valid_bid_count=len(valid_bids),
                cancelled_bid_count=cancelled_count,
                comments_considered=len(considered),
            )

        claim = next(
            (
                comment
                for comment in considered
                if _contains_claim_intent(_normalize_body(comment.body))
            ),
            None,
        )
        if claim is not None:
            return ParsedBidResult(
                is_sold=True,
                final_sold_price=listed_price_krw,
                price_source="FIXED_CLAIM_FALLBACK",
                winning_bidder_name=claim.author,
                winning_comment_text=claim.body,
                valid_bid_count=0,
                cancelled_bid_count=cancelled_count,
                comments_considered=len(considered),
            )

        return ParsedBidResult(
            is_sold=False,
            final_sold_price=None,
            price_source="NONE",
            valid_bid_count=0,
            cancelled_bid_count=cancelled_count,
            comments_considered=len(considered),
        )


def _validate_bid_bounds(listed_price_krw: int, min_bid_krw: int, max_bid_krw: int) -> None:
    for name, value in (
        ("listed_price_krw", listed_price_krw),
        ("min_bid_krw", min_bid_krw),
        ("max_bid_krw", max_bid_krw),
    ):
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"{name} must be an integer KRW amount")
        if value < 0:
            raise ValueError(f"{name} must be >= 0 KRW")
    if min_bid_krw > max_bid_krw:
        raise ValueError("min_bid_krw must be <= max_bid_krw")


def _normalize_body(value: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", str(value or "")).split())


def _normalize_identity(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or ""))
    return re.sub(r"\s+", "", normalized).casefold().lstrip("@")


def _author_key(comment: RawBandComment, fallback_sequence: int) -> str:
    normalized = _normalize_identity(comment.author)
    return normalized or f"__anonymous__:{fallback_sequence}"


def _contains_any(body: str, keywords: Iterable[str]) -> bool:
    return any(keyword in body for keyword in keywords)


def _contains_claim_intent(body: str) -> bool:
    return _CLAIM_PATTERN.search(body) is not None


def _clean_author(value: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", str(value or "")).split())
    if not text or text.casefold() in _AUTHOR_NOISE:
        return ""
    for suffix in (" 작성자", " 글쓴이"):
        if text.endswith(suffix):
            text = text[: -len(suffix)].strip()
    return text


def _attribute(node: Tag, name: str) -> str:
    value = node.get(name)
    return value.strip() if isinstance(value, str) else ""


def _text_of(node: Tag) -> str:
    return " ".join(node.get_text(" ", strip=True).split())


def _extract_author(item: Tag) -> tuple[str, str]:
    for selector in COMMENT_AUTHOR_SELECTORS:
        node = item.select_one(selector)
        if node is None:
            continue
        profile_url = _attribute(node, "href")
        candidates = [
            _text_of(node),
            _attribute(node, "data-nickname"),
            _attribute(node, "title"),
            _attribute(node, "aria-label"),
        ]
        image = node.select_one("img[alt]")
        if image is not None:
            candidates.append(_attribute(image, "alt"))
        for candidate in candidates:
            cleaned = _clean_author(candidate)
            if cleaned:
                return cleaned, profile_url
    return "", ""


def _extract_body(item: Tag, author: str) -> str:
    for selector in COMMENT_BODY_SELECTORS:
        node = item.select_one(selector)
        if node is None:
            continue
        text = _text_of(node)
        if text:
            return text
    text = _text_of(item)
    if author and text.startswith(author):
        text = text[len(author) :].strip()
    return text


def _comment_item_nodes(collection: Tag) -> list[Tag]:
    for selector in COMMENT_ITEM_SELECTORS:
        nodes = list(collection.select(selector))
        if nodes:
            return _dedupe_nodes(nodes)
    direct_children = [
        child for child in collection.find_all(recursive=False) if isinstance(child, Tag)
    ]
    return [child for child in direct_children if _looks_like_comment(child)]


def _dedupe_nodes(nodes: Sequence[Tag]) -> list[Tag]:
    result: list[Tag] = []
    seen: set[int] = set()
    for node in nodes:
        if id(node) in seen:
            continue
        result.append(node)
        seen.add(id(node))
    return result


def _looks_like_comment(node: Tag) -> bool:
    if any(node.select_one(selector) is not None for selector in COMMENT_BODY_SELECTORS):
        return True
    return any(node.select_one(selector) is not None for selector in COMMENT_AUTHOR_SELECTORS)


def _mask_grouped_account(match: re.Match[str]) -> str:
    value = match.group(0)
    groups = re.findall(r"\d+", value)
    if groups and max(len(group) for group in groups) >= 6:
        return " " * len(value)
    return value


def _mask_noise(text: str) -> str:
    masked = _PHONE_RE.sub(" ", text)
    masked = _GROUPED_ACCOUNT_RE.sub(_mask_grouped_account, masked)
    masked = _LONG_DIGITS_RE.sub(" ", masked)
    masked = _DATE_RE.sub(" ", masked)
    masked = _CLOCK_RE.sub(" ", masked)
    masked = _SIZE_RANGE_RE.sub(" ", masked)
    masked = _SIZE_SINGLE_RE.sub(" ", masked)
    masked = _SIZE_PREFIX_RE.sub(" ", masked)
    masked = _MEASUREMENT_RE.sub(" ", masked)
    masked = _TEMPORAL_RE.sub(" ", masked)
    return _QUANTITY_RE.sub(" ", masked)


def _prepare_text(body: str) -> str:
    text = unicodedata.normalize("NFKC", str(body or ""))
    text = text.replace("₩", " ").replace("￦", " ")
    text = _mask_noise(text)
    text = re.sub(r"(?<=\d),(?=\d)", "", text)
    return re.sub(r"(?<=\d)\.(?=\d{3}(?:\.\d{3})*(?!\d))", "", text)


def _korean_number(token: str) -> int:
    total = 0
    current = 0
    for char in token:
        if char == "십":
            current = (current or 1) * 10
            total += current
            current = 0
        else:
            current = _KOREAN_DIGITS[char]
    return total + current


def _unit_expression_amounts(text: str) -> tuple[list[Decimal], str]:
    parts: list[_UnitPart] = []
    for match in _UNIT_EXPRESSION_RE.finditer(text):
        token = match.group("num")
        if token is None:
            numeric = Decimal(1)
        elif token[0].isdigit():
            numeric = Decimal(token)
        else:
            numeric = Decimal(_korean_number(token))
        parts.append(
            _UnitPart(
                amount=numeric * _UNIT_VALUES[match.group("unit")],
                start=match.start(),
                end=match.end(),
            )
        )
    if not parts:
        return [], text

    masked_chars = list(text)
    for part in parts:
        for index in range(part.start, part.end):
            masked_chars[index] = " "

    amounts: list[Decimal] = []
    current_total = Decimal(0)
    last_end = -1
    for part in parts:
        if last_end >= 0 and text[last_end : part.start].strip():
            amounts.append(current_total)
            current_total = part.amount
        else:
            current_total += part.amount
        last_end = part.end
    amounts.append(current_total)
    return amounts, "".join(masked_chars)


def _plain_number_amounts(
    text: str,
    *,
    listed_price_krw: int,
) -> list[Decimal]:
    amounts: list[Decimal] = []
    for match in _PLAIN_NUMBER_RE.finditer(text):
        raw = match.group("num")
        if "." in raw:
            if listed_price_krw < 3_000:
                continue
            amounts.append(Decimal(raw) * 10_000)
        else:
            amounts.append(Decimal(raw))
    return amounts


def _valid_amount(value: Decimal, min_bid_krw: int, max_bid_krw: int) -> int | None:
    if value != value.to_integral_value():
        return None
    amount = int(value)
    if amount % BID_STEP_KRW:
        return None
    if not min_bid_krw <= amount <= max_bid_krw:
        return None
    return amount


__all__ = [
    "BID_STEP_KRW",
    "DEFAULT_MAX_BID_KRW",
    "DEFAULT_MIN_BID_KRW",
    "BandBidParser",
    "ParsedBidResult",
    "PriceSource",
    "RawBandComment",
]

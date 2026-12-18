"""HTML parsing, sale signal detection, and unsold diagnosis for Naver Band history."""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from bs4 import BeautifulSoup

from nnos.channels.band.shell_band.band_sold_scanner import (
    BAND_NAME_LINK_SELECTOR,
    COMMENT_COLLECTION_SELECTOR,
    COMMENT_COUNT_BTN_SELECTOR,
    COMMENT_COUNT_VALUE_SELECTOR,
    POST_AUTHOR_LINK_SELECTOR,
    POST_BODY_TEXT_SELECTOR,
    POST_BODY_WRAP_SELECTOR,
    POST_COUNT_VIEW_SELECTOR,
    canonicalize_post_url,
)
from nnos.config.paths import default_app_root
from nnos.domain.entities import KST, kst_now
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE, normalize_brand_key
from nnos.ledger.band_learning_repo import (
    BandMarketPost,
)

logger = logging.getLogger(__name__)

DEFAULT_THUMB_ROOT = default_app_root() / "band_learning_thumbs"
_LEADER_BID_PATTERN = re.compile(r"@[^\s@]+\s+(\d{1,3})(?!\d)")
_ANY_MENTION_PATTERN = re.compile(r"(?<![A-Za-z0-9._%+-])@([^\s@,:]+)")
_SOLD_KEYWORDS = (
    "판매완료",
    "판매 완료",
    "낙찰",
    "거래완료",
    "거래 완료",
    "입금완료",
    "입금 완료",
    "판매됨",
    "sold",
)
_SOLD_EXCLUSIONS = ("미완료", "미판매", "판매중", "마감임박", "마감전")
_SUMMER_TOKENS = (
    "반팔",
    "반소매",
    "반바지",
    "숏팬츠",
    "쇼츠",
    "나시",
    "민소매",
    "린넨",
    "샌들",
    "쿨링",
)
_WINTER_TOKENS = (
    "패딩",
    "다운",
    "구스",
    "코트",
    "기모",
    "플리스",
    "무스탕",
    "목도리",
    "부츠",
    "니트",
    "스웨터",
    "가디건",
)
_PADDING_TOKENS = (
    "패딩",
    "다운",
    "구스",
    "덕다운",
    "웰론",
    "파카",
    "푸퍼",
    "롱패딩",
    "숏패딩",
)
_LIGHT_OUTERWEAR_TOKENS = (
    "자켓",
    "재킷",
    "점퍼",
    "바람막이",
    "블레이저",
    "플리스",
    "집업",
    "코트",
    "무스탕",
)
_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("패딩", _PADDING_TOKENS),
    ("아우터", _LIGHT_OUTERWEAR_TOKENS),
    ("니트", ("니트", "스웨터", "가디건", "knit")),
    ("후드", ("후드", "맨투맨", "후디", "hood")),
    ("원피스", ("원피스", "드레스", "dress")),
    ("하의", ("바지", "팬츠", "데님", "청바지", "슬랙스", "카고", "조거", "스커트", "반바지")),
    ("상의", ("티셔츠", "셔츠", "블라우스", "반팔", "긴팔", "나시", "폴로", "카라티", "탑")),
)
_SIZE_ALIASES = {
    "2XL": "XXL",
    "3XL": "XXXL",
    "4XL": "XXXXL",
    "프리": "FREE",
    "프리사이즈": "FREE",
    "원사이즈": "FREE",
}
_ALIAS_LOOKUP: list[tuple[str, str]] = sorted(
    (
        (normalize_brand_key(alias), aliases[0])
        for aliases in BRAND_ALIAS_TABLE.values()
        for alias in aliases
        if normalize_brand_key(alias)
    ),
    key=lambda item: (-len(item[0]), item[0]),
)
_PRICE_PATTERNS: tuple[tuple[re.Pattern[str], int], ...] = (
    (re.compile(r"(?<!\d)(\d{1,3}(?:[.,]\d{3})+)(?!\d)"), 1),
    (re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*만\s*원?"), 10_000),
    (re.compile(r"(?<!\d)(\d+(?:[.,]\d+)?)\s*천\s*원?"), 1_000),
    (re.compile(r"(?<!\d)(\d{3,7})\s*(?:원|₩)"), 1),
)
_BAND_FEATURE_TOKENS = (
    "새옷", "새상급", "상태굿", "24년", "25년", "26년", "정품", "거위털",
    "오리털", "덕다운", "캐시미어", "프라다원단", "방풍", "미세오염",
)
_BAND_FEATURE_WEIGHTS = {
    "새옷": 1.1,
    "새상급": 1.0,
    "상태굿": 0.9,
    "24년": 0.55,
    "25년": 0.6,
    "26년": 0.65,
    "정품": 1.25,
    "거위털": 1.2,
    "오리털": 1.0,
    "덕다운": 1.1,
    "캐시미어": 1.25,
    "프라다원단": 1.2,
    "방풍": 0.85,
    "미세오염": 1.0,
}
_BAND_NOTICE_TOKENS = ("업뎃", "마감은", "좋은아침", "고맙습니다")
_BAND_COMMENT_UI_TEXT = (
    "주소 복사",
    "이 멤버의 댓글 차단하기",
    "신고하기",
    "댓글 삭제",
    "번역 보기",
    "원문 보기",
    "답글 쓰기",
    "좋아요",
    "더보기",
)


def _normalize(text: object) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def clean_band_comment_text(text: str) -> str:
    """Remove BAND comment-menu labels and normalize the remaining text."""
    cleaned = str(text or "")
    for menu_text in _BAND_COMMENT_UI_TEXT:
        cleaned = cleaned.replace(menu_text, " ")
    return _normalize(cleaned)


def _as_kst(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=KST)
    return value.astimezone(KST)


def _iso(value: datetime) -> str:
    return _as_kst(value).isoformat(timespec="seconds")


def _contains_any(text: str, tokens: Iterable[str]) -> bool:
    return any(token in text for token in tokens)


def _band_feature_tags(text: str) -> tuple[str, ...]:
    return tuple(token for token in _BAND_FEATURE_TOKENS if token in str(text or ""))


def parse_price_krw(text: str, *, keywords: Sequence[str] | None = None) -> int:
    """Parse ``8.000``, ``8,000``, ``8천``, ``8,000원`` and ``1.5만`` prices."""
    source = str(text or "")
    if keywords:
        for keyword in keywords:
            match = re.search(keyword, source)
            if match is None:
                continue
            prices = _all_prices(source[match.start() : match.start() + 48])
            if prices:
                return prices[0]
    prices = _all_prices(source)
    return prices[0] if prices else 0


def _all_prices(text: str) -> list[int]:
    source = str(text or "")
    found: list[tuple[int, int, int]] = []
    for pattern, multiplier in _PRICE_PATTERNS:
        for match in pattern.finditer(source):
            if any(
                match.start() < end and start < match.end()
                for start, end, _value in found
            ):
                continue
            raw = match.group(1).replace(",", ".")
            try:
                if multiplier == 1 and re.fullmatch(r"\d{1,3}(?:\.\d{3})+", raw):
                    value = int(raw.replace(".", ""))
                else:
                    value = int(round(float(raw) * multiplier))
            except ValueError:
                continue
            if value > 0:
                found.append((match.start(), match.end(), value))
    return [value for _start, _end, value in sorted(found)]


def _has_sold_keyword(text: str) -> bool:
    cleaned = str(text or "").casefold()
    for exclusion in _SOLD_EXCLUSIONS:
        cleaned = cleaned.replace(exclusion.casefold(), "")
    return _contains_any(cleaned, _SOLD_KEYWORDS)


BAND_AUCTION_CLOSE_HOUR_KST = 21


def is_band_post_before_auction_close(
    posted_at: str | None,
    *,
    now_kst: datetime | None = None,
    close_hour: int = BAND_AUCTION_CLOSE_HOUR_KST,
) -> bool:
    """Return True when ``posted_at`` is today (KST) and before the 21:00 auction close."""
    raw = str(posted_at or "").strip()
    if len(raw) < 10:
        return False
    posted_date = raw[:10]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", posted_date):
        return False
    if now_kst is None:
        current = datetime.now(KST)
    elif now_kst.tzinfo is None:
        current = now_kst.replace(tzinfo=KST)
    else:
        current = now_kst.astimezone(KST)
    today = current.date().isoformat()
    if posted_date > today:
        return True
    if posted_date < today:
        return False
    return current.hour < max(0, min(23, int(close_hour)))


@dataclass(frozen=True, slots=True)
class BandSaleSignal:
    """Deterministic bid/winner verdict derived only from BAND comments."""

    status_label: str
    is_sold: bool
    sold_price_krw: int | None
    winning_or_last_comment: str
    rationale: str


def evaluate_band_sale_signal(
    comments: Sequence[str] | str,
    *,
    comment_count: int = 0,
    list_price_krw: int = 0,
    posted_at: str = "",
    now_kst: datetime | None = None,
) -> BandSaleSignal:
    """Apply the owner's rule with 21:00 KST auction-close protection.

    * ``@nick 11`` always confirms a winner (``낙찰 확정``, ``is_sold=True``).
    * Non-mention bid comments on today's post **before 21:00 KST** stay
      ``입찰중 (마감전)`` with ``is_sold=False`` so live bids never prematurely
      flip into confirmed sales or daily settlement totals.
    * Non-mention bid comments after 21:00 KST (or on prior days) become
      ``입찰 후보`` for owner review.
    * Comment zero always means the post is still running.
    """
    if isinstance(comments, str):
        cleaned = clean_band_comment_text(comments)
        items = [cleaned] if cleaned else []
    else:
        items = [
            cleaned
            for item in comments
            if (cleaned := clean_band_comment_text(str(item)))
        ]
    joined = " ".join(items)
    leaders = list(_LEADER_BID_PATTERN.finditer(joined))
    effective_count = max(0, int(comment_count or 0), len(items))
    if leaders:
        last = leaders[-1]
        amount = int(last.group(1)) * 1_000
        evidence = last.group(0).strip()
        return BandSaleSignal(
            status_label="낙찰 확정",
            is_sold=True,
            sold_price_krw=amount,
            winning_or_last_comment=evidence,
            rationale=f"마지막 @닉네임 숫자 댓글: {evidence}",
        )
    mentions = list(_ANY_MENTION_PATTERN.finditer(joined))
    if mentions:
        last_m = mentions[-1]
        mention_token = last_m.group(0).strip()
        tail = joined[last_m.end() :]
        tail_nums = re.findall(r"(?:^|\s)(\d{1,3})(?=\s|$)", tail)
        tail_prices = _all_prices(tail) or _all_prices(joined)
        if tail_nums:
            m_amount: int | None = int(tail_nums[0]) * 1_000
        elif tail_prices:
            m_amount = tail_prices[-1]
        elif int(list_price_krw or 0) > 0:
            m_amount = int(list_price_krw)
        else:
            m_amount = None
        return BandSaleSignal(
            status_label="낙찰 확정",
            is_sold=True,
            sold_price_krw=m_amount,
            winning_or_last_comment=mention_token,
            rationale=f"@멘션 댓글 절대 낙찰 확정: {mention_token}",
        )
    if effective_count >= 1:
        numbers = re.findall(r"(?:^|\s)(\d{1,3})(?=\s|$)", joined)
        amount = (
            int(numbers[-1]) * 1_000
            if numbers
            else (int(list_price_krw) if int(list_price_krw or 0) > 0 else None)
        )
        last_comment = items[-1] if items else joined[:120]
        if is_band_post_before_auction_close(posted_at, now_kst=now_kst):
            return BandSaleSignal(
                status_label="입찰중 (마감전)",
                is_sold=False,
                sold_price_krw=amount,
                winning_or_last_comment=last_comment,
                rationale="21:00 마감 전 입찰 진행중 · 마감 후 확정",
            )
        return BandSaleSignal(
            status_label="입찰 후보",
            is_sold=True,
            sold_price_krw=amount,
            winning_or_last_comment=last_comment,
            rationale="입찰 댓글 감지 · 대표 확인 필요",
        )
    return BandSaleSignal(
        status_label="진행중",
        is_sold=False,
        sold_price_krw=None,
        winning_or_last_comment="",
        rationale="댓글 없음",
    )


def detect_gender(text: str) -> str:
    """Return ``MEN``/``WOMEN``/``KIDS``/``UNISEX`` deterministically."""
    source = str(text or "").casefold()
    if _contains_any(
        source,
        ("아동", "키즈", "유아", "초등", "어린이", "남아", "여아", "kids", "baby"),
    ):
        return "KIDS"
    if re.search(r"(?:^|\s)아이(?:\s|$)|아이(?:옷|용품|사이즈)", source):
        return "KIDS"
    if re.search(r"(?<!\d)\d{1,2}\s*살\b", source):
        return "KIDS"
    if re.search(r"(?<!\d)12[0-9]\s*(?:~|-|∼|～)\s*15[0-9](?!\d)", source):
        return "KIDS"
    if _contains_any(source, ("여성", "여자", "우먼", "숙녀", "레이디", "언니", "women", "woman")):
        return "WOMEN"
    if _contains_any(source, ("남성", "남자", "맨즈", "men", "man")) or re.search(
        r"(?:^|\s)남(?:\s|$)", source
    ):
        return "MEN"
    if re.search(r"(?<!\d)(?:55|66|77)(?!\d)", source):
        return "WOMEN"
    return "UNISEX"


def detect_category(text: str) -> str:
    source = str(text or "").casefold()
    for category, tokens in _CATEGORY_RULES:
        if _contains_any(source, tokens):
            return category
    return "기타"


def detect_brand(text: str) -> str:
    """Resolve the first known brand alias in Korean or English spelling."""
    compact = normalize_brand_key(text)
    if not compact:
        return ""
    for alias_key, display in _ALIAS_LOOKUP:
        if alias_key and alias_key in compact:
            return display
    return ""


def _size_candidates(text: str) -> list[str]:
    source = str(text or "")
    found: list[str] = []
    waist_match = re.search(
        r"(?<![A-Za-z0-9])W(\d{2})(?:\s*L\d{2})?(?![A-Za-z0-9])",
        source,
        re.IGNORECASE,
    )
    if waist_match:
        found.append(waist_match.group(1))
    labeled = re.search(
        r"(?:사이즈|size)\s*[:：]?\s*"
        r"(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|프리|FREE|원사이즈)",
        source,
        re.IGNORECASE,
    )
    if labeled:
        found.append(labeled.group(1))
    for match in re.finditer(
        r"(?<![A-Za-z0-9])(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL)(?![A-Za-z0-9])",
        source,
        re.IGNORECASE,
    ):
        found.append(match.group(1))
    for match in re.finditer(
        r"(?:사이즈|size)?\s*[:：]?\s*(?<!\d)(\d{2,3})(?:\s*(?:호|사이즈|size))?(?!\d)",
        source,
        re.IGNORECASE,
    ):
        value = match.group(1)
        if value in {
            "85",
            "90",
            "95",
            "100",
            "105",
            "110",
            "115",
            "120",
            "130",
            "140",
            "150",
            "160",
            "170",
            "180",
            "190",
            "200",
            "210",
            "220",
            "230",
            "240",
            "250",
            "260",
            "270",
            "280",
            "290",
            "300",
        }:
            found.append(value)
    return found


def detect_size(text: str) -> str:
    candidates = _size_candidates(text)
    if not candidates:
        return ""
    raw = candidates[0].strip().upper()
    return _SIZE_ALIASES.get(raw, raw)


def normalize_size(value: object) -> str:
    raw = str(value or "").strip().upper().replace(" ", "")
    return _SIZE_ALIASES.get(raw, raw)


def _brand_keys(value: object) -> set[str]:
    raw = normalize_brand_key(value)
    if not raw:
        return set()
    keys = {raw}
    for alias_keys in BRAND_ALIAS_TABLE.values():
        candidates = {normalize_brand_key(alias) for alias in alias_keys}
        candidates.add(normalize_brand_key(alias_keys[0]))
        if raw in candidates:
            keys |= candidates
    return {key for key in keys if key}


def brands_match(left: object, right: object) -> bool:
    return bool(_brand_keys(left) & _brand_keys(right))


def parse_posted_at(value: object, *, now: datetime | None = None) -> str:
    """Parse absolute and relative BAND timestamps into KST ISO-8601 seconds."""
    if isinstance(value, datetime):
        return _iso(value)
    text = _normalize(value)
    if not text:
        return ""
    anchor = _as_kst(now or kst_now())
    relative = re.fullmatch(r"(\d+)\s*(초|분|시간|일)\s*전", text)
    if relative:
        amount = int(relative.group(1))
        unit = relative.group(2)
        delta = {
            "초": timedelta(seconds=amount),
            "분": timedelta(minutes=amount),
            "시간": timedelta(hours=amount),
            "일": timedelta(days=amount),
        }[unit]
        return _iso(anchor - delta)
    if text in {"방금", "방금 전", "지금"}:
        return _iso(anchor)
    if text == "어제":
        return _iso(anchor - timedelta(days=1))
    if text in {"그제", "그저께"}:
        return _iso(anchor - timedelta(days=2))
    cleaned = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        parsed = None
    if parsed is not None:
        return _iso(parsed)
    absolute = re.search(
        r"(\d{4})[./-]\s*(\d{1,2})[./-]\s*(\d{1,2})"
        r"(?:[ T.]+\s*(\d{1,2}):\s*(\d{2}))?",
        text,
    )
    if absolute:
        try:
            parsed = datetime(
                int(absolute.group(1)),
                int(absolute.group(2)),
                int(absolute.group(3)),
                int(absolute.group(4) or 0),
                int(absolute.group(5) or 0),
                tzinfo=KST,
            )
        except ValueError:
            return ""
        return _iso(parsed)
    yearless = re.search(
        r"(?:^|\s)(\d{1,2})[./월]\s*(\d{1,2})일?"
        r"(?:[ T.]+\s*(\d{1,2}):\s*(\d{2}))?",
        text,
    )
    if yearless:
        try:
            parsed = datetime(
                anchor.year,
                int(yearless.group(1)),
                int(yearless.group(2)),
                int(yearless.group(3) or 0),
                int(yearless.group(4) or 0),
                tzinfo=KST,
            )
        except ValueError:
            return ""
        if parsed > anchor + timedelta(days=1):
            try:
                parsed = parsed.replace(year=anchor.year - 1)
            except ValueError:
                return ""
        return _iso(parsed)
    return ""


def _extract_band_id(url: str) -> str:
    match = re.search(r"/band/(\d+)", str(url or ""))
    return match.group(1) if match else ""


def _extract_comment_count(card: Any) -> int:
    values: list[int] = []
    for selector in (
        COMMENT_COUNT_VALUE_SELECTOR,
        '[data-viewname="DPostCountView"] .comment .count',
        'button.comment .count',
        ".commentCount .count",
    ):
        node = card.select_one(selector)
        if node is None:
            continue
        match = re.search(r"(\d+)", node.get_text(" ", strip=True))
        if match:
            values.append(int(match.group(1)))
    count_node = card.select_one(COMMENT_COUNT_BTN_SELECTOR) or card.select_one(
        POST_COUNT_VIEW_SELECTOR
    )
    if count_node is not None:
        match = re.search(r"댓글\s*(\d+)", count_node.get_text(" ", strip=True))
        if match:
            values.append(int(match.group(1)))
    match = re.search(r"댓글\s*([\d,]+)", card.get_text(" ", strip=True))
    if match:
        values.append(int(match.group(1).replace(",", "")))
    collection = card.select_one(COMMENT_COLLECTION_SELECTOR)
    if collection is not None:
        item_count = sum(
            bool(child.get_text(" ", strip=True))
            for child in collection.find_all(recursive=False)
        )
        if item_count:
            values.append(item_count)
    if not values:
        item_count = len(card.select(".commentItem, .comment_item, li.comment"))
        if item_count:
            values.append(item_count)
    return max(values, default=0)


def _extract_read_count(card: Any) -> int:
    values = []
    for node in card.select('[class*="read"], [data-viewname*="Read"], .postCount, .count'):
        match = re.search(r"읽음\s*([\d,]+)", node.get_text(" ", strip=True))
        if match:
            values.append(int(match.group(1).replace(",", "")))
    match = re.search(r"읽음\s*([\d,]+)", card.get_text(" ", strip=True))
    if match:
        values.append(int(match.group(1).replace(",", "")))
    return max(values, default=0)


def _extract_author(card: Any) -> str:
    for selector in (
        'a[class*="author"]', '[class*="authorName"]', '[data-viewname*="Profile"] .name',
        '.profileName', '.name',
    ):
        node = card.select_one(selector)
        if node is not None:
            value = _normalize(node.get_text(" ", strip=True)).lstrip("@")
            if value:
                return value
    return ""


def _extract_comments(card: Any) -> list[str]:
    comments: list[str] = []
    seen: set[str] = set()
    try:
        from nnos.channels.band.shell_band.band_winner_mention import (
            parse_comments_from_comment_view_html,
        )

        for item in parse_comments_from_comment_view_html(str(card)):
            body = clean_band_comment_text(item.body)
            author = clean_band_comment_text(item.author)
            if not body:
                continue
            formatted = (
                f"{author}: {body}"
                if author and not body.startswith(author) and "@" not in body
                else body
            )
            if formatted not in seen:
                seen.add(formatted)
                comments.append(formatted)
                if len(comments) >= 20:
                    return comments
        if comments:
            return comments
    except Exception:
        pass

    selectors = (
        f'{COMMENT_COLLECTION_SELECTOR} .comment',
        f'{COMMENT_COLLECTION_SELECTOR} li',
        '[data-viewname="DCommentView"]',
        ".commentItem",
        ".comment_item",
        "li.comment",
        '[data-viewname*="Comment"] .txt',
    )
    for selector in selectors:
        for node in card.select(selector):
            text = clean_band_comment_text(node.get_text(" ", strip=True))
            if not text:
                continue
            author_text = ""
            for a_sel in (
                ".name",
                ".author",
                ".writer",
                "strong",
                'a[href*="/member/"]',
                '[class*="author"]',
                '[class*="writer"]',
            ):
                a_node = node.select_one(a_sel)
                if a_node is not None:
                    cand_a = clean_band_comment_text(a_node.get_text(" ", strip=True))
                    if cand_a and len(cand_a) <= 24:
                        author_text = cand_a
                        break
            if author_text and not text.startswith(author_text) and "@" not in text:
                text = f"{author_text}: {text}"
            if text in seen:
                continue
            seen.add(text)
            comments.append(text)
            if len(comments) >= 20:
                return comments
    return comments


def parse_post_detail_comments(
    html: str,
    *,
    list_price_krw: int = 0,
    posted_at: str = "",
    now_kst: datetime | None = None,
    seller_identities: Sequence[str] = (),
) -> tuple[int, list[str], BandSaleSignal]:
    """Parse comments and evaluate sale signal from a full single-post HTML page."""
    soup = BeautifulSoup(str(html or ""), "html.parser")
    comments: list[str] = []
    seen: set[str] = set()
    try:
        from nnos.channels.band.shell_band.band_winner_mention import (
            parse_comments_from_comment_view_html,
        )

        for item in parse_comments_from_comment_view_html(
            str(html or ""), seller_identities=seller_identities
        ):
            body = clean_band_comment_text(item.body)
            author = clean_band_comment_text(item.author)
            if not body:
                continue
            formatted = (
                f"{author}: {body}"
                if author and not body.startswith(author) and "@" not in body
                else body
            )
            if formatted not in seen:
                seen.add(formatted)
                comments.append(formatted)
    except Exception:
        pass
    if not comments:
        comments = _extract_comments(soup)
    count = max(_extract_comment_count(soup), len(comments))
    signal = evaluate_band_sale_signal(
        comments,
        comment_count=count,
        list_price_krw=list_price_krw,
        posted_at=posted_at,
        now_kst=now_kst,
    )
    return count, comments, signal

_NON_PRODUCT_IMAGE_URL_TOKENS: tuple[str, ...] = (
    "icon",
    "emoji",
    "sticker",
    "emoticon",
    "profile",
    "logo",
    "badge",
    "spr_svg",
    "type=s75",
    "type=f75",
    "type=w75",
    "type=s50",
    "type=f50",
    "type=s40",
    "type=s36",
)
_NON_PRODUCT_ANCESTOR_VIEWNAMES: frozenset[str] = frozenset(
    {
        "DProfileImageView",
        "DCommentListCollectionView",
        "DCommentView",
    }
)
_NON_PRODUCT_ANCESTOR_CLASS_TOKENS: tuple[str, ...] = (
    "uprofile",
    "profile",
    "comment",
    "author",
    "emoji",
    "sticker",
    "badge",
    "gsronly",
    "blind",
)


def is_non_product_band_image_url(url: str) -> bool:
    """Return True if ``url`` is a BAND avatar (?type=s75), icon, sticker, or invalid URL."""
    cleaned = str(url or "").strip()
    if not cleaned.startswith(("http://", "https://")):
        return True
    lowered = cleaned.casefold()
    return any(token in lowered for token in _NON_PRODUCT_IMAGE_URL_TOKENS)


def _is_non_product_img_node(node: Any) -> bool:
    """Return True if a BeautifulSoup image node sits inside a profile/comment/avatar wrapper."""
    cur = node
    for _ in range(7):
        if cur is None or not hasattr(cur, "get"):
            break
        viewname = str(cur.get("data-viewname") or "").strip()
        if viewname in _NON_PRODUCT_ANCESTOR_VIEWNAMES:
            return True
        classes = cur.get("class")
        if isinstance(classes, (list, tuple)):
            cls_str = " ".join(str(c) for c in classes).casefold()
        else:
            cls_str = str(classes or "").casefold()
        if cls_str and any(tok in cls_str for tok in _NON_PRODUCT_ANCESTOR_CLASS_TOKENS):
            return True
        cur = getattr(cur, "parent", None)
    return False


def _extract_photo_urls(card: Any) -> tuple[str, ...]:
    photos: list[str] = []
    seen_base: set[str] = set()

    def _add_url(raw: str) -> None:
        val = str(raw or "").strip()
        if is_non_product_band_image_url(val):
            return
        base_key = val.split("?", 1)[0].casefold()
        if base_key in seen_base or val in photos:
            return
        seen_base.add(base_key)
        photos.append(val)

    def _collect_from_nodes(nodes: Sequence[Any]) -> None:
        for node in nodes:
            if _is_non_product_img_node(node):
                continue
            for attribute in ("src", "data-src", "data-original", "data-lazy-src"):
                value = str(node.get(attribute) or "").strip()
                if value and not is_non_product_band_image_url(value):
                    _add_url(value)
                    break

    # 1. Explicit BAND photo container selectors (multi-photo collage & single-photo post)
    _collect_from_nodes(
        card.select(
            '[data-viewname="DPostPhotoListView"] img, '
            '[data-viewname*="Photo"] img, '
            '.postPhoto img, .collage img, .photoWrap img, figure img'
        )
    )
    # 2. Fallback to any non-profile, non-comment <img> inside the card
    if not photos:
        _collect_from_nodes(card.select("img"))
    # 3. Fallback to CSS background-image on photo/cover wrappers (single-photo layouts)
    if not photos:
        for node in card.select('[style*="background-image"]'):
            if _is_non_product_img_node(node):
                continue
            style = str(node.get("style") or "")
            match = re.search(r"url\(['\"]?([^'\")]+)", style)
            if match:
                _add_url(match.group(1))
    return tuple(photos)


def _extract_thumbnail(card: Any) -> str:
    photos = _extract_photo_urls(card)
    return photos[0] if photos else ""


def extract_post_detail_photo_urls(html: str) -> tuple[str, ...]:
    """Extract clean product photo URLs from a full BAND single-post detail HTML document."""
    if not html:
        return ()
    soup = BeautifulSoup(str(html), "html.parser")
    root = (
        soup.select_one('[data-viewname="DPostDetailView"]')
        or soup.select_one("article.cContentsCard")
        or soup.select_one("main")
        or soup
    )
    return _extract_photo_urls(root)


def _extract_posted_at(card: Any, *, now: datetime) -> str:
    for selector in ("time", "[datetime]", "[data-time]", "[data-datetime]"):
        node = card.select_one(selector)
        if node is None:
            continue
        for attribute in ("datetime", "data-time", "data-datetime"):
            value = node.get(attribute)
            parsed = parse_posted_at(value, now=now)
            if parsed:
                return parsed
        parsed = parse_posted_at(node.get_text(" ", strip=True), now=now)
        if parsed:
            return parsed
    for selector in (
        ".time",
        ".date",
        ".postTime",
        ".txtTime",
        '[data-viewname="DPostTimeView"]',
    ):
        node = card.select_one(selector)
        if node is not None:
            parsed = parse_posted_at(node.get_text(" ", strip=True), now=now)
            if parsed:
                return parsed
    return ""


def _normalize_multiline(text: object) -> str:
    """Collapse whitespace per line while preserving the title/price split."""
    lines = [" ".join(line.split()) for line in str(text or "").splitlines()]
    return "\n".join(line for line in lines if line).strip()


def _extract_body(card: Any) -> str:
    node = card.select_one(POST_BODY_TEXT_SELECTOR)
    if node is None:
        node = card.select_one(POST_BODY_WRAP_SELECTOR)
    if node is None:
        node = card.select_one('[data-viewname="DPostTextView"]')
    if node is None:
        return _normalize_multiline(card.get_text("\n", strip=True))
    return _normalize_multiline(node.get_text("\n", strip=True))


def _card_nodes(soup: BeautifulSoup) -> list[Any]:
    selectors = (
        "section.postLayoutView", "article", "div.cContentsCard",
        "div.cCard", '[data-viewname="DPostView"]', "[data-post-key]",
    )
    candidates: list[Any] = []
    for selector in selectors:
        candidates.extend(soup.select(selector))
    qualifying = [
        node for node in candidates
        if node.select_one('a[href*="/post/"]') is not None
    ]
    top_level = [
        node for node in qualifying
        if not any(parent in qualifying for parent in node.parents if getattr(parent, "name", None))
    ]
    if top_level:
        return top_level
    nodes = []
    for anchor in soup.select('a[href*="/post/"]'):
        parent = anchor.find_parent("article") or anchor.find_parent("div")
        if parent is not None:
            nodes.append(parent)
    return list(dict.fromkeys(nodes))


def parse_band_posts_html(
    html: str,
    *,
    account_id: str = "feed",
    is_own_post: bool = False,
    now: datetime | None = None,
) -> list[BandMarketPost]:
    """Parse BAND feed or own-post cards without ever mutating the page."""
    anchor = _as_kst(now or kst_now())
    soup = BeautifulSoup(str(html or ""), "html.parser")
    posts: list[BandMarketPost] = []
    seen: set[str] = set()
    for card in _card_nodes(soup):
        link = card.select_one(POST_AUTHOR_LINK_SELECTOR)
        if link is None:
            link = card.select_one('a[href*="/post/"]')
        post_url = canonicalize_post_url(link.get("href", "") if link else "")
        if not post_url or post_url in seen:
            continue
        band_link = card.select_one(BAND_NAME_LINK_SELECTOR)
        band_id = _extract_band_id(post_url) or (
            _extract_band_id(band_link.get("href", "")) if band_link else ""
        )
        body_text = _extract_body(card)
        list_price = parse_price_krw(
            body_text,
            keywords=("시작가", "판매가", "급매가", "가격", "₩", "원"),
        )
        if list_price <= 0 and _contains_any(body_text, _BAND_NOTICE_TOKENS):
            residual = body_text
            for token in _BAND_NOTICE_TOKENS:
                residual = residual.replace(token, "")
            residual = re.sub(r"[\s\W_]+", "", residual)
            if len(residual) <= 6:
                continue
        posted_at = _extract_posted_at(card, now=anchor) or _iso(anchor)
        comments = _extract_comments(card)
        comment_text = "\n".join(comments)
        comment_count = _extract_comment_count(card)
        if is_own_post:
            # Owner's rule for the two-account /my/post confirmation queue.
            signal = evaluate_band_sale_signal(
                comments,
                comment_count=comment_count,
                list_price_krw=list_price,
                posted_at=posted_at,
                now_kst=anchor,
            )
            sold_price = signal.sold_price_krw
            is_sold = signal.is_sold
        else:
            # Market feeds keep the historical sold-language signal.
            body_sold = _has_sold_keyword(body_text)
            comment_sold = _has_sold_keyword(comment_text)
            leader_prices: list[int] = []
            member_prices: list[int] = []
            for comment in comments:
                leader = _LEADER_BID_PATTERN.search(comment)
                if leader and 1 <= int(leader.group(1)) <= 100:
                    leader_prices.append(int(leader.group(1)) * 1_000)
                    continue
                standalone = re.fullmatch(r"\s*(\d{1,3})\s*", comment)
                if standalone and 1 <= int(standalone.group(1)) <= 100:
                    member_prices.append(int(standalone.group(1)) * 1_000)
            sold_price = (
                max(leader_prices)
                if leader_prices
                else max(member_prices, default=0) or None
            )
            is_sold = bool(sold_price or body_sold or comment_sold)
            if is_sold and sold_price is None and list_price > 0:
                sold_price = list_price
        author_name = _extract_author(card)
        photo_urls = _extract_photo_urls(card)
        feature_tags = _band_feature_tags(body_text)
        posts.append(
            BandMarketPost(
                post_uid=post_url,
                post_url=post_url,
                posted_at=posted_at,
                band_id=band_id or _extract_band_id(link.get("href", "") if link else ""),
                account_id=account_id,
                is_own_post=1 if is_own_post else 0,
                body_text=body_text,
                brand=detect_brand(body_text),
                size=detect_size(body_text),
                gender_target=detect_gender(f"{body_text} {author_name}"),
                category=detect_category(body_text),
                list_price_krw=max(0, list_price),
                comment_count=max(0, comment_count),
                read_count=_extract_read_count(card),
                author_name=author_name,
                photo_urls=photo_urls,
                feature_tags=feature_tags,
                comments_summary=clean_band_comment_text(comment_text)[:1_000],
                is_sold=1 if is_sold else 0,
                sold_price_krw=sold_price,
                thumbnail_path=_extract_thumbnail(card) or (photo_urls[0] if photo_urls else ""),
                scraped_at=_iso(anchor),
            )
        )
        seen.add(post_url)
    return posts


def _sold_price(post: BandMarketPost) -> int:
    if post.sold_price_krw is not None and post.sold_price_krw > 0:
        return int(post.sold_price_krw)
    return max(0, int(post.list_price_krw))


def _median(values: Sequence[int]) -> int:
    usable = sorted(int(value) for value in values if int(value) > 0)
    if not usable:
        return 0
    middle = len(usable) // 2
    if len(usable) % 2:
        return usable[middle]
    return int(round((usable[middle - 1] + usable[middle]) / 2))


def _is_extreme_size(size: str, gender: str) -> bool:
    normalized = normalize_size(size)
    if normalized in {"XXS", "XS", "XXXL", "XXXXL"}:
        return True
    try:
        numeric = int(re.sub(r"[^\d]", "", normalized) or "0")
    except ValueError:
        return False
    if numeric <= 0:
        return False
    if gender == "KIDS":
        return numeric <= 90 or numeric >= 160
    return numeric <= 85 or numeric >= 115


def _season_mismatch(post: BandMarketPost, now: datetime) -> bool:
    text = f"{post.category} {post.body_text}".casefold()
    if now.month in {12, 1, 2}:
        return _contains_any(text, _SUMMER_TOKENS)
    if now.month in {6, 7, 8}:
        return _contains_any(text, _WINTER_TOKENS)
    return False


def diagnose_unsold_posts(
    posts: Sequence[BandMarketPost],
    *,
    comparables: Sequence[BandMarketPost] | None = None,
    now: datetime | None = None,
) -> list[BandMarketPost]:
    """Attach a deterministic unsold reason to every zero-comment post."""
    anchor = _as_kst(now or kst_now())
    pool = list(comparables if comparables is not None else posts)
    sold = [post for post in pool if post.is_sold]
    diagnosed: list[BandMarketPost] = []
    for post in posts:
        if post.is_sold:
            diagnosed.append(replace(post, unsold_reason=""))
            continue
        same_group = [
            _sold_price(item)
            for item in sold
            if item.gender_target == post.gender_target
            and item.category == post.category
        ]
        same_category = [
            _sold_price(item)
            for item in sold
            if item.category == post.category
        ]
        reference = same_group or same_category or [_sold_price(item) for item in sold]
        median = _median(reference)
        price = max(0, int(post.list_price_krw))
        overpriced = bool(
            median > 0
            and price > 0
            and (price >= median * 1.2 or price - median >= 2_000)
        )
        women_kids_over = (
            post.gender_target in {"WOMEN", "KIDS"} and price > 5_000
        )
        if post.read_count < 5:
            reason = "노출부족"
        elif overpriced:
            reason = "가격과다"
        elif women_kids_over:
            reason = "여성/아동 단가초과"
        elif _season_mismatch(post, anchor):
            reason = "시즌불일치"
        elif _is_extreme_size(post.size, post.gender_target):
            reason = "비인기사이즈"
        else:
            reason = "브랜드·디자인 약세"
        diagnosed.append(replace(post, unsold_reason=reason))
    return diagnosed

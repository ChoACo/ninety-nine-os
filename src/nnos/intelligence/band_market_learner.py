"""Read-only BAND history learning, unsold diagnosis, and learned pricing."""

from __future__ import annotations

import hashlib
import logging
import re
import urllib.request
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import numpy as np
from bs4 import BeautifulSoup
from PIL import Image

from nnos.channels.band.shell_band.band_sold_scanner import (
    BAND_NAME_LINK_SELECTOR,
    COMMENT_COLLECTION_SELECTOR,
    COMMENT_COUNT_BTN_SELECTOR,
    COMMENT_COUNT_VALUE_SELECTOR,
    MY_POSTS_URL,
    POST_AUTHOR_LINK_SELECTOR,
    POST_BODY_TEXT_SELECTOR,
    POST_BODY_WRAP_SELECTOR,
    POST_COUNT_VIEW_SELECTOR,
    canonicalize_post_url,
)
from nnos.config.paths import default_app_root
from nnos.domain.entities import KST, Sku, kst_now
from nnos.gpu.visual_embedder import LocalSiglipVisualEmbedder
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE, normalize_brand_key
from nnos.ledger.band_learning_repo import (
    BandLearningRepository,
    BandMarketPost,
)
from nnos.ledger.connection import LedgerDatabase

logger = logging.getLogger(__name__)

DEFAULT_THUMB_ROOT = default_app_root() / "band_learning_thumbs"
_LEADER_BID_PATTERN = re.compile(r"@[^\s@]+\s+(\d{1,3})(?!\d)")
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
    labeled = re.search(
        r"(?:사이즈|size)\s*[:：]?\s*"
        r"(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|프리|FREE|원사이즈)",
        source,
        re.IGNORECASE,
    )
    if labeled:
        found.append(labeled.group(1))
    for match in re.finditer(
        r"(?<![A-Za-z])(XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL)(?![A-Za-z])",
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
    selectors = (
        f'{COMMENT_COLLECTION_SELECTOR} .comment',
        f'{COMMENT_COLLECTION_SELECTOR} li',
        ".commentItem",
        ".comment_item",
        "li.comment",
        '[data-viewname*="Comment"] .txt',
    )
    for selector in selectors:
        for node in card.select(selector):
            text = clean_band_comment_text(node.get_text(" ", strip=True))
            if not text or text in seen:
                continue
            seen.add(text)
            comments.append(text)
            if len(comments) >= 20:
                return comments
    return comments


def _extract_thumbnail(card: Any) -> str:
    image_selectors = (
        '[data-viewname="DPostPhotoListView"] img',
        '[data-viewname*="Photo"] img',
        'figure img',
        '.postPhoto img',
        'img',
    )
    for selector in image_selectors:
        for node in card.select(selector):
            for attribute in ("src", "data-src", "data-original", "data-lazy-src"):
                value = str(node.get(attribute) or "").strip()
                lowered = value.casefold()
                if not value.startswith(("http://", "https://")):
                    continue
                if any(
                    token in lowered
                    for token in (
                        "icon", "emoji", "sticker", "emoticon", "profile", "logo", "badge"
                    )
                ):
                    continue
                return value
    for node in card.select('[style*="background-image"]'):
        style = str(node.get("style") or "")
        match = re.search(r"url\(['\"]?([^'\")]+)", style)
        if match and match.group(1).startswith(("http://", "https://")):
            return match.group(1)
    return ""


def _extract_photo_urls(card: Any) -> tuple[str, ...]:
    photos: list[str] = []
    for node in card.select(
        '[data-viewname="DPostPhotoListView"] img, [data-viewname*="Photo"] img, '
        'figure img, .postPhoto img, img'
    ):
        for attribute in ("src", "data-src", "data-original", "data-lazy-src"):
            value = str(node.get(attribute) or "").strip()
            lowered = value.casefold()
            if value.startswith(("http://", "https://")) and not any(
                word in lowered for word in ("icon", "emoji", "sticker", "profile", "logo", "badge")
            ):
                if value not in photos:
                    photos.append(value)
                break
    return tuple(photos)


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


@dataclass(frozen=True, slots=True)
class BandPriceRecommendation:
    """Learned price plus the evidence used to reach it."""

    price_krw: int
    confidence: float
    sold_samples: int
    unsold_samples: int
    resistance_ceiling_krw: int | None
    rationale: str
    learned: bool = True


def _round_1000(amount: int) -> int:
    return int((int(amount) + 500) // 1_000) * 1_000


def _percentile_25(values: Sequence[int]) -> int | None:
    usable = sorted(int(value) for value in values if int(value) > 0)
    if not usable:
        return None
    rank = max(1, (len(usable) + 3) // 4)
    return usable[min(len(usable) - 1, rank - 1)]


def _weighted_median(values: Sequence[tuple[int, float]]) -> int:
    usable = [(int(value), max(0.0001, float(weight))) for value, weight in values if value > 0]
    if not usable:
        return 0
    usable.sort(key=lambda item: item[0])
    total = sum(weight for _value, weight in usable)
    midpoint = total / 2.0
    running = 0.0
    for value, weight in usable:
        running += weight
        if running >= midpoint:
            return value
    return usable[-1][0]


def _metadata_score(post: BandMarketPost, sku: Sku) -> float:
    brand = 1.0 if brands_match(post.brand, sku.brand) else 0.0
    category = 1.0 if post.category and post.category == sku.category else 0.0
    gender = (
        1.0
        if post.gender_target == getattr(sku.gender_target, "value", sku.gender_target)
        else 0.0
    )
    size = 1.0 if post.size and normalize_size(post.size) == normalize_size(sku.size) else 0.0
    base = 0.40 * brand + 0.25 * category + 0.20 * gender + 0.15 * size
    sku_text = " ".join(
        (
            sku.title,
            sku.description,
            sku.condition_grade,
            str(sku.attributes.get("condition") or ""),
            str(sku.attributes.get("material") or ""),
        )
    )
    sku_features = set(_band_feature_tags(sku_text))
    if not sku_features:
        return base
    total_weight = sum(_BAND_FEATURE_WEIGHTS[tag] for tag in sku_features)
    matched_weight = sum(
        _BAND_FEATURE_WEIGHTS[tag]
        for tag in sku_features.intersection(post.feature_tags)
    )
    feature_score = matched_weight / total_weight if total_weight else 0.0
    return 0.85 * base + 0.15 * feature_score


def _fallback_price(sku: Sku) -> int:
    gender = str(getattr(sku.gender_target, "value", sku.gender_target) or "").upper()
    price = {"MEN": 8_000, "WOMEN": 5_000, "KIDS": 5_000, "UNISEX": 7_000}.get(
        gender, 5_000
    )
    text = f"{sku.category} {sku.title}".casefold()
    if _contains_any(text, _PADDING_TOKENS):
        price += 5_000
    elif _contains_any(text, _LIGHT_OUTERWEAR_TOKENS):
        price += 2_000
    return _round_1000(price)


def _sku_image_path(db: LedgerDatabase, sku: Sku) -> Path | None:
    for key in (
        "representative_image_path",
        "primary_image_path",
        "thumbnail_path",
        "image_path",
        "band_thumbnail_path",
    ):
        value = sku.attributes.get(key)
        if isinstance(value, str) and value.strip():
            path = Path(value)
            if path.is_file():
                return path
    with db.read_connection() as conn:
        rows = conn.execute(
            """
            SELECT original_path, studio_path, is_primary, sort_order
            FROM sku_media WHERE sku_id = ?
            ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
            """,
            (sku.sku_id,),
        ).fetchall()
    for row in rows:
        for key in ("studio_path", "original_path"):
            value = str(row[key] or "").strip()
            if value and Path(value).is_file():
                return Path(value)
    return None


class BandLearnedPricer:
    """Price a SKU from similar sold positives and unsold resistance samples."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        embedder: object | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.repo = BandLearningRepository(db)
        self._embedder = embedder
        self._clock = clock or kst_now
        self._cache_at: datetime | None = None
        self._cache_days = 0
        self._cache_posts: list[BandMarketPost] = []
        self._cache_vectors: dict[str, np.ndarray] = {}
        self._sku_vectors: dict[str, np.ndarray] = {}
        self._loaded_sku_ids: set[str] = set()

    def _now(self) -> datetime:
        return _as_kst(self._clock())

    def invalidate_cache(self) -> None:
        self._cache_at = None
        self._cache_posts = []
        self._cache_vectors = {}
        self._sku_vectors = {}
        self._loaded_sku_ids = set()

    def _load_samples(self, days: int) -> tuple[list[BandMarketPost], dict[str, np.ndarray]]:
        now = self._now()
        if (
            self._cache_at is not None
            and self._cache_days == days
            and now - self._cache_at < timedelta(minutes=10)
        ):
            return self._cache_posts, self._cache_vectors
        posts = self.repo.list_recent_posts(days, now=now)
        vectors = {
            post_uid: vector
            for post_uid, _metadata, vector in self.repo.load_visual_index(
                days, now=now
            )
        }
        self._cache_at = now
        self._cache_days = days
        self._cache_posts = posts
        self._cache_vectors = vectors
        return posts, vectors

    def _load_sku_vectors(self, sku_ids: Iterable[str]) -> None:
        requested = {
            str(sku_id).strip()
            for sku_id in sku_ids
            if str(sku_id).strip() and str(sku_id).strip() not in self._loaded_sku_ids
        }
        if not requested:
            return
        ordered_ids = sorted(requested)
        loaded: dict[str, np.ndarray] = {}
        try:
            with self.db.read_connection() as conn:
                for offset in range(0, len(ordered_ids), 400):
                    batch = ordered_ids[offset : offset + 400]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""
                        SELECT sku_id, vector_dim, front_embedding_f16
                        FROM sku_embeddings
                        WHERE sku_id IN ({placeholders});
                        """,
                        tuple(batch),
                    ).fetchall()
                    for row in rows:
                        try:
                            dimension = int(row["vector_dim"])
                            blob = bytes(row["front_embedding_f16"])
                            if dimension <= 0 or len(blob) != dimension * 2:
                                continue
                            vector = np.frombuffer(blob, dtype=np.float16).astype(
                                np.float32
                            )
                            if vector.size != dimension or not np.isfinite(vector).all():
                                continue
                            norm = float(np.linalg.norm(vector))
                            if norm > 0:
                                vector /= norm
                                loaded[str(row["sku_id"])] = vector
                        except (TypeError, ValueError, OverflowError):
                            logger.info(
                                "Skipping malformed cached SKU embedding for %s",
                                row["sku_id"],
                            )
        except Exception:
            logger.info("Cached SKU embeddings unavailable", exc_info=True)
        self._sku_vectors.update(loaded)
        self._loaded_sku_ids.update(requested)

    def prepare(self, skus: Iterable[Sku], *, days: int = 60) -> None:
        """Warm history and saved visual vectors before pricing a SKU batch."""
        self._load_samples(max(1, int(days)))
        self._load_sku_vectors(sku.sku_id for sku in skus)

    def recommend(
        self,
        sku: Sku,
        *,
        current_price_krw: int | None = None,
        min_price_krw: int = 3_000,
        max_price_krw: int = 20_000,
        days: int = 60,
        allow_live_embedding: bool = False,
    ) -> BandPriceRecommendation:
        """Return the learned price, or the shell baseline when history is sparse."""
        del current_price_krw, allow_live_embedding
        minimum = max(0, int(min_price_krw))
        maximum = max(minimum, int(max_price_krw))
        posts, vectors = self._load_samples(max(1, int(days)))
        if sku.sku_id not in self._loaded_sku_ids:
            self._load_sku_vectors((sku.sku_id,))
        sku_vector = self._sku_vectors.get(sku.sku_id)

        scored: list[tuple[float, BandMarketPost]] = []
        for post in posts:
            vector = vectors.get(post.post_uid)
            visual = 0.0
            if (
                vector is not None
                and sku_vector is not None
                and vector.size == sku_vector.size
            ):
                visual = float(np.clip(np.dot(vector, sku_vector), -1.0, 1.0))
            similarity = 0.60 * visual + 0.40 * _metadata_score(post, sku)
            if similarity > 0:
                scored.append((similarity, post))
        sold_samples = [
            (similarity, post)
            for similarity, post in sorted(scored, key=lambda item: -item[0])
            if post.is_sold
        ][:10]
        unsold_samples = [
            (similarity, post)
            for similarity, post in sorted(scored, key=lambda item: -item[0])
            if not post.is_sold
        ][:10]
        if len(sold_samples) < 2:
            fallback = _fallback_price(sku)
            price = max(minimum, min(maximum, _round_1000(fallback)))
            return BandPriceRecommendation(
                price_krw=price,
                confidence=0.25,
                sold_samples=len(sold_samples),
                unsold_samples=len(unsold_samples),
                resistance_ceiling_krw=None,
                rationale=(
                    "밴드학습 폴백: 유사 판매 표본 부족 · "
                    f"shell 기준 {fallback:,}원 → {price:,}원"
                ),
                learned=False,
            )

        sold_estimate = _weighted_median(
            [(_sold_price(post), similarity) for similarity, post in sold_samples]
        )
        resistance = _percentile_25(
            [post.list_price_krw for _similarity, post in unsold_samples]
        )
        price = sold_estimate
        adjusted = False
        if resistance is not None and price >= resistance:
            gap = price - resistance
            drop = 2_000 if gap >= 3_000 else 1_000
            price = max(minimum, resistance - drop)
            adjusted = True
        price = max(minimum, min(maximum, _round_1000(price)))
        confidence = min(
            0.95,
            0.60 + 0.05 * min(len(sold_samples), 5) + 0.03 * min(len(unsold_samples), 3),
        )
        rationale_parts = [
            "밴드학습",
            f"유사판매 {len(sold_samples)}건 중앙 {sold_estimate:,}원",
        ]
        if resistance is not None:
            rationale_parts.append(f"미판매 저항선 {resistance:,}원")
        if adjusted:
            rationale_parts.append("저항선 아래로 자동 하향")
        rationale_parts.append(f"→ {price:,}원")
        return BandPriceRecommendation(
            price_krw=price,
            confidence=round(confidence, 3),
            sold_samples=len(sold_samples),
            unsold_samples=len(unsold_samples),
            resistance_ceiling_krw=resistance,
            rationale=" · ".join(rationale_parts),
            learned=True,
        )

    price_for = recommend


class BandHistoryCollector:
    """Read-only BAND collector for 60-day feeds and two-account own posts."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        storage: object | None = None,
        accounts_store: object | None = None,
        thumb_root: str | Path | None = None,
        embedder: object | None = None,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self.repo = BandLearningRepository(db)
        self.storage = storage
        self.thumb_root = Path(thumb_root) if thumb_root is not None else DEFAULT_THUMB_ROOT
        self._accounts_store = accounts_store
        self._embedder = embedder
        self._clock = clock or kst_now

    def _now(self) -> datetime:
        return _as_kst(self._clock())

    @staticmethod
    def _post_is_older_than(post: BandMarketPost, cutoff: datetime) -> bool:
        parsed = parse_posted_at(post.posted_at)
        if not parsed:
            return False
        try:
            posted_at = datetime.fromisoformat(parsed)
        except ValueError:
            return False
        return _as_kst(posted_at) < _as_kst(cutoff)

    def _accounts(self) -> Any:
        if self._accounts_store is not None:
            return self._accounts_store
        from nnos.channels.band.shell_band.band_accounts import BandAccounts

        if self.storage is not None and hasattr(self.storage, "app_root"):
            root = Path(self.storage.app_root) / "band"  # type: ignore[attr-defined]
        else:
            root = None
        self._accounts_store = BandAccounts(root)
        return self._accounts_store

    def collect_band_feed(
        self,
        days: int = 60,
        max_posts: int = 1_500,
        *,
        skip_existing_closed: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[BandMarketPost]:
        """Scroll the target band feed until five consecutive posts are older than the window."""
        started_at = _iso(self._now())
        cutoff = self._now() - timedelta(days=max(1, int(days)))
        posts: list[BandMarketPost] = []
        stale_streak = 0
        seen: dict[str, BandMarketPost] = {}
        known: dict[str, BandMarketPost] = {}
        closed_uids: set[str] = set()
        from nnos.channels.band.shell_band.band_session import DEFAULT_BAND_URL

        page = self._open_account_page("default", DEFAULT_BAND_URL)
        try:
            for iteration in range(max(1, int(max_posts) // 10 + 5)):
                parsed = parse_band_posts_html(
                    page.content(),
                    account_id="feed",
                    is_own_post=False,
                    now=self._now(),
                )
                if skip_existing_closed:
                    known.update(
                        self.repo.get_posts_by_uids([post.post_uid for post in parsed])
                    )
                new_posts = []
                for post in parsed:
                    if post.post_uid in seen:
                        continue
                    previous = known.get(post.post_uid)
                    if previous is not None and self._post_is_older_than(
                        previous, self._now() - timedelta(hours=24)
                    ) and (previous.is_sold or previous.comment_count == post.comment_count):
                        seen[post.post_uid] = previous
                        closed_uids.add(post.post_uid)
                        continue
                    new_posts.append(post)
                if not new_posts and iteration > 0:
                    self._scroll(page)
                    continue
                for post in new_posts:
                    seen[post.post_uid] = post
                    if self._post_is_older_than(post, cutoff):
                        stale_streak += 1
                        if stale_streak >= 5:
                            posts = [
                                item
                                for item in seen.values()
                                if not self._post_is_older_than(item, cutoff)
                            ]
                            active_posts = [
                                item for item in posts[:max_posts]
                                if item.post_uid not in closed_uids
                            ]
                            return self._finalize(
                                active_posts,
                                scope="FEED_60D",
                                started_at=started_at,
                                days=days,
                                progress_callback=progress_callback,
                            )
                    else:
                        stale_streak = 0
                if len(seen) >= max_posts:
                    break
                self._scroll(page)
                if progress_callback is not None:
                    progress_callback(
                        min(len(seen), max_posts), max_posts, "밴드 60일 피드 수집 중..."
                    )
        finally:
            self._close_session("default")
        posts = [
            item
            for item in seen.values()
            if not self._post_is_older_than(item, cutoff)
        ]
        return self._finalize(
            [item for item in posts[:max_posts] if item.post_uid not in closed_uids],
            scope="FEED_60D",
            started_at=started_at,
            days=days,
            progress_callback=progress_callback,
        )

    def collect_own_posts(
        self,
        accounts: Sequence[str] = ("default", "slot2"),
        days: int = 30,
        max_posts: int = 2_000,
        *,
        background: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[BandMarketPost]:
        """Scan ``/my/post`` for each account across full infinite scroll up to ``days``.

        ``background=False`` closes any headless connection first and reopens
        the dedicated Chrome profile visibly so the owner can watch the scan.
        Comment toggles are clicked only to read hidden text; posts are never
        edited or deleted.
        """
        started_at = _iso(self._now())
        cutoff = self._now() - timedelta(days=max(1, int(days)))
        collected: dict[str, BandMarketPost] = {}
        account_ids = tuple(str(account) for account in accounts if str(account))
        max_scrolls = max(120, int(max_posts) // 4 + 20)
        for index, account_id in enumerate(account_ids, start=1):
            page = self._open_account_page(
                account_id, MY_POSTS_URL, background=background
            )
            try:
                from nnos.channels.band.shell_band.band_sold_scanner import BandSoldScanner

                if not BandSoldScanner._open_my_posts_page(page):
                    continue
                seen: dict[str, BandMarketPost] = {}
                stale_scrolls = 0
                past_cutoff_batches = 0
                for _ in range(max_scrolls):
                    self._expand_own_post_comments(page)
                    parsed = parse_band_posts_html(
                        page.content(),
                        account_id=account_id,
                        is_own_post=True,
                        now=self._now(),
                    )
                    before_seen = len(seen)
                    batch_oldest: datetime | None = None
                    for post in parsed:
                        seen.setdefault(post.post_uid, post)
                        posted = parse_posted_at(post.posted_at, now=self._now())
                        if posted:
                            dt = datetime.fromisoformat(posted)
                            if batch_oldest is None or dt < batch_oldest:
                                batch_oldest = dt
                    if progress_callback is not None:
                        progress_callback(
                            index,
                            len(account_ids),
                            f"{account_id} 내 게시글 스캔 중… ({len(seen):,}건 수집)",
                        )
                    if len(seen) >= max_posts:
                        break
                    if batch_oldest is not None and batch_oldest < cutoff:
                        past_cutoff_batches += 1
                        if past_cutoff_batches >= 2:
                            break
                    else:
                        past_cutoff_batches = 0
                    grew = self._scroll_to_bottom_and_wait(page)
                    if len(seen) == before_seen and not grew:
                        stale_scrolls += 1
                        if stale_scrolls >= 4:
                            break
                    else:
                        stale_scrolls = 0
                for post in seen.values():
                    posted = parse_posted_at(post.posted_at, now=self._now())
                    if posted and datetime.fromisoformat(posted) < cutoff:
                        continue
                    collected[post.post_uid] = post
            finally:
                self._close_session(account_id)
            if progress_callback is not None:
                progress_callback(
                    index,
                    len(account_ids),
                    f"{account_id} 내 게시글 스캔 완료 ({len(collected):,}건 누적)",
                )
        return self._finalize(
            list(collected.values()),
            scope="MY_POSTS_30D",
            started_at=started_at,
            days=days,
            progress_callback=progress_callback,
        )

    def _finalize(
        self,
        posts: list[BandMarketPost],
        *,
        scope: str,
        started_at: str,
        days: int,
        progress_callback: Callable[[int, int, str], None] | None,
    ) -> list[BandMarketPost]:
        cached = [self._cache_thumbnail(post) for post in posts]
        embedded = self._embed_posts(cached)
        comparables = self.repo.list_recent_posts(
            max(90, int(days)), now=self._now()
        )
        diagnosed = diagnose_unsold_posts(
            embedded,
            comparables=[*comparables, *embedded],
            now=self._now(),
        )
        if diagnosed:
            confirmed_solo: dict[str, int] = {}
            post_uids = [post.post_uid for post in diagnosed if post.post_uid]
            with self.db.read_connection() as conn:
                for offset in range(0, len(post_uids), 400):
                    batch = post_uids[offset : offset + 400]
                    placeholders = ", ".join("?" for _ in batch)
                    rows = conn.execute(
                        f"""
                        SELECT post_uid, sold_price_krw, list_price_krw
                        FROM band_market_posts
                        WHERE unsold_reason = 'CONFIRMED_BAND_ONLY'
                          AND post_uid IN ({placeholders});
                        """,
                        tuple(batch),
                    ).fetchall()
                    confirmed_solo.update(
                        {
                            str(row["post_uid"]): int(
                                row["sold_price_krw"] or row["list_price_krw"] or 0
                            )
                            for row in rows
                        }
                    )
            self.repo.upsert_posts(diagnosed)
            if confirmed_solo:
                with self.db.write_transaction() as conn:
                    conn.executemany(
                        """
                        UPDATE band_market_posts
                        SET is_sold = 1,
                            sold_price_krw = ?,
                            unsold_reason = 'CONFIRMED_BAND_ONLY'
                        WHERE post_uid = ?;
                        """,
                        [
                            (sold_price, post_uid)
                            for post_uid, sold_price in confirmed_solo.items()
                        ],
                    )
        sold_count = sum(1 for post in diagnosed if post.is_sold)
        self.repo.record_learning_run(
            scope=scope,
            total_scanned=len(diagnosed),
            sold_count=sold_count,
            unsold_count=len(diagnosed) - sold_count,
            started_at=started_at,
            finished_at=_iso(self._now()),
        )
        if progress_callback is not None:
            progress_callback(len(diagnosed), len(diagnosed), "밴드 학습 저장 완료")
        return diagnosed

    def _cache_thumbnail(self, post: BandMarketPost) -> BandMarketPost:
        url = post.thumbnail_path.strip()
        if not url.startswith(("http://", "https://")):
            return post
        try:
            suffix = Path(urlsplit(url).path).suffix.casefold()
            if suffix not in {".jpg", ".jpeg", ".png", ".webp"}:
                suffix = ".jpg"
            self.thumb_root.mkdir(parents=True, exist_ok=True)
            target = self.thumb_root / (
                hashlib.sha256(url.encode("utf-8")).hexdigest()[:32] + suffix
            )
            if not target.is_file():
                request = urllib.request.Request(
                    url,
                    headers={"User-Agent": "Mozilla/5.0 NinetyNineOS-BandLearning/1.0"},
                )
                with urllib.request.urlopen(request, timeout=20) as response:
                    data = response.read(8 * 1024 * 1024 + 1)
                if len(data) > 8 * 1024 * 1024:
                    return post
                target.write_bytes(data)
            return replace(post, thumbnail_path=str(target))
        except Exception as exc:
            logger.info("BAND thumbnail cache skipped: %s", exc)
            return post

    def _embed_posts(self, posts: list[BandMarketPost]) -> list[BandMarketPost]:
        targets = [
            (index, Path(post.thumbnail_path))
            for index, post in enumerate(posts)
            if post.thumbnail_path and Path(post.thumbnail_path).is_file()
        ]
        if not targets:
            return posts
        embedder = self._embedder or LocalSiglipVisualEmbedder()
        try:
            updated = list(posts)
            for offset in range(0, len(targets), 32):
                batch = targets[offset : offset + 32]
                images: list[Image.Image] = []
                indexes: list[int] = []
                for index, path in batch:
                    try:
                        with Image.open(path) as image:
                            images.append(image.convert("RGB").copy())
                        indexes.append(index)
                    except Exception as exc:
                        logger.info("BAND learning image skipped: %s", exc)
                if not images:
                    continue
                vectors = embedder.embed_images(images)
                if getattr(vectors, "ndim", 0) != 2 or vectors.shape[0] != len(indexes):
                    continue
                for row, index in enumerate(indexes):
                    vector = np.asarray(vectors[row], dtype=np.float32).reshape(-1)
                    norm = float(np.linalg.norm(vector))
                    if vector.size == 0 or norm <= 0:
                        continue
                    normalized = (vector / norm).astype(np.float32)
                    updated[index] = replace(
                        updated[index],
                        visual_embedding=normalized.tobytes(),
                        embedding_dim=int(normalized.size),
                    )
            return updated
        except Exception as exc:
            logger.warning("BAND learning embedding skipped: %s", exc)
            return posts
        finally:
            unload = getattr(embedder, "unload", None)
            if callable(unload):
                try:
                    unload()
                except Exception:
                    logger.debug("BAND learning embedder unload failed", exc_info=True)

    def _open_account_page(
        self, account_id: str, url: str, *, background: bool = True
    ) -> Any:
        from playwright.sync_api import sync_playwright

        accounts = self._accounts().load()
        account = next(
            (item for item in accounts if str(getattr(item, "id", "")) == account_id),
            None,
        )
        if account is None:
            raise RuntimeError(f"밴드 계정을 찾을 수 없습니다: {account_id}")
        session = self._accounts().session(account)
        if not background:
            try:
                connected = bool(session.status().get("connected"))
            except Exception:
                connected = False
            if connected:
                try:
                    session.close()
                except Exception as exc:
                    logger.warning(
                        "BAND visible reopen close failed for %s: %s", account_id, exc
                    )
        state = session.open(background=background)
        if not state.get("connected"):
            raise RuntimeError(f"밴드 계정 연결 실패: {account_id}")
        self._active_pages = getattr(self, "_active_pages", {})
        self._active_sessions = getattr(self, "_active_sessions", {})
        playwright = sync_playwright().start()
        try:
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            from nnos.channels.band.shell_band.band_session import acquire_band_page

            page = acquire_band_page(browser.contexts[0], url)
            page.set_default_timeout(12_000)
            page.goto(url)
            self._active_pages[account_id] = page
            self._active_sessions[account_id] = (session, playwright)
            return page
        except Exception:
            playwright.stop()
            session.close()
            raise

    def _close_session(self, account_id: str) -> None:
        active = getattr(self, "_active_sessions", {}).pop(account_id, None)
        getattr(self, "_active_pages", {}).pop(account_id, None)
        if active is not None:
            session, playwright = active
            try:
                session.close()
            except Exception as exc:
                logger.warning("BAND learning session close failed: %s", exc)
            try:
                playwright.stop()
            except Exception as exc:
                logger.warning("BAND learning Playwright close failed: %s", exc)

    @staticmethod
    def _expand_own_post_comments(page: Any) -> int:
        """Click read-only comment toggles so collapsed comment text is readable."""
        script = r"""
        () => {
          const cards = Array.from(document.querySelectorAll(
            'article.cContentsCard._postMainWrap, article, div.cCard'
          ));
          const clickedButtons = new Set();
          let clicked = 0;
          for (const card of cards) {
            const countNode = card.querySelector(
              'button.comment._commentCountBtn span.count, button.comment._commentCountBtn'
            );
            const match = countNode ? (countNode.textContent || '').match(/(\d+)/) : null;
            const count = match ? parseInt(match[1], 10) : 0;
            const collection = card.querySelector(
              '[data-viewname="DPostCommentMainView"] [data-viewname="DCommentListCollectionView"]'
            );
            const visible = collection
              ? collection.querySelectorAll('li, .commentItem, .comment_item, li.comment').length
              : 0;
            if (count <= 0 || visible > 0) continue;
            const toggle = card.querySelector(
              'button.commentToggle._commentToggleBtn, button.comment._commentCountBtn'
            );
            if (!toggle || clickedButtons.has(toggle)) continue;
            clickedButtons.add(toggle);
            toggle.click();
            clicked += 1;
          }
          return clicked;
        }
        """
        try:
            clicked = int(page.evaluate(script) or 0)
        except Exception as exc:
            logger.debug("BAND comment expansion skipped: %s", exc)
            return 0
        if clicked > 0:
            try:
                page.wait_for_timeout(350)
            except Exception:
                pass
        return clicked

    @staticmethod
    def _scroll(page: Any) -> None:
        try:
            page.evaluate(
                "() => { window.scrollTo(0, document.documentElement.scrollHeight); }"
            )
            page.wait_for_timeout(600)
        except Exception:
            return

    @staticmethod
    def _scroll_to_bottom_and_wait(
        page: Any,
        *,
        max_wait_polls: int = 6,
        poll_ms: int = 300,
    ) -> bool:
        """Jump to the true bottom of Band infinite scroll and wait for XHR growth."""
        measure_script = """
        () => {
          const docH = Math.max(
            document.documentElement ? document.documentElement.scrollHeight : 0,
            document.body ? document.body.scrollHeight : 0
          );
          const cards = document.querySelectorAll(
            'article.cContentsCard._postMainWrap, article, div.cCard'
          ).length;
          return [docH, cards];
        }
        """
        jump_script = """
        () => {
          const docH = Math.max(
            document.documentElement ? document.documentElement.scrollHeight : 0,
            document.body ? document.body.scrollHeight : 0
          );
          window.scrollTo(0, docH);
          const containers = document.querySelectorAll(
            'main, [data-viewname="DMyWritingPostListView"], .cPostList'
          );
          for (const el of containers) {
            if (el && el.scrollHeight > el.clientHeight) {
              el.scrollTop = el.scrollHeight;
            }
          }
        }
        """
        try:
            before = page.evaluate(measure_script)
            has_before = isinstance(before, (list, tuple)) and len(before) >= 2
            before_h = int(before[0]) if has_before else 0
            before_c = int(before[1]) if has_before else 0
            page.evaluate(jump_script)
            for _ in range(max(1, int(max_wait_polls))):
                page.wait_for_timeout(max(100, int(poll_ms)))
                after = page.evaluate(measure_script)
                has_after = isinstance(after, (list, tuple)) and len(after) >= 2
                after_h = int(after[0]) if has_after else 0
                after_c = int(after[1]) if has_after else 0
                if after_h > before_h or after_c > before_c:
                    return True
            return False
        except Exception:
            return False


__all__ = [
    "BandHistoryCollector",
    "BandLearnedPricer",
    "BandPriceRecommendation",
    "BandSaleSignal",
    "DEFAULT_THUMB_ROOT",
    "brands_match",
    "clean_band_comment_text",
    "detect_brand",
    "detect_category",
    "detect_gender",
    "detect_size",
    "diagnose_unsold_posts",
    "BAND_AUCTION_CLOSE_HOUR_KST",
    "evaluate_band_sale_signal",
    "is_band_post_before_auction_close",
    "normalize_size",
    "parse_band_posts_html",
    "parse_posted_at",
    "parse_price_krw",
]

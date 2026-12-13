"""Live cascading marketplace pricing ported from Ninety-Nine Shell.

The module is deliberately stdlib-only. ``BunjangMarketPriceClient`` uses
Bunjang's current public search API, then the public Karrot and Joongna search
pages if domestic samples remain insufficient. An injectable ``HttpTransport``
keeps tests deterministic, and every request failure degrades to the next tier.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import statistics
import threading
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from html import unescape
from html.parser import HTMLParser
from typing import Any, Literal, Protocol, cast, runtime_checkable
from urllib.parse import quote, quote_plus, urlencode, urljoin
from urllib.request import Request, urlopen

from nnos.domain.catalog_copy import protect_vintage_price
from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import canonical_brand, is_luxury_brand
from nnos.gpu.semantic_reranker import LocalSemanticReranker
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE
from nnos.intelligence.deterministic_query import DeterministicQueryBuilder
from nnos.intelligence.visual_reranker import VisualMarketReranker
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository
from nnos.ledger.visual_vector_repo import VisualVectorRepository

# Keep the historical constant name as a compatibility alias; find_v2 itself
# returned 404 during the direct live verification on 2026-12-04.
BUNJANG_SEARCH_URL = "https://api.bunjang.co.kr/api/search/v8/web/search"
BUNJANG_FIND_URL = BUNJANG_SEARCH_URL
def _bunjang_price_concurrency() -> int:
    try:
        return max(1, min(12, int(os.environ.get("NNOS_BUNJANG_PRICE_CONCURRENCY", "5"))))
    except ValueError:
        return 5


_BUNJANG_PRICE_SEMAPHORE = threading.BoundedSemaphore(_bunjang_price_concurrency())

BUNJANG_SIMILAR_PRODUCTS_URL = "https://api.bunjang.co.kr/api/rec/v3/products/product-detail"
KARROT_SEARCH_URL = "https://www.daangn.com/kr/buy-sell/"
JOONGNA_SEARCH_URL = "https://web.joongna.com/search/"
FRUITSFAMILY_SEARCH_URL = "https://fruitsfamily.com/search/"
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_USER_AGENT = "NinetyNineOS/2.1 (local desktop app)"
MIN_VALID_PRICE_KRW = 501
MAX_VALID_PRICE_KRW = 100_000_000
MIN_APPAREL_PRICE_KRW = 8_000
MIN_MARKET_SAMPLE_COUNT = 3
MAX_RESPONSE_BYTES = 5_000_000
RECOMMENDATION_RATIO = 0.90
HTML_FALLBACK_TIMEOUT_SECONDS = 3.0
PLATFORM_CIRCUIT_BREAKER_FAILURES = 3
PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 120.0
NEW_RETAIL_TITLE_TERMS = (
    "미개봉",
    "새상품",
    "택달린",
    "택 달린",
    "백화점 정가",
    "공홈 정가",
    "정품 새제품",
    "정품 새 상품",
    "새제품",
    "미사용 새상품",
)

_KOREAN_BRAND_ALIASES = {key: korean for key, (korean, _english) in BRAND_ALIAS_TABLE.items()}

SOLD_WORDS = (
    "판매완료",
    "거래완료",
    "판매 완료",
    "거래 완료",
    "sold out",
    "sold",
    "outofstock",
)
AVAILABLE_WORDS = ("판매중", "판매 중", "구매 가능", "available", "instock")

UI_NOISE_KEYWORDS = frozenset(
    {
        "거래 가능만 보기",
        "거래가능만 보기",
        "가격",
        "thumbnail",
        "썸네일",
        "필터",
        "정렬",
        "더보기",
        "카테고리",
        "전체보기",
        "배송비",
        "무료배송",
        "안전거래",
        "번개페이",
    }
)
UI_NOISE_KEYS = frozenset(re.sub(r"\s+", "", keyword).casefold() for keyword in UI_NOISE_KEYWORDS)
LOW_PRICE_CATEGORY_TERMS = (
    "액세서리",
    "악세서리",
    "모자",
    "벨트",
    "스카프",
    "키링",
    "주얼리",
    "가방",
    "목도리",
    "머플러",
    "비니",
    "볼캡",
    "넥타이",
    "장갑",
    "양말",
    "손수건",
)
COMMON_NON_CLOTHING_TERMS = (
    "쇼핑백",
    "박스",
    "수선",
    "삽니다",
    "구해요",
    "교환원함",
    "교환구함",
    "교환해요",
    "매입",
    "구매대행",
    "대여",
)
GENDER_EXCLUSION_TERMS: dict[GenderTarget, tuple[str, ...]] = {
    GenderTarget.KIDS: ("성인", "남성용", "여성용", "남자 100", "여성 66"),
    GenderTarget.WOMEN: ("남성", "남자", "맨즈", "mens", "키즈", "아동", "주니어"),
    GenderTarget.MEN: (
        "여성",
        "여자",
        "우먼",
        "레이디",
        "women",
        "ladies",
        "키즈",
        "아동",
        "주니어",
        "베이비",
    ),
    GenderTarget.UNISEX: ("키즈", "아동", "주니어", "베이비"),
}
KIDS_LISTING_TERMS = (
    "아동",
    "주니어",
    "유아",
    "키즈",
    "kids",
    "junior",
    "youth",
    "baby",
    "베이비",
    "초등",
    "남아",
    "여아",
    "토들러",
    "toddler",
)
_KIDS_SIZE_RE = re.compile(
    r"(?<![0-9a-z])(?:10[0-9]|1[1-5][0-9]|160)\s*호(?![0-9])"
    r"|(?<![0-9a-z])(?:[2-8]t)(?![0-9a-z])",
    re.IGNORECASE,
)
_MALE_ONLY_TERMS = ("남성", "남자", "남성용", "맨즈", "mens", "men", "male")
_FEMALE_ONLY_TERMS = (
    "여성",
    "여자",
    "여성용",
    "우먼",
    "레이디",
    "women",
    "woman",
    "ladies",
    "female",
)
_UNISEX_TERMS = ("공용", "남녀공용", "유니섹스", "unisex")

CORE_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("원피스",), "원피스"),
    (("스커트", "치마"), "스커트"),
    (("목도리", "머플러", "넥워머"), "목도리"),
    (("스카프", "숄", "반다나"), "스카프"),
    (("모자", "볼캡", "비니", "버킷햇", "스냅백"), "모자"),
    (("넥타이",), "넥타이"),
    (("장갑",), "장갑"),
    (("가방", "백팩", "토트백", "크로스백", "숄더백", "에코백", "클러치"), "가방"),
    (("패딩", "다운"), "패딩"),
    (("코트",), "코트"),
    (("자켓", "재킷", "블레이저"), "자켓"),
    (("점퍼", "바람막이", "윈드브레이커"), "바람막이"),
    (("가디건", "카디건"), "가디건"),
    (("후드집업", "후드 집업", "후디집업", "후드짚업"), "후드집업"),
    (("후드", "후디"), "후드티"),
    (("집업", "저지", "져지", "트랙탑", "트랙 탑"), "집업"),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), "맨투맨"),
    (("니트", "스웨터"), "니트"),
    (("반팔",), "반팔티"),
    (("긴팔", "롱슬리브"), "긴팔티"),
    (("셔츠", "남방"), "셔츠"),
    (("데님", "청바지"), "청바지"),
    (("트레이닝", "조거"), "조거팬츠"),
    (("반바지", "쇼츠"), "반바지"),
    (("슬랙스", "팬츠", "바지"), "팬츠"),
)
QUERY_STOPWORDS = {
    "남성",
    "여성",
    "남자",
    "여자",
    "정품",
    "빈티지",
    "의류",
    "상의",
    "하의",
    "아우터",
    "오버핏",
    "루즈핏",
    "슬림핏",
    "롱슬리브",
    "숏슬리브",
    "전면",
    "후면",
    "자수",
    "로고",
    "패턴",
    "블랙",
    "화이트",
    "네이비",
    "그레이",
    "베이지",
    "브라운",
    "레드",
    "블루",
    "그린",
    "카키",
    "핑크",
    "옐로우",
    "퍼플",
    "스카이블루",
    "FREE",
    "XS",
    "S",
    "M",
    "L",
    "XL",
    "2XL",
}
QUERY_STOPWORD_KEYS = {word.casefold() for word in QUERY_STOPWORDS}

_AD_WORD_RE = re.compile(
    r"(?<![0-9a-z])(?:ad|sponsored)(?![0-9a-z])|광고|협찬|홍보",
    re.IGNORECASE,
)
_BUNDLE_RE = re.compile(r"세트|일괄|묶음|\d+\s*(?:벌|장)\s*(?:가격|판매|일괄)")
_ACCESSORY_MISMATCH = ("손수건", "넥타이", "양말")
_PRICE_RE = re.compile(
    r"(?<![\d.])(?P<value>\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*"
    r"(?P<unit>만원|만\s*원|천원|천\s*원|원)",
    re.IGNORECASE,
)
_MIXED_MAN_RE = re.compile(r"(?P<man>\d+(?:\.\d+)?)\s*만\s*(?P<thousand>\d+(?:\.\d+)?)?\s*천?\s*원")

PriceSource = Literal[
    "bunjang_live",
    "karrot_live",
    "joongna_live",
    "fruitsfamily_live",
    "multi_kr_live",
    "global_ai_fallback",
]
logger = logging.getLogger(__name__)


class ListingStatus(StrEnum):
    """Public listing lifecycle as exposed by Bunjang's search payload."""

    AVAILABLE = "available"
    SOLD = "sold"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MarketListing:
    """One normalized comparable listing from a public marketplace search."""

    title: str
    price: int
    status: ListingStatus = ListingStatus.UNKNOWN
    url: str = ""
    query: str = ""
    platform: str = "bunjang"
    updated_at_ts: float | None = None
    attributes: tuple[str, ...] = ()
    first_seen_at: str = ""
    is_warehouse: bool = False
    thumbnail_url: str = ""
    visual_similarity: float | None = None
    semantic_score: float | None = None
    is_similar_product: bool = False


@dataclass(frozen=True, slots=True)
class BunjangPriceEstimate:
    """Price evidence derived from live Bunjang listings.

    ``sample_count`` is the number of usable prices after advertisement,
    relevance, floor, and IQR-outlier filtering.  ``recommended_krw`` follows the
    shell's proven rule: 90% of the densest weighted cluster average, rounded to
    the nearest 1,000 won.
    """

    recommended_krw: int = 0
    min_krw: int = 0
    median_krw: int = 0
    max_krw: int = 0
    sample_count: int = 0
    query: str = ""
    source: PriceSource = "global_ai_fallback"
    platforms_used: tuple[str, ...] = ()
    raw_count: int = 0
    sold_count: int = 0
    outlier_count: int = 0
    used_wide_query: bool = False
    p25_krw: int = 0
    p50_krw: int = 0
    p75_krw: int = 0
    recent_sold_count: int = 0
    sample_listings: tuple[dict[str, object], ...] = ()
    ask_to_sold_ratio: float | None = None
    warehouse_sample_count: int = 0
    warehouse_sold_count: int = 0
    visual_reranked: bool = False
    visual_matched_count: int = 0
    avg_visual_similarity: float | None = None
    avg_semantic_similarity: float | None = None
    semantic_matched_count: int = 0
    semantic_reranked: bool = False
    judge_applied: bool = False
    judge_status: str = ""
    judge_candidate_count: int = 0
    judge_kept_count: int = 0
    judge_rejected_count: int = 0
    judge_rejections: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class PriceDecision:
    """Final price selected after combining live evidence with the LLM fallback."""

    recommended_krw: int
    source: PriceSource
    estimate: BunjangPriceEstimate


@runtime_checkable
class HttpTransport(Protocol):
    """Injectable synchronous GET transport for live marketplace data."""

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        """Execute an HTTP GET and return a decoded JSON mapping."""
        ...

    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        """Execute a GET and return a bounded decoded HTML document."""
        ...


class UrllibHttpTransport:
    """Default stdlib ``urllib.request`` implementation of ``HttpTransport``."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        self._timeout_seconds = float(timeout_seconds)

    @property
    def timeout_seconds(self) -> float:
        """Return the effective per-request read timeout in seconds."""
        return self._timeout_seconds

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        request = Request(url, headers=dict(headers), method="GET")
        effective_timeout = max(0.1, float(timeout_sec))
        with urlopen(request, timeout=effective_timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("번개장터 응답이 5MB 제한을 초과했습니다.")
        decoded: object = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(decoded, Mapping):
            raise ValueError("번개장터 응답이 JSON 객체가 아닙니다.")
        return cast(Mapping[str, Any], decoded)

    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        request = Request(url, headers=dict(headers), method="GET")
        with urlopen(request, timeout=max(0.1, float(timeout_sec))) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("마켓 검색 응답이 5MB 제한을 초과했습니다.")
        return bytes(raw).decode("utf-8", errors="replace")


@runtime_checkable
class BunjangPriceProvider(Protocol):
    """Structural contract used by the analysis pipeline and test fakes."""

    def estimate(
        self,
        *,
        brand: str = "",
        category: str = "",
        search_keywords: Sequence[str] | str | None = None,
        style_code: str = "",
        features: Sequence[str] | None = None,
        gender_target: GenderTarget | str = GenderTarget.MEN,
        market_tier: str = "",
        reference_image_path: str | None = None,
        model_line: str = "",
        bunjang_pid: str | None = None,
        ocr_summary: str = "",
        size: str = "",
    ) -> BunjangPriceEstimate:
        """Return live price evidence, or an empty estimate on any failure."""
        ...


def _compact_text(value: object) -> str:
    return re.sub(r"\s+", " ", unescape(str(value or ""))).strip()


def _normalize_gender_target(value: object) -> GenderTarget:
    if isinstance(value, GenderTarget):
        return value
    text = str(value or "").strip().casefold()
    if text in {"women", "woman", "female", "여성", "여자"}:
        return GenderTarget.WOMEN
    if text in {"kids", "kid", "child", "children", "키즈", "아동", "주니어"}:
        return GenderTarget.KIDS
    if text in {"unisex", "공용", "남녀공용"}:
        return GenderTarget.UNISEX
    return GenderTarget.MEN


def _core_category(category: object) -> str:
    normalized = _compact_text(category).casefold()
    for keywords, output in CORE_CATEGORY_RULES:
        if any(keyword.casefold() in normalized for keyword in keywords):
            return output
    leaf = re.split(r">|/", _compact_text(category))[-1].strip()
    tokens = re.findall(r"[0-9A-Za-z가-힣]+", leaf)
    return tokens[0] if tokens else ""


def market_brand_aliases(brand: object) -> list[str]:
    """Return the raw and canonical brand spellings, split on ``/``."""

    raw = _compact_text(brand)
    aliases = [
        part.strip()
        for text in (raw, canonical_brand(raw))
        for part in text.split("/")
        if part.strip()
    ]
    korean_alias = _korean_brand_query_alias(raw)
    if korean_alias is not None:
        aliases.append(korean_alias)
    return list(dict.fromkeys(aliases))


def _korean_brand_query_alias(brand: str) -> str | None:
    tokens = re.findall(r"[0-9A-Za-z]+", _compact_text(brand).upper())
    for english, korean in _KOREAN_BRAND_ALIASES.items():
        for start in range(len(tokens)):
            for end in range(start + 1, len(tokens) + 1):
                if "".join(tokens[start:end]) == english:
                    return korean
    return None


def build_clean_query(
    search_keywords: Sequence[str] | str | None,
    *,
    brand: str = "",
    category: str = "",
    features: Sequence[str] | None = None,
    include_feature: bool = True,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a platform-friendly 2-3 word brand/category search query."""

    compact_brand = _compact_text(brand)
    brand_name = re.split(r"\s*/\s*", compact_brand, maxsplit=1)[0]
    brand_key = re.sub(r"[^0-9A-Za-z가-힣]", "", compact_brand).casefold()
    is_ralph_lauren = "랄프로렌" in brand_key or "ralphlauren" in brand_key
    brand_tokens = (
        ["폴로", "랄프로렌"]
        if is_ralph_lauren
        else re.findall(r"[0-9A-Za-z가-힣]+", brand_name)[:2]
    )
    all_brand_tokens = {
        token.casefold() for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(brand))
    }
    candidates = (
        [search_keywords] if isinstance(search_keywords, str) else list(search_keywords or [])
    )
    search_context = " ".join(_compact_text(item) for item in [*candidates, *(features or [])])
    category_token = _core_category(category)
    if category_token in {"", "상의", "하의", "아우터", "의류", "기타"}:
        inferred_category = _core_category(
            " ".join(_compact_text(item) for item in [*candidates, *(features or [])])
        )
        if inferred_category not in {"", "상의", "하의", "아우터", "의류", "기타"}:
            category_token = inferred_category
    target = _normalize_gender_target(gender_target)
    if target in {GenderTarget.KIDS, GenderTarget.WOMEN}:
        market_brand = "폴로" if is_ralph_lauren else (brand_tokens[0] if brand_tokens else "")
        gender_word = "키즈" if target == GenderTarget.KIDS else "여성"
        return " ".join(token for token in (market_brand, gender_word, category_token) if token)[
            :80
        ].strip()
    category_terms = {
        token.casefold()
        for keywords, output in CORE_CATEGORY_RULES
        for token in (*keywords, output)
    }
    feature_token = ""
    if include_feature:
        is_burberry = "버버리" in brand_key or "burberry" in brand_key
        context_key = re.sub(r"[^0-9A-Za-z가-힣]", "", search_context).casefold()
        if is_burberry and "노바체크" in context_key:
            feature_token = "노바체크"
        elif is_burberry and "체크" in context_key:
            feature_token = "체크"
        for source in [] if feature_token else [*(features or []), *candidates]:
            for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(source)):
                key = token.casefold()
                if (
                    key in all_brand_tokens
                    or key in category_terms
                    or key in QUERY_STOPWORD_KEYS
                    or re.fullmatch(r"\d+", token)
                    or len(token) < 2
                ):
                    continue
                feature_token = token
                break
            if feature_token:
                break
    output = [*brand_tokens]
    if feature_token and len(output) < 2:
        output.append(feature_token)
    elif feature_token and len(output) == 1:
        output.append(feature_token)
    if category_token and category_token.casefold() not in {token.casefold() for token in output}:
        output.append(category_token)
    if not output and feature_token:
        output.append(feature_token)
    return " ".join(output[:3]).strip()


def build_search_query(
    search_keywords: Sequence[str] | str | None = None,
    *positional_route: object,
    brand: str = "",
    category: str = "",
    style_code: str = "",
    features: Sequence[str] | None = None,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a precise query, including ``(brand, category, gender)`` calls."""

    if positional_route:
        if len(positional_route) != 2 or brand or category:
            raise TypeError(
                "위치 인자는 build_search_query(brand, category, gender_target)만 지원합니다."
            )
        brand = str(search_keywords or "")
        category = str(positional_route[0] or "")
        gender_target = positional_route[1]
        search_keywords = None

    if style_code and re.search(r"[A-Za-z0-9]", style_code):
        brand_name = re.split(r"\s*/\s*", _compact_text(brand), maxsplit=1)[0]
        return f"{brand_name} {_compact_text(style_code)}".strip()[:100]
    return build_clean_query(
        search_keywords,
        brand=brand,
        category=category,
        features=features,
        include_feature=True,
        gender_target=gender_target,
    )


def build_wide_search_query(
    *,
    brand: str,
    category: str,
    features: Sequence[str] | None = None,
    gender_target: object = GenderTarget.MEN.value,
) -> str:
    """Build a deliberately broad second-pass query for comparable products."""

    return build_clean_query(
        None,
        brand=brand,
        category=category,
        features=features,
        include_feature=False,
        gender_target=gender_target,
    )


def parse_price(value: object) -> int | None:
    """Parse won amounts including ``12.5만원`` and ``12만 5천원``."""

    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        amount = float(value)
        return round(amount) if math.isfinite(amount) else None

    text = _compact_text(value).replace("₩", "")
    if not text or any(word in text for word in ("나눔", "가격 제안", "협의")):
        return None
    mixed = _MIXED_MAN_RE.search(text)
    if mixed:
        return round(
            float(mixed.group("man")) * 10_000 + float(mixed.group("thousand") or 0) * 1_000
        )
    match = _PRICE_RE.search(text)
    if not match:
        if not re.fullmatch(r"\s*\d[\d,]*(?:\.\d+)?\s*", text):
            return None
        digits = text.replace(",", "").strip()
        return round(float(digits)) if digits and len(digits.split(".")[0]) <= 9 else None
    number = float(match.group("value").replace(",", ""))
    unit = re.sub(r"\s+", "", match.group("unit").lower())
    multiplier = 10_000 if unit == "만원" else 1_000 if unit == "천원" else 1
    return round(number * multiplier)


def infer_status(value: object) -> ListingStatus:
    text = _compact_text(value).casefold()
    if any(word in text for word in SOLD_WORDS):
        return ListingStatus.SOLD
    if any(word in text for word in AVAILABLE_WORDS):
        return ListingStatus.AVAILABLE
    return ListingStatus.UNKNOWN


def _contains_title_term(title: str, term: str) -> bool:
    normalized_term = _compact_text(term).casefold()
    compact_title = _compact_text(title).casefold()
    token = normalized_term.replace(" ", "")
    if re.fullmatch(r"[a-z0-9]{1,3}", token):
        return (
            re.search(
                rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
                compact_title,
                flags=re.IGNORECASE,
            )
            is not None
        )
    return normalized_term in compact_title or token in compact_title.replace(" ", "")


def _query_relevance_tokens(query: object) -> list[str]:
    return [
        token.casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(query))
        if len(token) >= 2 and token.casefold() not in QUERY_STOPWORD_KEYS
    ]


def _minimum_price_for_query(query: object) -> int:
    normalized = re.sub(r"\s+", "", _compact_text(query)).casefold()
    if any(term.casefold() in normalized for term in LOW_PRICE_CATEGORY_TERMS):
        return MIN_VALID_PRICE_KRW
    return MIN_APPAREL_PRICE_KRW


def _is_advertisement_title(title: str) -> bool:
    return bool(_AD_WORD_RE.search(title))


def _row_is_advertisement(row: Mapping[Any, Any]) -> bool:
    if str(row.get("type") or "").strip().casefold() in {"ext_ad", "advertisement"}:
        return True
    for key in (
        "ad",
        "isAd",
        "adText",
        "is_ad",
        "advertisement",
        "is_advertisement",
        "sponsored",
        "ad_flag",
    ):
        value = row.get(key)
        if value is True:
            return True
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return True
        if isinstance(value, str) and value.strip().casefold() in {
            "1",
            "true",
            "yes",
            "y",
        }:
            return True
    return False


def _registered_other_brand_conflict(title: str, brand: str) -> bool:
    """Return whether a listing names a registered brand other than the target."""
    target_aliases = {
        re.sub(r"[^0-9A-Za-z가-힣]", "", alias).upper() for alias in market_brand_aliases(brand)
    }
    target_aliases.discard("")
    target_keys = {
        key
        for key, (korean, english) in BRAND_ALIAS_TABLE.items()
        if key in target_aliases
        or re.sub(r"[^0-9A-Za-z가-힣]", "", korean).upper() in target_aliases
        or re.sub(r"[^0-9A-Za-z가-힣]", "", english).upper() in target_aliases
    }
    normalized_title = title.casefold()
    for key, (korean, english) in BRAND_ALIAS_TABLE.items():
        if key in target_keys:
            continue
        korean_alias = korean.strip()
        korean_key = re.sub(r"[^0-9A-Za-z가-힣]", "", korean_alias).upper()
        korean_length = len(re.sub(r"[^가-힣]", "", korean_alias))
        is_target_fragment = any(
            korean_key in target_alias and korean_key != target_alias
            for target_alias in target_aliases
        )
        if (
            korean_length >= 3
            and not is_target_fragment
            and korean_alias.casefold() in normalized_title
        ):
            return True
        english_words = re.findall(r"[A-Za-z]+", english)
        english_phrases = [english_words]
        if len(english_words) >= 2:
            english_phrases.append(english_words[-2:])
        english_phrases.extend([[word] for word in english_words if len(word) >= 5])
        english_phrases.append([key])
        for phrase in english_phrases:
            compact = "".join(phrase)
            if len(compact) < 5:
                continue
            compact_key = compact.upper()
            if any(
                compact_key in target_alias and compact_key != target_alias
                for target_alias in target_aliases
            ):
                continue
            phrase_pattern = r"\s+".join(re.escape(word) for word in phrase)
            if re.search(
                rf"(?<![A-Za-z]){phrase_pattern}(?![A-Za-z])",
                title,
                flags=re.IGNORECASE,
            ):
                return True
    return False


def _listing_rejection_reason(
    listing: MarketListing,
    *,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    gender_scope: Literal["strict", "broad"] = "strict",
) -> str:
    compact_title = _compact_text(listing.title)
    title = compact_title.casefold()
    title_key = re.sub(r"\s+", "", title)
    content_key = re.sub(r"[^0-9A-Za-z가-힣]", "", title_key)
    if len(content_key) <= 3 or not re.search(r"[A-Za-z가-힣]", content_key):
        return "invalid_title"
    if title_key in UI_NOISE_KEYS or "thumbnail" in title:
        return "ui_noise"
    if _is_advertisement_title(compact_title):
        return "advertisement"
    if any(_contains_title_term(compact_title, term) for term in NEW_RETAIL_TITLE_TERMS):
        return "new_retail"
    if any(_contains_title_term(compact_title, term) for term in COMMON_NON_CLOTHING_TERMS):
        return "non_clothing"
    if _BUNDLE_RE.search(title):
        return "bundle_price"
    for accessory in _ACCESSORY_MISMATCH:
        if accessory in title and accessory not in listing.query:
            return "accessory_mismatch"
    if not _minimum_price_for_query(listing.query) <= listing.price <= MAX_VALID_PRICE_KRW:
        return (
            "below_existing_price_floor"
            if listing.price < _minimum_price_for_query(listing.query)
            else "invalid_price"
        )

    if brand and _registered_other_brand_conflict(compact_title, brand):
        return "other_brand_conflict"

    classification_text = " ".join((compact_title, *listing.attributes)).casefold()
    if _is_kids_listing(classification_text) and gender_target != GenderTarget.KIDS:
        return "kids_mismatch"
    if gender_target == GenderTarget.KIDS and gender_scope == "strict":
        if not _is_kids_listing(classification_text):
            return "adult_mismatch"
    elif gender_scope == "strict" and gender_target in {
        GenderTarget.MEN,
        GenderTarget.WOMEN,
        GenderTarget.UNISEX,
    }:
        if _is_other_gender_listing(classification_text, gender_target):
            return "gender_mismatch"

    aliases = market_brand_aliases(brand)
    if brand and aliases and not any(_contains_title_term(title, alias) for alias in aliases):
        return "brand_mismatch"
    core_category = _core_category(category)
    if core_category:
        terms = next(
            (terms for terms, output in CORE_CATEGORY_RULES if output == core_category),
            (),
        )
        if terms and not any(
            _contains_title_term(compact_title, term) for term in (*terms, core_category)
        ):
            return "category_mismatch"
    query_tokens = _query_relevance_tokens(listing.query)
    if query_tokens and not any(
        token in title or token.replace(" ", "") in title_key for token in query_tokens
    ):
        return "query_mismatch"
    return ""


def _is_kids_listing(text: str) -> bool:
    normalized = _compact_text(text).casefold()
    return _KIDS_SIZE_RE.search(normalized) is not None or any(
        _contains_audience_term(normalized, term) for term in KIDS_LISTING_TERMS
    )


def _contains_audience_term(text: str, term: str) -> bool:
    normalized_term = term.casefold()
    if re.fullmatch(r"[a-z]+", normalized_term):
        return (
            re.search(rf"(?<![a-z]){re.escape(normalized_term)}(?![a-z])", text.casefold())
            is not None
        )
    return _contains_title_term(text.casefold(), normalized_term)


def _is_other_gender_listing(text: str, target: GenderTarget) -> bool:
    normalized = _compact_text(text).casefold()
    if any(_contains_audience_term(normalized, term) for term in _UNISEX_TERMS):
        return False
    has_male = any(_contains_audience_term(normalized, term) for term in _MALE_ONLY_TERMS)
    has_female = any(_contains_audience_term(normalized, term) for term in _FEMALE_ONLY_TERMS)
    if target == GenderTarget.MEN:
        return has_female and not has_male
    if target == GenderTarget.WOMEN:
        return has_male and not has_female
    if target == GenderTarget.UNISEX:
        return has_male != has_female
    return False


def _listing_attributes(mapping: Mapping[str, Any]) -> tuple[str, ...]:
    values: list[str] = []
    for key in (
        "attributes",
        "attribute",
        "options",
        "option",
        "size",
        "category",
        "categoryName",
        "gender",
        "genderTarget",
        "productType",
    ):
        value = mapping.get(key)
        if isinstance(value, Mapping):
            values.extend(str(item) for item in value.values() if item is not None)
        elif isinstance(value, (list, tuple)):
            values.extend(str(item) for item in value if item is not None)
        elif value is not None:
            values.append(str(value))
    return tuple(values)


def _thumbnail_url(mapping: Mapping[str, Any]) -> str:
    """Extract common marketplace image URL fields without requiring a schema."""
    for key in (
        "productImage",
        "product_image",
        "imageUrl",
        "image_url",
        "thumbnail_url",
        "thumbnailUrl",
        "thumbnail",
        "image",
    ):
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            for nested_key in ("url", "src", "origin", "original", "small"):
                nested_value = value.get(nested_key)
                if isinstance(nested_value, str) and nested_value.strip():
                    return nested_value.strip()
        if isinstance(value, list | tuple):
            for nested_value in value:
                if isinstance(nested_value, str) and nested_value.strip():
                    return nested_value.strip()
                if isinstance(nested_value, Mapping):
                    image_url = _thumbnail_url(nested_value)
                    if image_url:
                        return image_url
    return ""


def _absolute_thumbnail_url(value: str, platform: str) -> str:
    raw = value.strip()
    if not raw:
        return ""
    if platform == "bunjang" and "{res}" in raw:
        raw = raw.replace("{res}", "292")
    base_urls = {
        "bunjang": "https://m.bunjang.co.kr/",
        "karrot": "https://www.daangn.com/",
        "joongna": "https://web.joongna.com/",
        "fruitsfamily": "https://fruitsfamily.com/",
    }
    return urljoin(base_urls.get(platform, "https://m.bunjang.co.kr/"), raw)


def _deduplicate_listings(
    listings: Iterable[MarketListing],
) -> list[MarketListing]:
    """Deduplicate by URL+price AND by normalized title+price across spam re-uploads & platforms."""
    by_url: dict[tuple[str, int], MarketListing] = {}
    by_title: dict[tuple[str, int], MarketListing] = {}
    ordered_keys: list[tuple[str, int]] = []

    def _prefer(candidate: MarketListing, existing: MarketListing) -> bool:
        if candidate.status == ListingStatus.SOLD and existing.status != ListingStatus.SOLD:
            return True
        if existing.status == ListingStatus.SOLD and candidate.status != ListingStatus.SOLD:
            return False
        cand_vis = candidate.visual_similarity if candidate.visual_similarity is not None else -1.0
        curr_vis = existing.visual_similarity if existing.visual_similarity is not None else -1.0
        return cand_vis > curr_vis

    for listing in listings:
        price = int(listing.price)
        url_id = listing.url.strip()
        if url_id:
            url_key = (url_id, price)
            prev_url = by_url.get(url_key)
            if prev_url is not None and not _prefer(listing, prev_url):
                continue
            by_url[url_key] = listing
        title_norm = re.sub(r"[^0-9a-z가-힣]", "", listing.title.casefold())
        title_key = (title_norm or url_id or _compact_text(listing.title).casefold(), price)
        prev_title = by_title.get(title_key)
        if prev_title is None:
            by_title[title_key] = listing
            ordered_keys.append(title_key)
        elif _prefer(listing, prev_title):
            by_title[title_key] = listing
    return [by_title[key] for key in ordered_keys]


def clean_prices(prices: Iterable[int | float]) -> list[int]:
    """Keep finite market prices above the bait/free threshold."""

    return sorted(
        round(float(price))
        for price in prices
        if isinstance(price, (int, float))
        and not isinstance(price, bool)
        and math.isfinite(float(price))
        and MIN_VALID_PRICE_KRW <= float(price) <= MAX_VALID_PRICE_KRW
    )


def _quantile(sorted_values: Sequence[int], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * ratio
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _weighted_quantile(samples: Sequence[tuple[int, float]], ratio: float) -> float:
    """Return an inverse-CDF quantile from positive-weight price samples."""
    ordered = sorted(
        (int(price), float(weight))
        for price, weight in samples
        if math.isfinite(float(weight)) and weight > 0
    )
    if not ordered:
        return 0.0
    total_weight = sum(weight for _price, weight in ordered)
    target = min(1.0, max(0.0, ratio)) * total_weight
    cumulative = 0.0
    for price, weight in ordered:
        cumulative += weight
        if cumulative >= target:
            return float(price)
    return float(ordered[-1][0])


def remove_iqr_outliers(prices: Sequence[int]) -> list[int]:
    """Remove only statistical extremes; never impose an apparel price floor."""

    values = sorted(int(price) for price in prices)
    if len(values) < 4:
        return values
    q1 = _quantile(values, 0.25)
    q3 = _quantile(values, 0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return values
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    return [price for price in values if lower <= price <= upper]


def _density_peak_cluster(
    samples: Sequence[tuple[int, float, bool]],
) -> list[tuple[int, float, bool]]:
    """Return the most populated adaptive price neighbourhood."""

    if not samples:
        return []
    ordered = sorted(samples, key=lambda item: item[0])
    prices = [price for price, _weight, _sold in ordered]
    if len(prices) <= 2:
        return ordered

    gaps = [right - left for left, right in zip(prices, prices[1:], strict=False) if right > left]
    median_gap = float(statistics.median(gaps)) if gaps else 0.0
    q1, q3 = _quantile(prices, 0.25), _quantile(prices, 0.75)
    iqr = q3 - q1
    radius = max(5_000.0, median_gap * 1.5)
    if iqr > 0:
        radius = min(radius, max(5_000.0, iqr * 0.75))

    overall_median = float(statistics.median(prices))
    weight_prefix = [0.0]
    price_weight_prefix = [0.0]
    for price, weight, _sold in ordered:
        weight_prefix.append(weight_prefix[-1] + weight)
        price_weight_prefix.append(price_weight_prefix[-1] + price * weight)
    best_bounds = (0, len(ordered))
    best_key: tuple[float, int, float, float, float] | None = None
    for center in sorted(set(prices)):
        left = bisect_left(prices, center - radius)
        right = bisect_right(prices, center + radius)
        total_weight = weight_prefix[right] - weight_prefix[left]
        weighted_mean = (price_weight_prefix[right] - price_weight_prefix[left]) / (
            total_weight or 1.0
        )
        spread = prices[right - 1] - prices[left]
        key = (
            total_weight,
            right - left,
            -spread,
            -abs(weighted_mean - overall_median),
            weighted_mean,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_bounds = (left, right)
    return ordered[best_bounds[0] : best_bounds[1]]


def recency_weight_for_age_days(age_days: float | None) -> float:
    """Return deterministic six-band listing freshness weight."""
    if age_days is None:
        return 0.75
    if age_days <= 7:
        return 1.50
    if age_days <= 30:
        return 1.25
    if age_days <= 90:
        return 1.00
    if age_days <= 180:
        return 0.65
    if age_days <= 365:
        return 0.35
    return 0.10


def _listing_relevance_weight(
    listing: MarketListing,
    *,
    style_code: str = "",
    features: Sequence[str] = (),
) -> float:
    """Weight exact model-code and multiple core-feature matches."""
    title = _compact_text(listing.title)
    weight = 1.0
    code = _compact_text(style_code)
    if code and _contains_title_term(title, code):
        weight *= 1.8
    if listing.is_similar_product:
        weight *= 1.75
    feature_hits = {
        _compact_text(feature).casefold()
        for feature in features
        if _compact_text(feature) and _contains_title_term(title, _compact_text(feature))
    }
    if len(feature_hits) >= 2:
        weight *= 1.25
    return weight


def _prefer_model_line_samples(
    listings: Sequence[MarketListing], *, model_line: str, style_code: str = ""
) -> list[MarketListing]:
    """Use only matching model/subline evidence once at least two hits exist."""
    line = _compact_text(model_line)
    if not line:
        return list(listings)
    line_key = re.sub(r"[^0-9A-Za-z가-힣]", "", line).casefold()
    tokens = [
        re.sub(r"[^0-9A-Za-z가-힣]", "", token).casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", line)
        if len(token) > 1 or token.isdigit()
    ]
    code = _compact_text(style_code)
    matches: list[MarketListing] = []
    for item in listings:
        title_key = re.sub(r"[^0-9A-Za-z가-힣]", "", item.title).casefold()
        title_tokens = {
            re.sub(r"[^0-9A-Za-z가-힣]", "", token).casefold()
            for token in re.findall(r"[0-9A-Za-z가-힣]+", item.title)
        }
        line_match = bool(line_key and line_key in title_key) or (
            bool(tokens) and all(token in title_tokens for token in tokens)
        )
        if line_match or (code and _contains_title_term(item.title, code)):
            matches.append(item)
    return matches if len(matches) >= 2 else list(listings)


def _calculate_statistics(
    listings: Sequence[MarketListing],
    *,
    query: str,
    source: PriceSource,
    platforms_used: tuple[str, ...],
    style_code: str = "",
    features: Sequence[str] = (),
) -> BunjangPriceEstimate:
    now = time.time()

    def listing_weight(item: MarketListing) -> float:
        state_weight = 1.5 if item.status == ListingStatus.SOLD else 1.0
        age_days = (
            max(0.0, now - item.updated_at_ts) / 86_400 if item.updated_at_ts is not None else None
        )
        recency_weight = recency_weight_for_age_days(age_days)
        if item.status == ListingStatus.AVAILABLE and _listing_age_days(item, now) >= 60:
            state_weight *= 0.50
        visual_weight = 1.0
        if item.visual_similarity is not None:
            if item.visual_similarity >= 0.80:
                visual_weight = 2.0
            elif item.visual_similarity >= 0.70:
                visual_weight = 1.5
            elif item.visual_similarity >= 0.60:
                visual_weight = 1.15
            else:
                visual_weight = 0.75
        semantic_weight = 1.0
        if item.semantic_score is not None:
            if item.semantic_score >= 0.80:
                semantic_weight = 2.2
            elif item.semantic_score >= 0.65:
                semantic_weight = 1.5
            elif item.semantic_score < 0.50:
                semantic_weight = 0.6
        return (
            state_weight
            * recency_weight
            * _listing_relevance_weight(item, style_code=style_code, features=features)
            * visual_weight
            * semantic_weight
        )

    raw_samples = [
        (
            item.price,
            item.status == ListingStatus.SOLD,
            listing_weight(item),
        )
        for item in listings
    ]
    cleaned_prices = clean_prices(price for price, _is_sold, _weight in raw_samples)
    valid_prices = remove_iqr_outliers(cleaned_prices)
    if not valid_prices:
        return BunjangPriceEstimate(
            query=query,
            source=source,
            platforms_used=platforms_used,
            raw_count=len(raw_samples),
            sold_count=sum(is_sold for _price, is_sold, _weight in raw_samples),
            recent_sold_count=sum(
                item.status == ListingStatus.SOLD
                and item.updated_at_ts is not None
                and max(0.0, now - item.updated_at_ts) <= 90 * 86_400
                for item in listings
            ),
            warehouse_sample_count=sum(item.is_warehouse for item in listings),
            warehouse_sold_count=sum(
                item.is_warehouse and item.status == ListingStatus.SOLD for item in listings
            ),
        )

    remaining = Counter(valid_prices)
    valid_listing_samples: list[tuple[MarketListing, int, bool, float]] = []
    for item in listings:
        normalized = round(float(item.price))
        if remaining[normalized] > 0:
            valid_listing_samples.append(
                (item, normalized, item.status == ListingStatus.SOLD, listing_weight(item))
            )
            remaining[normalized] -= 1
    valid_samples = [
        (price, is_sold, weight) for _item, price, is_sold, weight in valid_listing_samples
    ]

    full_total_weight = sum(weight for _price, _is_sold, weight in valid_samples)
    use_cluster: list[tuple[int, float, bool]] | None = None
    if len(valid_samples) >= 8:
        candidate_cluster = _density_peak_cluster(
            [(price, weight, is_sold) for price, is_sold, weight in valid_samples]
        )
        cluster_weight = sum(weight for _price, weight, _sold in candidate_cluster)
        if full_total_weight > 0 and cluster_weight >= full_total_weight * 0.60:
            use_cluster = candidate_cluster
    if use_cluster is None:
        effective_prices = sorted(price for price, _is_sold, _weight in valid_samples)
        effective_weighted_samples = [(price, weight) for price, _is_sold, weight in valid_samples]
        clean_average = round(
            sum(price * weight for price, _is_sold, weight in valid_samples)
            / (full_total_weight or 1.0)
        )
    else:
        effective_prices = sorted(price for price, _weight, _is_sold in use_cluster)
        effective_weighted_samples = [(price, weight) for price, weight, _sold in use_cluster]
        cluster_total_weight = sum(weight for _price, weight, _sold in use_cluster)
        clean_average = round(
            sum(price * weight for price, weight, _sold in use_cluster)
            / (cluster_total_weight or 1.0)
        )

    effective_counter = Counter(effective_prices)
    sold_count = 0
    for price, is_sold, _weight in valid_samples:
        if effective_counter.get(price, 0) > 0:
            sold_count += bool(is_sold)
            effective_counter[price] -= 1
    valid_sold_prices = [
        price for item, price, is_sold, _weight in valid_listing_samples if is_sold
    ]
    valid_available_prices = [
        price for item, price, is_sold, _weight in valid_listing_samples if not is_sold
    ]
    ask_to_sold_ratio: float | None = None
    recommendation_average = float(clean_average)
    if len(valid_sold_prices) >= 3 and len(valid_available_prices) >= 3:
        raw_ratio = statistics.median(valid_sold_prices) / statistics.median(valid_available_prices)
        ask_to_sold_ratio = min(1.0, max(0.65, raw_ratio))
        sold_share = len(valid_sold_prices) / (len(valid_sold_prices) + len(valid_available_prices))
        if sold_share < 0.5:
            recommendation_average *= ask_to_sold_ratio
    recommended = int(round((recommendation_average * RECOMMENDATION_RATIO) / 1_000) * 1_000)
    selected_listings = [item for item, _price, _is_sold, _weight in valid_listing_samples]
    valid_median = statistics.median(effective_prices)
    selected_listings.sort(
        key=lambda item: (
            item.visual_similarity is None,
            -(item.visual_similarity or 0.0),
            item.status != ListingStatus.SOLD,
            abs(item.price - valid_median),
            item.title.casefold(),
        )
    )
    comparable_listings: list[MarketListing] = []
    represented_platforms: set[str] = set()
    for item in selected_listings:
        if item.platform not in represented_platforms:
            comparable_listings.append(item)
            represented_platforms.add(item.platform)
    comparable_listings.extend(
        item for item in selected_listings if item not in comparable_listings
    )
    sample_listing_records: list[dict[str, object]] = []
    for item in comparable_listings[:12]:
        sample_listing_records.append(
            {
                "platform": item.platform,
                "status": item.status.value,
                "price_krw": int(item.price),
                "title": item.title,
                "url": item.url,
                "updated_at_ts": item.updated_at_ts,
                "is_warehouse": item.is_warehouse,
                "thumbnail_url": item.thumbnail_url,
                "visual_similarity": item.visual_similarity,
                "semantic_score": item.semantic_score,
            }
        )
    sample_listings = tuple(sample_listing_records)
    p25 = min(
        effective_prices[-1],
        max(effective_prices[0], round(_weighted_quantile(effective_weighted_samples, 0.25))),
    )
    p50 = min(
        effective_prices[-1],
        max(p25, round(_weighted_quantile(effective_weighted_samples, 0.50))),
    )
    p75 = min(
        effective_prices[-1],
        max(p50, round(_weighted_quantile(effective_weighted_samples, 0.75))),
    )
    return BunjangPriceEstimate(
        recommended_krw=max(0, recommended),
        min_krw=effective_prices[0],
        median_krw=p50,
        max_krw=effective_prices[-1],
        sample_count=len(valid_prices),
        query=query,
        source=source,
        platforms_used=platforms_used,
        raw_count=len(raw_samples),
        sold_count=sold_count,
        outlier_count=len(cleaned_prices) - len(valid_prices),
        p25_krw=p25,
        p50_krw=p50,
        p75_krw=p75,
        recent_sold_count=sum(
            item.status == ListingStatus.SOLD
            and item.updated_at_ts is not None
            and max(0.0, now - item.updated_at_ts) <= 90 * 86_400
            for item in listings
            if item.price in valid_prices
        ),
        sample_listings=sample_listings,
        ask_to_sold_ratio=ask_to_sold_ratio,
        warehouse_sample_count=sum(
            item.is_warehouse for item, _price, _sold, _weight in valid_listing_samples
        ),
        warehouse_sold_count=sum(
            item.is_warehouse and sold for item, _price, sold, _weight in valid_listing_samples
        ),
        avg_semantic_similarity=(
            sum(item.semantic_score for item in listings if item.semantic_score is not None)
            / sum(item.semantic_score is not None for item in listings)
            if any(item.semantic_score is not None for item in listings)
            else None
        ),
    )


def _listing_age_days(item: MarketListing, now_ts: float) -> float:
    """Age using the source post timestamp or, for warehouse rows, first sighting."""
    timestamp = item.updated_at_ts
    if timestamp is None and item.first_seen_at:
        try:
            parsed = datetime.fromisoformat(item.first_seen_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        timestamp = parsed.timestamp()
    return max(0.0, now_ts - timestamp) / 86_400 if timestamp is not None else 0.0


def _parse_listing_timestamp(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
    else:
        text = _compact_text(value)
        if not text:
            return None
        try:
            timestamp = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            timestamp = parsed.timestamp()
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    # Bunjang responses have exposed both seconds and millisecond epochs.
    return timestamp / 1_000 if timestamp > 100_000_000_000 else timestamp


def _listing_timestamp_from_mapping(row: Mapping[str, Any]) -> float | None:
    value = next(
        (
            row.get(key)
            for key in (
                "update_time",
                "updatedAt",
                "updated_at",
                "createdAt",
                "created_at",
                "regDate",
            )
            if row.get(key) is not None
        ),
        None,
    )
    return _parse_listing_timestamp(value)


def _parse_rows(
    rows: Sequence[object],
    *,
    query: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    platform: str = "bunjang",
    gender_scope: Literal["strict", "broad"] = "strict",
    is_similar_product: bool = False,
) -> list[MarketListing]:
    listings: list[MarketListing] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if _row_is_advertisement(row):
            continue
        title = _compact_text(row.get("name") or row.get("title") or row.get("productName"))
        price = parse_price(row.get("price") or row.get("productPrice"))
        if not title or price is None:
            continue
        status_code = str(row.get("status") or "").strip()
        status = _platform_status(status_code)
        product_id = _compact_text(row.get("pid"))
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=status,
            url=(f"https://m.bunjang.co.kr/products/{product_id}" if product_id else ""),
            query=query,
            platform=platform,
            updated_at_ts=_listing_timestamp_from_mapping(row),
            attributes=_listing_attributes(row),
            thumbnail_url=_absolute_thumbnail_url(_thumbnail_url(row), platform),
            is_similar_product=is_similar_product,
        )
        if _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            continue
        listings.append(listing)
    return _deduplicate_listings(listings)


def _platform_status(value: object) -> ListingStatus:
    text = _compact_text(value).casefold()
    if text in {"", "0", "1", "selling", "available", "instock"}:
        return ListingStatus.AVAILABLE
    inferred = infer_status(text)
    if inferred != ListingStatus.UNKNOWN:
        return inferred
    if text in {"2", "sold", "soldout", "sold_out", "completed", "closed", "거래완료"}:
        return ListingStatus.SOLD
    return ListingStatus.UNKNOWN


class _HtmlNode:
    """Small stdlib-only HTML tree node used for public listing cards."""

    __slots__ = ("tag", "attrs", "parent", "children", "parts")

    def __init__(
        self,
        tag: str,
        attrs: Mapping[str, str | None] | None = None,
        parent: _HtmlNode | None = None,
    ) -> None:
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.parent = parent
        self.children: list[_HtmlNode] = []
        self.parts: list[str] = []

    def text(self) -> str:
        chunks = list(self.parts)
        for child in self.children:
            chunks.append(child.text())
        return _compact_text(" ".join(chunks))

    def descendants(self) -> Iterable[_HtmlNode]:
        yield self
        for child in self.children:
            yield from child.descendants()


class _ListingHtmlParser(HTMLParser):
    """Build only the small tree needed for JSON-LD and anchor card parsing."""

    _VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self._stack[-1]
        node = _HtmlNode(tag.casefold(), dict(attrs), parent)
        parent.children.append(node)
        if tag.casefold() not in self._VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self._stack[-1]
        parent.children.append(_HtmlNode(tag.casefold(), dict(attrs), parent))

    def handle_endtag(self, tag: str) -> None:
        target = tag.casefold()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == target:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].parts.append(data)


def _walk_mappings(value: object) -> Iterable[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield cast(Mapping[str, Any], value)
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _mapping_price(mapping: Mapping[str, Any]) -> int | None:
    raw = next(
        (
            mapping.get(key)
            for key in ("price", "salePrice", "productPrice", "amount", "sellPrice")
            if mapping.get(key) is not None
        ),
        None,
    )
    if raw is None and isinstance(mapping.get("offers"), Mapping):
        offer = cast(Mapping[str, Any], mapping["offers"])
        currency = str(offer.get("priceCurrency") or "KRW").upper()
        if currency != "KRW":
            return None
        raw = next(
            (
                offer.get(key)
                for key in ("price", "lowPrice", "amount")
                if offer.get(key) is not None
            ),
            None,
        )
    return parse_price(raw)


def _parse_json_market_listings(
    payload: object,
    *,
    query: str,
    platform: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    gender_scope: Literal["strict", "broad"] = "strict",
) -> list[MarketListing]:
    listings: list[MarketListing] = []
    for mapping in _walk_mappings(payload):
        candidate = mapping.get("item") if isinstance(mapping.get("item"), Mapping) else mapping
        if not isinstance(candidate, Mapping):
            continue
        title_value = next(
            (
                candidate.get(key)
                for key in ("title", "name", "productName", "subject")
                if candidate.get(key)
            ),
            None,
        )
        price = _mapping_price(candidate)
        if not title_value or price is None or _row_is_advertisement(candidate):
            continue
        title = _compact_text(title_value)
        status_value = next(
            (
                candidate.get(key)
                for key in ("status", "state", "saleStatus", "availability", "soldOut")
                if candidate.get(key) is not None
            ),
            None,
        )
        offer = candidate.get("offers")
        if status_value is None and isinstance(offer, Mapping):
            status_value = offer.get("availability")
        if isinstance(status_value, bool):
            status = ListingStatus.SOLD if status_value else ListingStatus.AVAILABLE
        else:
            status = _platform_status(status_value)
        url_value = next(
            (
                candidate.get(key)
                for key in ("url", "link", "productUrl", "path")
                if candidate.get(key)
            ),
            None,
        )
        if not url_value and platform == "bunjang" and candidate.get("pid"):
            url_value = f"https://m.bunjang.co.kr/products/{_compact_text(candidate.get('pid'))}"
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=status,
            url=str(url_value or ""),
            query=query,
            platform=platform,
            updated_at_ts=_listing_timestamp_from_mapping(candidate),
            attributes=_listing_attributes(candidate),
            thumbnail_url=_absolute_thumbnail_url(_thumbnail_url(candidate), platform),
        )
        if not _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            listings.append(listing)
    return _deduplicate_listings(listings)


def _parse_html_market_listings(
    html: str,
    *,
    base_url: str,
    query: str,
    platform: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    gender_scope: Literal["strict", "broad"] = "strict",
) -> list[MarketListing]:
    parser = _ListingHtmlParser()
    parser.feed(html)
    listings: list[MarketListing] = []
    for script in parser.root.descendants():
        script_type = str(script.attrs.get("type") or "").casefold()
        script_id = str(script.attrs.get("id") or "").casefold()
        if script.tag != "script" or not (
            script_type == "application/ld+json" or script_id == "__next_data__"
        ):
            continue
        try:
            payload: object = json.loads(" ".join(script.parts).strip())
        except (TypeError, json.JSONDecodeError):
            continue
        parsed_json_listings = _parse_json_market_listings(
            payload,
            query=query,
            platform=platform,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        )
        listings.extend(
            replace(item, url=urljoin(base_url, item.url) if item.url else "")
            for item in parsed_json_listings
        )

    marker = "/kr/buy-sell/" if platform == "karrot" else "/product/"
    for anchor in parser.root.descendants():
        href = str(anchor.attrs.get("href") or "")
        absolute_url = urljoin(base_url, href)
        path = absolute_url.split("?", maxsplit=1)[0]
        if platform == "fruitsfamily":
            valid_path = re.search(r"/products?/[^/]+/?$", path) is not None
        else:
            valid_path = marker in path and (
                platform != "joongna" or re.search(r"/product/\d+/?$", path) is not None
            )
        if not valid_path:
            continue
        card = anchor
        price = parse_price(anchor.text())
        while (
            price is None
            and card.parent is not None
            and card.parent.tag not in {"body", "html", "document"}
        ):
            card = card.parent
            price = parse_price(card.text())
        if price is None:
            continue
        text = card.text()
        title = _compact_text(anchor.attrs.get("aria-label") or anchor.attrs.get("title"))
        if not title:
            image = next((node for node in anchor.descendants() if node.tag == "img"), None)
            if image is not None:
                title = _compact_text(image.attrs.get("alt"))
        if not title:
            match = _PRICE_RE.search(text)
            title = _compact_text(text[: match.start()] if match else text)
        title = re.sub(r"\s*(?:이미지|상품 이미지)$", "", title).strip()
        image_url = ""
        for node in card.descendants():
            if node.tag != "img":
                continue
            image_url = str(
                node.attrs.get("src")
                or node.attrs.get("data-src")
                or node.attrs.get("data-original")
                or node.attrs.get("data-lazy-src")
                or ""
            ).strip()
            if image_url:
                image_url = urljoin(base_url, image_url)
                break
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=infer_status(text),
            url=absolute_url,
            query=query,
            platform=platform,
            thumbnail_url=image_url,
        )
        if title and not _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            listings.append(listing)
    return _deduplicate_listings(listings)


def _platforms_in_order(listings: Sequence[MarketListing]) -> tuple[str, ...]:
    order = ("bunjang", "karrot", "joongna", "fruitsfamily")
    found = {listing.platform for listing in listings}
    return tuple(platform for platform in order if platform in found)


def _market_source(listings: Sequence[MarketListing]) -> PriceSource:
    platforms = _platforms_in_order(listings)
    if len(platforms) > 1:
        return "multi_kr_live"
    if platforms == ("bunjang",):
        return "bunjang_live"
    if platforms == ("karrot",):
        return "karrot_live"
    if platforms == ("joongna",):
        return "joongna_live"
    if platforms == ("fruitsfamily",):
        return "fruitsfamily_live"
    return "global_ai_fallback"


def _bunjang_search_rows(payload: Mapping[str, Any]) -> list[object] | None:
    """Select only primary grid results, excluding related/recommended blocks."""

    data = payload.get("data")
    if isinstance(data, Mapping):
        responses = data.get("responses")
        if isinstance(responses, Mapping):
            main_grid = responses.get("mainGrid")
            if isinstance(main_grid, Mapping):
                search_response = main_grid.get("searchResponse")
                if isinstance(search_response, Mapping):
                    rows = search_response.get("data")
                    if isinstance(rows, list):
                        return rows
    legacy_rows = payload.get("list")
    return legacy_rows if isinstance(legacy_rows, list) else None


class BunjangMarketPriceClient:
    """Cascade through public domestic searches, then use a global AI estimate."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        page_size: int = 60,
        min_samples: int = MIN_MARKET_SAMPLE_COUNT,
        warehouse_repository: MarketWarehouseRepository | None = None,
        visual_reranker: VisualMarketReranker | None = None,
        semantic_reranker: LocalSemanticReranker | None = None,
        request_interval_seconds: float = 0.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        if page_size < 1:
            raise ValueError(f"page_size must be >= 1, got {page_size}")
        self._transport = transport or UrllibHttpTransport(timeout_seconds=timeout_seconds)
        self._timeout_seconds = float(timeout_seconds)
        self._page_size = int(page_size)
        self._min_samples = max(1, int(min_samples))
        if request_interval_seconds < 0:
            raise ValueError("request_interval_seconds must be non-negative")
        self._request_interval_seconds = float(request_interval_seconds)
        self._request_lock = threading.Lock()
        self._last_request_at = 0.0
        self.warehouse_repository = warehouse_repository
        self.visual_reranker = visual_reranker or (
            VisualMarketReranker(VisualVectorRepository(warehouse_repository.db))
            if warehouse_repository is not None
            else None
        )
        self.semantic_reranker = semantic_reranker or LocalSemanticReranker()
        self._headers: dict[str, str] = {
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
            "Origin": "https://m.bunjang.co.kr",
            "Referer": "https://m.bunjang.co.kr/",
        }
        self._platform_error_counts = {"karrot": 0, "joongna": 0, "fruitsfamily": 0}
        self._platform_cooldown_until = {
            "karrot": 0.0,
            "joongna": 0.0,
            "fruitsfamily": 0.0,
        }
        self._platform_circuit_lock = threading.Lock()
        self._bunjang_error_count = 0
        self._bunjang_cooldown_until = 0.0

    @property
    def timeout_seconds(self) -> float:
        """Return the effective per-request timeout in seconds."""
        return self._timeout_seconds

    def fetch_similar_products(
        self,
        bunjang_pid: str,
        *,
        brand: str = "",
        category: str = "",
        gender_target: GenderTarget | str = GenderTarget.MEN,
        model_line: str = "",
    ) -> list[MarketListing]:
        """Fetch the product-detail recommendation block observed on Bunjang.

        The public web product-detail client calls
        ``/api/rec/v3/products/product-detail?pid=...`` and returns related rows
        under ``data.data``. Any API, authorization, or schema failure is a safe
        empty result so regular keyword search remains available.
        """
        pid = _compact_text(bunjang_pid)
        if not pid or not pid.isdigit():
            return []
        try:
            with _BUNJANG_PRICE_SEMAPHORE:
                self._pace_request()
                payload = self._transport.get_json(
                    f"{BUNJANG_SIMILAR_PRODUCTS_URL}?{urlencode({'pid': pid})}",
                    headers=self._headers,
                    timeout_sec=self._timeout_seconds,
                )
            data = payload.get("data")
            rows = data.get("data") if isinstance(data, Mapping) else None
            if not isinstance(rows, list):
                return []
            query = " ".join(part for part in (brand, _core_category(category)) if part)
            normalized_rows = [
                {
                    **dict(row),
                    "name": row.get("productName") or row.get("name") or row.get("title"),
                    "price": row.get("productPrice") or row.get("price"),
                    "isAd": row.get("isAd", row.get("ad", False)),
                }
                for row in rows
                if isinstance(row, Mapping)
            ]
            listings = _parse_rows(
                normalized_rows,
                query=query,
                brand=brand,
                category=category,
                gender_target=_normalize_gender_target(gender_target),
                platform="bunjang",
                is_similar_product=True,
            )
            preferred = _prefer_model_line_samples(listings, model_line=model_line)
            return preferred
        except Exception as exc:
            logger.info("Bunjang similar-product lookup failed safely (pid=%s): %s", pid, exc)
            return []

    def estimate(
        self,
        *,
        brand: str = "",
        category: str = "",
        search_keywords: Sequence[str] | str | None = None,
        style_code: str = "",
        features: Sequence[str] | None = None,
        gender_target: GenderTarget | str = GenderTarget.MEN,
        market_tier: str = "",
        reference_image_path: str | None = None,
        model_line: str = "",
        bunjang_pid: str | None = None,
        ocr_summary: str = "",
        size: str = "",
    ) -> BunjangPriceEstimate:
        """Return live evidence using Bunjang → Karrot → Joongna priority."""

        target = _normalize_gender_target(gender_target)
        high_end_request = str(market_tier or "").strip().upper() == "HIGH_END" or is_luxury_brand(
            brand
        )
        deterministic_queries = DeterministicQueryBuilder.build(
            canonical_brand=brand,
            core_category=_core_category(category),
            gender_target=target,
            style_code=style_code,
            model_line=model_line,
            size=size,
        )
        ordered_queries = deterministic_queries.queries
        narrow_query = (ordered_queries[0] if ordered_queries else "") or build_search_query(
            None,
            brand=brand,
            category=category,
            gender_target=target,
        )
        wide_query = next(
            (query for query in ordered_queries if query.casefold() != narrow_query.casefold()),
            "",
        ) or build_wide_search_query(
            brand=brand,
            category=category,
            gender_target=target,
        )
        effective_query = narrow_query
        # Search all four marketplaces and Bunjang's related-product endpoint as
        # one bounded fan-out; a healthy Bunjang result never suppresses peers.
        with ThreadPoolExecutor(max_workers=5) as executor:
            bunjang_future = (
                executor.submit(
                    self._fetch_bunjang,
                    narrow_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
                if narrow_query
                else None
            )
            similar_future = (
                executor.submit(
                    self.fetch_similar_products,
                    bunjang_pid,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    model_line=model_line,
                )
                if bunjang_pid
                else None
            )
            platforms_future = (
                executor.submit(
                    self._fetch_fallback_platforms,
                    ("karrot", "joongna", "fruitsfamily"),
                    narrow_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
                if narrow_query
                else None
            )
            listings = list(bunjang_future.result()) if bunjang_future is not None else []
            if similar_future is not None:
                listings.extend(similar_future.result())
            if platforms_future is not None:
                listings.extend(platforms_future.result())
        listings = _deduplicate_listings(listings)

        def calculate(
            selected: Sequence[MarketListing],
            *,
            query: str,
            source: PriceSource,
            platforms: tuple[str, ...],
        ) -> BunjangPriceEstimate:
            prioritized = _prefer_model_line_samples(
                selected, model_line=model_line, style_code=style_code
            )
            return _calculate_statistics(
                prioritized,
                query=query,
                source=source,
                platforms_used=platforms,
                style_code=style_code,
                features=features or (),
            )

        def finalize(
            selected: Sequence[MarketListing],
            *,
            query: str,
            source: PriceSource,
            used_wide: bool = False,
        ) -> BunjangPriceEstimate:
            merged = list(selected)
            repository = self.warehouse_repository
            if repository is not None:
                repository.upsert_listings(
                    [
                        {
                            "platform": item.platform,
                            "title": item.title,
                            "price_krw": item.price,
                            "status": item.status.value,
                            "listing_url": item.url,
                            "thumbnail_url": item.thumbnail_url,
                            "posted_at_ts": item.updated_at_ts,
                        }
                        for item in selected
                    ],
                    brand_key=brand,
                    category_key=_core_category(category),
                    gender_target=target.value,
                    is_kids=target == GenderTarget.KIDS,
                )
                local_rows = repository.list_bucket(
                    brand_key=brand,
                    category_key=_core_category(category),
                    is_kids=target == GenderTarget.KIDS,
                    since=datetime.now(UTC) - timedelta(days=180),
                    limit=80,
                )
                if local_rows:
                    from nnos.gpu.text_embedder import LocalDenseTextEmbedder

                    embedder = LocalDenseTextEmbedder()
                    repository.index_unembedded_texts(
                        embedder, model_id=embedder.model_id, limit=256
                    )
                    semantic_rows = repository.search_semantic_listings(
                        " ".join(part for part in (brand, model_line, style_code, query) if part),
                        embedder=embedder,
                        model_id=embedder.model_id,
                        threshold=0.72,
                        limit=80,
                        brand_key=brand,
                        category_key=_core_category(category),
                    )
                    known = {
                        (str(row.get("platform") or ""), str(row.get("remote_key") or ""))
                        for row in local_rows
                    }
                    for row in semantic_rows:
                        identity = (
                            str(row.get("platform") or ""),
                            str(row.get("remote_key") or ""),
                        )
                        if identity in known:
                            continue
                        local_rows.append(row)
                        known.add(identity)
                for row in local_rows:
                    title = str(row.get("title") or "")
                    posted = row.get("posted_at_ts")
                    posted_ts = float(posted) if isinstance(posted, int | float) else None
                    status = (
                        ListingStatus.SOLD
                        if str(row.get("status") or "").upper() == "SOLD"
                        else ListingStatus.AVAILABLE
                    )
                    warehouse_listing = MarketListing(
                        title=title,
                        price=int(row.get("price_krw") or 0),
                        status=status,
                        url=str(row.get("listing_url") or ""),
                        query=query,
                        platform=str(row.get("platform") or "bunjang"),
                        updated_at_ts=posted_ts,
                        first_seen_at=str(row.get("first_seen_at") or ""),
                        is_warehouse=True,
                        thumbnail_url=str(row.get("thumbnail_url") or ""),
                        semantic_score=(
                            float(row["semantic_similarity"])
                            if isinstance(row.get("semantic_similarity"), int | float)
                            else None
                        ),
                    )
                    if _listing_rejection_reason(
                        warehouse_listing,
                        brand=brand,
                        category=category,
                        gender_target=target,
                        gender_scope="strict",
                    ):
                        continue
                    merged.append(warehouse_listing)
            merged_listings = _deduplicate_listings(merged)
            visual_reranked = False
            visual_matched_count = 0
            avg_visual_similarity: float | None = None
            semantic_matched_count = 0
            if reference_image_path and self.visual_reranker is not None:
                merged_listings = merged_listings[:80]
                (
                    merged_listings,
                    visual_reranked,
                    visual_matched_count,
                    avg_visual_similarity,
                ) = self.visual_reranker.rerank(reference_image_path, merged_listings)
            semantic_context = " | ".join(
                part
                for part in (
                    brand,
                    model_line,
                    style_code,
                    size,
                    _core_category(category),
                    str(search_keywords or ""),
                    ocr_summary,
                )
                if part
            )
            if merged_listings:
                scores = self.semantic_reranker.score(
                    semantic_context,
                    [
                        f"[{item.platform}] {item.title} ({item.status.value})"
                        for item in merged_listings
                    ],
                )
                if len(scores) == len(merged_listings):
                    scored_count = len(scores)
                    merged_listings = [
                        replace(item, semantic_score=min(1.0, max(0.0, float(score))))
                        for item, score in zip(merged_listings, scores, strict=True)
                    ]
                    available_scores = [item.semantic_score for item in merged_listings]
                    matched = [score for score in available_scores if score is not None]
                    if scored_count >= 5 and sum(score >= 0.55 for score in matched) >= 3:
                        merged_listings = [
                            item
                            for item in merged_listings
                            if item.semantic_score is None or item.semantic_score >= 0.42
                        ]
                    semantic_matched_count = sum(
                        item.semantic_score is not None for item in merged_listings
                    )
            actual_source = _market_source(merged_listings) if merged_listings else source
            result = calculate(
                merged_listings,
                query=query,
                source=actual_source,
                platforms=_platforms_in_order(merged_listings),
            )
            if result.sample_count < self._min_samples:
                result = replace(result, source=source)
            return replace(
                result,
                used_wide_query=used_wide,
                visual_reranked=visual_reranked,
                visual_matched_count=visual_matched_count,
                avg_visual_similarity=avg_visual_similarity,
                avg_semantic_similarity=result.avg_semantic_similarity,
                semantic_matched_count=semantic_matched_count,
                semantic_reranked=semantic_matched_count > 0,
            )

        queried = {narrow_query.casefold()} if narrow_query else set()
        bunjang_listings = _deduplicate_listings(listings)
        bunjang_estimate = calculate(
            bunjang_listings,
            query=narrow_query,
            source="bunjang_live",
            platforms=("bunjang",) if bunjang_listings else (),
        )
        high_end_request = high_end_request or (
            bunjang_estimate.sample_count >= self._min_samples
            and (bunjang_estimate.p50_krw or bunjang_estimate.median_krw) >= 150_000
        )
        if bunjang_estimate.sample_count >= self._min_samples:
            if not high_end_request:
                return finalize(bunjang_listings, query=narrow_query, source="bunjang_live")

        allow_adult_fallback = target != GenderTarget.KIDS
        used_wide_query = False
        # Expand through code → model Korean/English → general Korean/English.
        # Similar-product samples remain in the pool and get extra evidence
        # weight; all candidates still pass the same ad/category/gender filters.
        for candidate_query in ordered_queries[1:]:
            normalized_candidate = candidate_query.casefold()
            if not candidate_query or normalized_candidate in queried:
                continue
            if bunjang_estimate.sample_count >= self._min_samples:
                break
            queried.add(normalized_candidate)
            candidate_rows = self._fetch_bunjang(
                candidate_query,
                brand=brand,
                category=category,
                gender_target=target,
            )
            listings.extend(candidate_rows)
            if candidate_rows:
                effective_query = candidate_query
                used_wide_query = True
            bunjang_listings = _deduplicate_listings(listings)
            bunjang_estimate = calculate(
                bunjang_listings,
                query=effective_query,
                source="bunjang_live",
                platforms=("bunjang",) if bunjang_listings else (),
            )
        if bunjang_estimate.sample_count >= self._min_samples and not high_end_request:
            return finalize(
                bunjang_listings,
                query=effective_query,
                source="bunjang_live",
                used_wide=used_wide_query,
            )

        if bunjang_estimate.sample_count < self._min_samples and (
            wide_query and (wide_query.casefold() not in queried or target == GenderTarget.KIDS)
        ):
            wide_listings = self._fetch_bunjang(
                wide_query,
                brand=brand,
                category=category,
                gender_target=target,
                gender_scope=("broad" if allow_adult_fallback else "strict"),
            )
            listings.extend(wide_listings)
            queried.add(wide_query.casefold())
            if wide_listings:
                used_wide_query = True
                effective_query = wide_query

        listings = _deduplicate_listings(listings)
        bunjang_estimate = calculate(
            listings,
            query=effective_query,
            source="bunjang_live",
            platforms=("bunjang",) if listings else (),
        )
        if bunjang_estimate.sample_count >= self._min_samples:
            if not high_end_request:
                return finalize(
                    listings,
                    query=effective_query,
                    source="bunjang_live",
                    used_wide=used_wide_query,
                )

        if target == GenderTarget.KIDS and bunjang_estimate.sample_count < self._min_samples:
            adult_fallback_query = build_clean_query(
                None,
                brand=brand,
                category=category,
                features=features,
                include_feature=False,
                gender_target=GenderTarget.UNISEX,
            )
            if adult_fallback_query:
                adult_listings = self._fetch_bunjang(
                    adult_fallback_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    gender_scope="broad",
                )
                listings.extend(adult_listings)
                if adult_listings:
                    effective_query = adult_fallback_query
                    allow_adult_fallback = True
                    listings = _deduplicate_listings(listings)
                    bunjang_estimate = calculate(
                        listings,
                        query=effective_query,
                        source="bunjang_live",
                        platforms=("bunjang",),
                    )
                    if bunjang_estimate.sample_count >= self._min_samples:
                        if not high_end_request:
                            return finalize(
                                listings,
                                query=effective_query,
                                source="bunjang_live",
                                used_wide=used_wide_query,
                            )

        korean_alias = _korean_brand_query_alias(brand)
        if korean_alias is not None and narrow_query and allow_adult_fallback:
            alias_query = build_clean_query(
                search_keywords,
                brand=korean_alias,
                category=category,
                features=features,
                include_feature=True,
                gender_target=target,
            )
            if alias_query and alias_query.casefold() not in {
                narrow_query.casefold(),
                wide_query.casefold(),
            }:
                alias_listings = self._fetch_bunjang(
                    alias_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    gender_scope=("broad" if allow_adult_fallback else "strict"),
                )
                listings.extend(alias_listings)
                if alias_listings:
                    effective_query = alias_query
                    listings = _deduplicate_listings(listings)
                    alias_estimate = calculate(
                        listings,
                        query=effective_query,
                        source="bunjang_live",
                        platforms=("bunjang",) if listings else (),
                    )
                    bunjang_estimate = alias_estimate
                    if alias_estimate.sample_count >= self._min_samples:
                        if not high_end_request:
                            return finalize(
                                listings,
                                query=effective_query,
                                source="bunjang_live",
                                used_wide=used_wide_query,
                            )

        fallback_query = wide_query or narrow_query
        listings = _deduplicate_listings(listings)
        estimate = calculate(
            listings,
            query=fallback_query,
            source=_market_source(listings),
            platforms=_platforms_in_order(listings),
        )
        if estimate.sample_count >= self._min_samples:
            return finalize(
                listings,
                query=fallback_query,
                source=estimate.source,
                used_wide=used_wide_query,
            )

        # Fewer than three domestic comparables are not a live-market quote.
        # The writing-stage LLM suggestion is treated as the global resale
        # fallback (KREAM/eBay/Grailed-style comparables), then vintage-guarded.
        return finalize(
            listings,
            query=fallback_query,
            source="global_ai_fallback",
            used_wide=used_wide_query,
        )

    def _build_bunjang_url(self, query: str) -> str:
        params = urlencode(
            {
                "q": query,
                "size": min(self._page_size, 60),
                "policyKey": "pw.product.keyword",
            }
        )
        return f"{BUNJANG_SEARCH_URL}?{params}"

    def _pace_request(self) -> None:
        """Apply optional serialized request spacing for background harvesting."""
        if self._request_interval_seconds <= 0:
            return
        with self._request_lock:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self._request_interval_seconds:
                time.sleep(self._request_interval_seconds - elapsed)
            self._last_request_at = time.monotonic()

    def _fetch_bunjang(
        self,
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        with self._platform_circuit_lock:
            if self._bunjang_cooldown_until > time.monotonic():
                return []
        try:
            self._pace_request()
            payload = self._transport.get_json(
                self._build_bunjang_url(query),
                headers=self._headers,
                timeout_sec=self._timeout_seconds,
            )
            rows = _bunjang_search_rows(payload)
            if rows is not None:
                payload = {"list": rows}
            listings = _parse_json_market_listings(
                payload,
                query=query,
                platform="bunjang",
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )
            with self._platform_circuit_lock:
                self._bunjang_error_count = 0
                self._bunjang_cooldown_until = 0.0
            return listings
        except Exception as exc:
            with self._platform_circuit_lock:
                self._bunjang_error_count += 1
                if self._bunjang_error_count >= PLATFORM_CIRCUIT_BREAKER_FAILURES:
                    self._bunjang_cooldown_until = (
                        time.monotonic() + PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            logger.warning("Bunjang market search failed (query=%r): %s", query, exc)
            return []

    def _fetch_html_platform(
        self,
        platform: Literal["karrot", "joongna", "fruitsfamily"],
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        with self._platform_circuit_lock:
            if self._platform_cooldown_until[platform] > time.monotonic():
                logger.warning(
                    "Skipping %s market search during circuit-breaker cooldown",
                    platform,
                )
                return []
        if platform == "karrot":
            url = f"{KARROT_SEARCH_URL}?{urlencode({'search': query})}"
            origin = "https://www.daangn.com"
        elif platform == "joongna":
            url = f"{JOONGNA_SEARCH_URL}{quote(query, safe='')}"
            origin = "https://web.joongna.com"
        else:
            url = f"{FRUITSFAMILY_SEARCH_URL}{quote_plus(query)}"
            origin = "https://fruitsfamily.com"
        headers = {
            "User-Agent": self._headers["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
            "Referer": f"{origin}/",
        }
        try:
            self._pace_request()
            get_text = getattr(self._transport, "get_text", None)
            if not callable(get_text):
                raise TypeError("HTTP transport does not support public HTML GET")
            html = get_text(
                url,
                headers=headers,
                timeout_sec=min(HTML_FALLBACK_TIMEOUT_SECONDS, self._timeout_seconds),
            )
            with self._platform_circuit_lock:
                self._platform_error_counts[platform] = 0
                self._platform_cooldown_until[platform] = 0.0
            return _parse_html_market_listings(
                html,
                base_url=url,
                query=query,
                platform=platform,
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )
        except Exception as exc:
            with self._platform_circuit_lock:
                self._platform_error_counts[platform] += 1
                if self._platform_error_counts[platform] >= PLATFORM_CIRCUIT_BREAKER_FAILURES:
                    self._platform_cooldown_until[platform] = (
                        time.monotonic() + PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            logger.warning(
                "%s market search failed (query=%r): %s",
                {
                    "karrot": "Karrot",
                    "joongna": "Joongna",
                    "fruitsfamily": "FruitsFamily",
                }[platform],
                query,
                exc,
            )
            return []

    def _fetch_fallback_platforms(
        self,
        platforms: Sequence[Literal["karrot", "joongna", "fruitsfamily"]],
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        """Query independent public fallback sites concurrently and isolate errors."""

        def fetch(platform: Literal["karrot", "joongna", "fruitsfamily"]) -> list[MarketListing]:
            return self._fetch_html_platform(
                platform,
                query,
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )

        with ThreadPoolExecutor(max_workers=3) as executor:
            results = executor.map(fetch, platforms)
        return [listing for platform_listings in results for listing in platform_listings]

    def harvest_bucket(
        self,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget | str = GenderTarget.UNISEX,
    ) -> list[MarketListing]:
        """Collect one target bucket sequentially from all supported local markets."""
        target = _normalize_gender_target(gender_target)
        query_set = DeterministicQueryBuilder.build(
            canonical_brand=brand,
            core_category=_core_category(category),
            gender_target=target,
        )
        query = query_set.primary_korean_query or build_wide_search_query(
            brand=brand, category=category, gender_target=target
        )
        if not query:
            return []
        results = self._fetch_bunjang(
            query,
            brand=brand,
            category=category,
            gender_target=target,
        )
        for platform in ("joongna", "fruitsfamily"):
            results.extend(
                self._fetch_html_platform(
                    platform,
                    query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
            )
        return _deduplicate_listings(results)


def resolve_market_recommended_price(
    *,
    estimate: BunjangPriceEstimate,
    llm_price_krw: int,
    vintage_tier: object,
    min_samples: int = MIN_MARKET_SAMPLE_COUNT,
) -> PriceDecision:
    """Combine live evidence with the LLM fallback and vintage price guard."""

    if estimate.sample_count >= max(1, int(min_samples)) and estimate.recommended_krw > 0:
        base_price = estimate.recommended_krw
        source = estimate.source
    else:
        base_price = 0 if isinstance(llm_price_krw, bool) else max(0, int(llm_price_krw))
        source = "global_ai_fallback"
    guarded_price = protect_vintage_price(base_price, vintage_tier) if base_price > 0 else 0
    return PriceDecision(
        recommended_krw=guarded_price,
        source=source,
        estimate=estimate,
    )


__all__ = [
    "AVAILABLE_WORDS",
    "BUNJANG_FIND_URL",
    "BUNJANG_SEARCH_URL",
    "BunjangMarketPriceClient",
    "BunjangPriceEstimate",
    "BunjangPriceProvider",
    "CORE_CATEGORY_RULES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_USER_AGENT",
    "GENDER_EXCLUSION_TERMS",
    "HttpTransport",
    "JOONGNA_SEARCH_URL",
    "KARROT_SEARCH_URL",
    "ListingStatus",
    "MarketListing",
    "MIN_APPAREL_PRICE_KRW",
    "MIN_MARKET_SAMPLE_COUNT",
    "MIN_VALID_PRICE_KRW",
    "NEW_RETAIL_TITLE_TERMS",
    "MAX_VALID_PRICE_KRW",
    "PriceDecision",
    "PriceSource",
    "SOLD_WORDS",
    "UrllibHttpTransport",
    "build_clean_query",
    "build_search_query",
    "build_wide_search_query",
    "clean_prices",
    "infer_status",
    "market_brand_aliases",
    "parse_price",
    "remove_iqr_outliers",
    "recency_weight_for_age_days",
    "resolve_market_recommended_price",
]

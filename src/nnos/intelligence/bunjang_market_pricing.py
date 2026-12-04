"""Live Bunjang market pricing ported from the proven Ninety-Nine Shell engine.

The module is deliberately stdlib-only.  ``BunjangMarketPriceClient`` talks to
Bunjang's public ``find_v2.json`` search endpoint through an injectable
``HttpTransport`` so production keeps a bounded network dependency while tests
can supply deterministic fixtures.  Every transport/parse failure degrades to an
empty estimate instead of raising into the catalog analysis pipeline.
"""

from __future__ import annotations

import json
import math
import re
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from enum import StrEnum
from html import unescape
from typing import Any, Literal, Protocol, cast, runtime_checkable
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from nnos.domain.catalog_copy import protect_vintage_price
from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import canonical_brand

BUNJANG_FIND_URL = "https://api.bunjang.co.kr/api/1/find_v2.json"
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_USER_AGENT = "NinetyNineOS/2.1 (local desktop app)"
MIN_VALID_PRICE_KRW = 501
MAX_VALID_PRICE_KRW = 100_000_000
MIN_APPAREL_PRICE_KRW = 8_000
MIN_MARKET_SAMPLE_COUNT = 3
MAX_RESPONSE_BYTES = 5_000_000
RECOMMENDATION_RATIO = 0.90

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
UI_NOISE_KEYS = frozenset(
    re.sub(r"\s+", "", keyword).casefold() for keyword in UI_NOISE_KEYWORDS
)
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
_MIXED_MAN_RE = re.compile(
    r"(?P<man>\d+(?:\.\d+)?)\s*만\s*(?P<thousand>\d+(?:\.\d+)?)?\s*천?\s*원"
)

PriceSource = Literal["bunjang_live", "llm_fallback"]


class ListingStatus(StrEnum):
    """Public listing lifecycle as exposed by Bunjang's search payload."""

    AVAILABLE = "available"
    SOLD = "sold"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MarketListing:
    """One normalized comparable listing from ``find_v2.json``."""

    title: str
    price: int
    status: ListingStatus = ListingStatus.UNKNOWN
    url: str = ""
    query: str = ""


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
    raw_count: int = 0
    sold_count: int = 0
    outlier_count: int = 0
    used_wide_query: bool = False


@dataclass(frozen=True, slots=True)
class PriceDecision:
    """Final price selected after combining live evidence with the LLM fallback."""

    recommended_krw: int
    source: PriceSource
    estimate: BunjangPriceEstimate


@runtime_checkable
class HttpTransport(Protocol):
    """Injectable synchronous GET transport for Bunjang search JSON."""

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        """Execute an HTTP GET and return a decoded JSON mapping."""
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
    return list(
        dict.fromkeys(
            part.strip()
            for text in (raw, canonical_brand(raw))
            for part in text.split("/")
            if part.strip()
        )
    )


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
        token.casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", _compact_text(brand))
    }
    candidates = (
        [search_keywords]
        if isinstance(search_keywords, str)
        else list(search_keywords or [])
    )
    search_context = " ".join(
        _compact_text(item) for item in [*candidates, *(features or [])]
    )
    category_token = _core_category(category)
    if category_token in {"", "상의", "하의", "아우터", "의류", "기타"}:
        inferred_category = _core_category(
            " ".join(_compact_text(item) for item in [*candidates, *(features or [])])
        )
        if inferred_category not in {"", "상의", "하의", "아우터", "의류", "기타"}:
            category_token = inferred_category
    target = _normalize_gender_target(gender_target)
    if target in {GenderTarget.KIDS, GenderTarget.WOMEN}:
        market_brand = (
            "폴로" if is_ralph_lauren else (brand_tokens[0] if brand_tokens else "")
        )
        gender_word = "키즈" if target == GenderTarget.KIDS else "여성"
        return " ".join(
            token for token in (market_brand, gender_word, category_token) if token
        )[:80].strip()
    category_terms = {
        token.casefold()
        for keywords, output in CORE_CATEGORY_RULES
        for token in (*keywords, output)
    }
    feature_token = ""
    if include_feature:
        is_burberry = "버버리" in brand_key or "burberry" in brand_key
        context_key = re.sub(
            r"[^0-9A-Za-z가-힣]", "", search_context
        ).casefold()
        if is_burberry and "노바체크" in context_key:
            feature_token = "노바체크"
        elif is_burberry and "체크" in context_key:
            feature_token = "체크"
        for source in ([] if feature_token else [*(features or []), *candidates]):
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
    if category_token and category_token.casefold() not in {
        token.casefold() for token in output
    }:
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
            float(mixed.group("man")) * 10_000
            + float(mixed.group("thousand") or 0) * 1_000
        )
    match = _PRICE_RE.search(text)
    if not match:
        if not re.fullmatch(r"\s*\d[\d,]*(?:\.\d+)?\s*", text):
            return None
        digits = text.replace(",", "").strip()
        return (
            round(float(digits))
            if digits and len(digits.split(".")[0]) <= 9
            else None
        )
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
    return normalized_term in title or normalized_term.replace(" ", "") in title.replace(
        " ", ""
    )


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
    for key in (
        "ad",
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


def _listing_rejection_reason(
    listing: MarketListing,
    *,
    brand: str,
    category: str,
    gender_target: GenderTarget,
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
    if any(
        _contains_title_term(compact_title, term)
        for term in COMMON_NON_CLOTHING_TERMS
    ):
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

    aliases = market_brand_aliases(brand)
    if brand and aliases and not any(
        _contains_title_term(compact_title, alias) for alias in aliases
    ):
        return "brand_mismatch"
    core_category = _core_category(category)
    if core_category:
        terms = next(
            (
                terms
                for terms, output in CORE_CATEGORY_RULES
                if output == core_category
            ),
            (),
        )
        if terms and not any(
            _contains_title_term(compact_title, term)
            for term in (*terms, core_category)
        ):
            return "category_mismatch"
    if any(
        _contains_title_term(compact_title, term)
        for term in GENDER_EXCLUSION_TERMS[gender_target]
    ):
        return "gender_mismatch"
    query_tokens = _query_relevance_tokens(listing.query)
    if query_tokens and not any(
        token in title or token.replace(" ", "") in title_key
        for token in query_tokens
    ):
        return "query_mismatch"
    return ""


def _deduplicate_listings(
    listings: Iterable[MarketListing],
) -> list[MarketListing]:
    unique: dict[tuple[str, int], MarketListing] = {}
    for listing in listings:
        identity = listing.url.strip() or _compact_text(listing.title).casefold()
        key = (identity, int(listing.price))
        current = unique.get(key)
        if current is None or (
            listing.status == ListingStatus.SOLD
            and current.status != ListingStatus.SOLD
        ):
            unique[key] = listing
    return list(unique.values())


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
    return (
        sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction
    )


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

    gaps = [
        right - left
        for left, right in zip(prices, prices[1:], strict=False)
        if right > left
    ]
    median_gap = float(statistics.median(gaps)) if gaps else 0.0
    q1, q3 = _quantile(prices, 0.25), _quantile(prices, 0.75)
    iqr = q3 - q1
    radius = max(5_000.0, median_gap * 1.5)
    if iqr > 0:
        radius = min(radius, max(5_000.0, iqr * 0.75))

    overall_median = float(statistics.median(prices))
    best_cluster: list[tuple[int, float, bool]] = []
    best_key: tuple[float, int, float, float, float] | None = None
    for center in sorted(set(prices)):
        cluster = [
            sample for sample in ordered if abs(sample[0] - center) <= radius
        ]
        total_weight = sum(weight for _price, weight, _sold in cluster)
        weighted_mean = sum(
            price * weight for price, weight, _sold in cluster
        ) / (total_weight or 1.0)
        spread = cluster[-1][0] - cluster[0][0]
        key = (
            total_weight,
            len(cluster),
            -spread,
            -abs(weighted_mean - overall_median),
            weighted_mean,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_cluster = cluster
    return best_cluster


def _calculate_statistics(
    listings: Sequence[MarketListing],
    *,
    query: str,
) -> BunjangPriceEstimate:
    raw_samples = [
        (
            item.price,
            item.status == ListingStatus.SOLD,
            1.5 if item.status == ListingStatus.SOLD else 1.0,
        )
        for item in listings
    ]
    cleaned_prices = clean_prices(
        price for price, _is_sold, _weight in raw_samples
    )
    valid_prices = remove_iqr_outliers(cleaned_prices)
    if not valid_prices:
        return BunjangPriceEstimate(
            query=query,
            raw_count=len(raw_samples),
            sold_count=sum(is_sold for _price, is_sold, _weight in raw_samples),
        )

    remaining = {price: valid_prices.count(price) for price in set(valid_prices)}
    valid_samples: list[tuple[int, bool, float]] = []
    for price, is_sold, weight in raw_samples:
        normalized = round(float(price))
        if remaining.get(normalized, 0) > 0:
            valid_samples.append((normalized, is_sold, weight))
            remaining[normalized] -= 1

    if len(valid_samples) < MIN_MARKET_SAMPLE_COUNT:
        effective_prices = sorted(price for price, _is_sold, _weight in valid_samples)
        sold_prices = sorted(
            price for price, is_sold, _weight in valid_samples if is_sold
        )
        center_values = sold_prices or effective_prices
        clean_average = round(statistics.median(center_values))
    else:
        cluster = _density_peak_cluster(
            [
                (price, weight, is_sold)
                for price, is_sold, weight in valid_samples
            ]
        )
        effective_prices = sorted(price for price, _weight, _is_sold in cluster)
        total_weight = sum(weight for _price, weight, _sold in cluster)
        clean_average = round(
            sum(price * weight for price, weight, _sold in cluster)
            / (total_weight or 1.0)
        )

    effective_counter = {price: effective_prices.count(price) for price in set(effective_prices)}
    sold_count = 0
    for price, is_sold, _weight in valid_samples:
        if effective_counter.get(price, 0) > 0:
            sold_count += bool(is_sold)
            effective_counter[price] -= 1
    recommended = int(
        round((clean_average * RECOMMENDATION_RATIO) / 1_000) * 1_000
    )
    return BunjangPriceEstimate(
        recommended_krw=max(0, recommended),
        min_krw=effective_prices[0],
        median_krw=round(statistics.median(effective_prices)),
        max_krw=effective_prices[-1],
        sample_count=len(valid_prices),
        query=query,
        raw_count=len(raw_samples),
        sold_count=sold_count,
        outlier_count=len(cleaned_prices) - len(valid_prices),
    )


def _parse_rows(
    rows: Sequence[object],
    *,
    query: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
) -> list[MarketListing]:
    listings: list[MarketListing] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if _row_is_advertisement(row):
            continue
        title = _compact_text(row.get("name") or row.get("title"))
        price = parse_price(row.get("price"))
        if not title or price is None:
            continue
        status_code = str(row.get("status") or "").strip()
        status = (
            ListingStatus.AVAILABLE
            if status_code in {"", "0", "1"}
            else ListingStatus.SOLD
        )
        product_id = _compact_text(row.get("pid"))
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=status,
            url=(
                f"https://m.bunjang.co.kr/products/{product_id}"
                if product_id
                else ""
            ),
            query=query,
        )
        if _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
        ):
            continue
        listings.append(listing)
    return _deduplicate_listings(listings)


class BunjangMarketPriceClient:
    """Fetch live Bunjang comparables and produce a guarded price estimate."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        page_size: int = 20,
        min_samples: int = MIN_MARKET_SAMPLE_COUNT,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        if page_size < 1:
            raise ValueError(f"page_size must be >= 1, got {page_size}")
        self._transport = transport or UrllibHttpTransport(
            timeout_seconds=timeout_seconds
        )
        self._timeout_seconds = float(timeout_seconds)
        self._page_size = int(page_size)
        self._min_samples = max(1, int(min_samples))
        self._headers: dict[str, str] = {
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
        }

    @property
    def timeout_seconds(self) -> float:
        """Return the effective per-request timeout in seconds."""
        return self._timeout_seconds

    def estimate(
        self,
        *,
        brand: str = "",
        category: str = "",
        search_keywords: Sequence[str] | str | None = None,
        style_code: str = "",
        features: Sequence[str] | None = None,
        gender_target: GenderTarget | str = GenderTarget.MEN,
    ) -> BunjangPriceEstimate:
        """Return live price evidence, falling back once to a wide query."""

        target = _normalize_gender_target(gender_target)
        narrow_query = build_search_query(
            search_keywords,
            brand=brand,
            category=category,
            style_code=style_code,
            features=features,
            gender_target=target,
        )
        narrow = (
            self._fetch_estimate(
                narrow_query,
                brand=brand,
                category=category,
                gender_target=target,
            )
            if narrow_query
            else BunjangPriceEstimate()
        )
        if narrow.sample_count >= self._min_samples:
            return narrow

        wide_query = build_wide_search_query(
            brand=brand,
            category=category,
            features=features,
            gender_target=target,
        )
        if wide_query and wide_query.casefold() != narrow_query.casefold():
            wide = self._fetch_estimate(
                wide_query,
                brand=brand,
                category=category,
                gender_target=target,
            )
            if wide.sample_count > 0:
                return replace(wide, used_wide_query=True)
        return narrow

    def _build_url(self, query: str) -> str:
        params = urlencode(
            {
                "q": query,
                "order": "date",
                "page": 0,
                "n": self._page_size,
                "stat_device": "w",
                "stat_category_required": 1,
                "req_ref": "search",
                "version": 4,
            }
        )
        return f"{BUNJANG_FIND_URL}?{params}"

    def _fetch_estimate(
        self,
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
    ) -> BunjangPriceEstimate:
        try:
            payload = self._transport.get_json(
                self._build_url(query),
                headers=self._headers,
                timeout_sec=self._timeout_seconds,
            )
        except Exception:
            return BunjangPriceEstimate(query=query)
        rows = payload.get("list")
        if not isinstance(rows, list):
            return BunjangPriceEstimate(query=query)
        listings = _parse_rows(
            rows,
            query=query,
            brand=brand,
            category=category,
            gender_target=gender_target,
        )
        return _calculate_statistics(listings, query=query)


def resolve_market_recommended_price(
    *,
    estimate: BunjangPriceEstimate,
    llm_price_krw: int,
    vintage_tier: object,
    min_samples: int = MIN_MARKET_SAMPLE_COUNT,
) -> PriceDecision:
    """Combine live evidence with the LLM fallback and vintage price guard."""

    if (
        estimate.sample_count >= max(1, int(min_samples))
        and estimate.recommended_krw > 0
    ):
        base_price = estimate.recommended_krw
        source: PriceSource = "bunjang_live"
    else:
        base_price = (
            0
            if isinstance(llm_price_krw, bool)
            else max(0, int(llm_price_krw))
        )
        source = "llm_fallback"
    guarded_price = (
        protect_vintage_price(base_price, vintage_tier) if base_price > 0 else 0
    )
    return PriceDecision(
        recommended_krw=guarded_price,
        source=source,
        estimate=estimate,
    )


__all__ = [
    "AVAILABLE_WORDS",
    "BUNJANG_FIND_URL",
    "BunjangMarketPriceClient",
    "BunjangPriceEstimate",
    "BunjangPriceProvider",
    "CORE_CATEGORY_RULES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_USER_AGENT",
    "GENDER_EXCLUSION_TERMS",
    "HttpTransport",
    "ListingStatus",
    "MarketListing",
    "MIN_APPAREL_PRICE_KRW",
    "MIN_MARKET_SAMPLE_COUNT",
    "MIN_VALID_PRICE_KRW",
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
    "resolve_market_recommended_price",
]

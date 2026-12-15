"""Query construction, title/price parsing, and listing filters for marketplace pricing."""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal
from urllib.parse import urljoin

from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import canonical_brand
from nnos.intelligence.brand_aliases import BRAND_ALIAS_TABLE
from nnos.intelligence.bunjang_pricing_models import (
    MAX_VALID_PRICE_KRW,
    MIN_APPAREL_PRICE_KRW,
    MIN_VALID_PRICE_KRW,
    ListingStatus,
    MarketListing,
    _compact_text,
    _contains_title_term,
)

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

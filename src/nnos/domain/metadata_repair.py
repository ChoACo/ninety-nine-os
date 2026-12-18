"""Deterministic metadata repair for recovered Bunjang/Band SKUs."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from nnos.domain.categories import BunjangCategoryLeaf, load_bunjang_categories
from nnos.domain.enums import GenderTarget
from nnos.domain.gender_taxonomy import (
    classify_brand_gender,
    heal_corrupted_category,
    is_kids_only_garment,
    is_unambiguous_kids_size,
)
from nnos.intelligence.pricing_engine_v2 import resolve_market_tier

_SKIP_BRACKET_TOKENS = frozenset(
    {
        "당일발송",
        "무료배송",
        "정품",
        "새상품",
        "택포",
        "급처",
        "할인",
        "세일",
        "원사이즈",
        "프리사이즈",
        "프리",
        "FREE",
        "ONE",
        "ONESIZE",
        "F",
        "F1",
        "F2",
        "OS",
    }
)

_SIZE_TOKEN_RE = re.compile(
    r"^(?:XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|FREE|F\d?|ONE|OS|원사이즈|프리|"
    r"\d{1,3}(?:[-~/]\d{1,3}[A-Z]?)?(?:세|호|개월|Y|M|T)?|"
    r"\d{2}x\d{2}|W\d{2}(?:\s*L\d{2})?)$",
    re.IGNORECASE,
)

_KIDS_HINTS = (
    "키즈",
    "kids",
    "주니어",
    "junior",
    "아동",
    "유아",
    "베이비",
    "여아",
    "남아",
    "어린이",
    "초등",
    "바디수트",
    "우주복",
    "롬퍼",
    "탑텐키즈",
    "아디다스키즈",
    "노스페이스키즈",
    "닥스키즈",
    "닥스 키즈",
    "베베드피노",
    "베베 드 피노",
    "bebe de pino",
    "로아앤제인",
    "roa&jane",
)
_KIDS_SIZES = frozenset(
    {"80", "85", "90", "100", "110", "120", "128", "130", "140", "150", "155", "160", "165"}
)
_AGE_SIZE_RE = re.compile(r"^\d{1,2}(?:[-~/]\d{1,2})?(?:세|개월|Y|M|T)$", re.IGNORECASE)

_WOMEN_HINTS = (
    "여성",
    "우먼",
    "우먼스",
    "women",
    "woman",
    "ladies",
    "레이디",
    "원피스",
    "스커트",
    "치마",
    "블라우스",
    "레깅스",
    "크롭",
    "쉬즈미스",
    "she's miss",
    "미쏘",
    "mixxo",
    "mix xo",
    "ab.f.z",
    "럭키슈에뜨",
    "시스템",
    "타임",
    "마인",
    "지컷",
    "온앤온",
    "리스트",
    "올리브데올리브",
    "쥬시쥬디",
    "톰보이",
    "스튜디오톰보이",
    "스튜디오 톰보이",
    "studio tomboy",
    "써스데이아일랜드",
    "써스데이 아일랜드",
    "thursday island",
    "듀엘",
    "dewl",
    "로엠",
    "whaleco",
)
_WOMEN_SIZES = frozenset({"44", "55", "66", "77", "88", "F1", "165/70A", "160/66A", "155/62A"})

_MEN_HINTS = ("남성", "맨즈", "옴므", "homme", "men's", "mens")

_CATEGORY_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("패딩/점퍼", ("패딩", "푸퍼", "다운", "구스", "덕다운", "점퍼", "블루종", "봄버", "항공점퍼")),
    ("코트", ("코트", "트렌치", "더플코트", "하프코트", "롱코트")),
    (
        "자켓",
        (
            "자켓", "재킷", "바람막이", "윈드브레이커", "블레이저",
            "아노락", "플리스", "후리스", "집업",
        ),
    ),
    ("니트/스웨터", ("니트", "스웨터", "터틀넥", "목폴라", "풀오버")),
    ("가디건", ("가디건", "카디건")),
    ("후드/맨투맨", ("후드", "후디", "맨투맨", "스웻셔츠", "스웨트셔츠")),
    ("셔츠/블라우스", ("블라우스", "셔츠", "남방", "옥스포드")),
    ("티셔츠", ("티셔츠", "반팔", "긴팔티", "폴로", "카라티", "피케", "나시티", "나시", "민소매")),
    ("원피스", ("바디수트", "점프수트", "롬퍼", "우주복", "원피스", "드레스")),
    ("스커트", ("스커트", "치마", "미니스커트", "롱스커트")),
    ("데님/청바지", ("청바지", "데님", "진", "501", "513", "스트레이트핏")),
    (
        "팬츠/바지",
        ("팬츠", "바지", "슬랙스", "치노", "카고", "조거", "트레이닝", "레깅스", "반바지", "쇼츠"),
    ),
    ("조끼/베스트", ("조끼", "베스트", "vest")),
    ("정장/수트", ("정장", "수트", "슈트", "셋업")),
)

_WINTER_HINTS = (
    "패딩", "푸퍼", "다운", "구스", "덕다운", "코트", "기모",
    "플리스", "후리스", "울", "캐시미어", "겨울", "터틀넥",
)
_SUMMER_HINTS = (
    "반팔", "반바지", "쇼츠", "민소매", "나시", "린넨", "리넨", "시어서커", "여름", "쿨",
)

_KNOWN_BRAND_PATTERNS: tuple[tuple[str, str], ...] = (
    ("TOP TEN KIDS", "탑텐키즈"),
    ("TOPTEN KIDS", "탑텐키즈"),
    ("탑텐키즈", "탑텐키즈"),
    ("SHE'S MISS", "쉬즈미스"),
    ("쉬즈미스", "쉬즈미스"),
    ("AB.F.Z", "ab.f.z"),
    ("닥스 키즈", "닥스키즈"),
    ("닥스키즈", "닥스키즈"),
    ("DAKS KIDS", "닥스키즈"),
    ("MIX XO", "미쏘"),
    ("MIXXO", "미쏘"),
    ("미쏘", "미쏘"),
    ("THE NORTH FACE", "노스페이스"),
    ("노스페이스", "노스페이스"),
    ("KOLON SPORT", "코오롱스포츠"),
    ("코오롱스포츠", "코오롱스포츠"),
    ("코오롱", "코오롱스포츠"),
    ("ADIDAS KIDS", "아디다스키즈"),
    ("아디다스 키즈", "아디다스키즈"),
    ("ADIDAS", "아디다스"),
    ("아디다스", "아디다스"),
    ("NIKE", "나이키"),
    ("나이키", "나이키"),
    ("MUSINSA STANDARD", "무신사스탠다드"),
    ("무신사스탠다드", "무신사스탠다드"),
    ("무신사 스탠다드", "무신사스탠다드"),
    ("POLO RALPH LAUREN", "폴로랄프로렌"),
    ("RALPH LAUREN", "폴로랄프로렌"),
    ("LACOSTE", "라코스테"),
    ("라코스테", "라코스테"),
    ("BEANPOLE", "빈폴"),
    ("빈폴", "빈폴"),
    ("HAZZYS", "헤지스"),
    ("헤지스", "헤지스"),
    ("BURBERRY", "버버리"),
    ("버버리", "버버리"),
    ("KENZO", "겐조"),
    ("겐조", "겐조"),
    ("LEVI'S", "리바이스"),
    ("리바이스", "리바이스"),
    ("LUCKY CHOUETTE", "럭키슈에뜨"),
    ("럭키슈에뜨", "럭키슈에뜨"),
    ("DAKS", "닥스"),
    ("닥스", "닥스"),
    ("폴로", "폴로랄프로렌"),
    ("UMBRO", "엄브로"),
    ("엄브로", "엄브로"),
    ("TOMMY HILFIGER", "타미힐피거"),
    ("타미힐피거", "타미힐피거"),
    ("STUSSY", "스투시"),
    ("스투시", "스투시"),
    ("CARHARTT", "칼하트"),
    ("칼하트", "칼하트"),
    ("PATAGONIA", "파타고니아"),
    ("파타고니아", "파타고니아"),
    ("ARC'TERYX", "아크테릭스"),
    ("아크테릭스", "아크테릭스"),
    ("DESCENTE", "데상트"),
    ("데상트", "데상트"),
    ("NEW BALANCE", "뉴발란스"),
    ("뉴발란스", "뉴발란스"),
    ("WHALECO", "Whaleco"),
    # Expanded production Band/Bunjang brand dictionary (PR-32.6)
    ("UNITED COLORS OF BENETTON", "베네통"),
    ("BENETTON", "베네통"),
    ("베네통", "베네통"),
    ("STUDIO TOMBOY", "스튜디오톰보이"),
    ("스튜디오 톰보이", "스튜디오톰보이"),
    ("스튜디오톰보이", "스튜디오톰보이"),
    ("THURSDAY ISLAND", "써스데이아일랜드"),
    ("써스데이 아일랜드", "써스데이아일랜드"),
    ("써스데이아일랜드", "써스데이아일랜드"),
    ("BEBE DE PINO", "베베드피노"),
    ("베베 드 피노", "베베드피노"),
    ("베베드피노", "베베드피노"),
    ("UNDER ARMOUR", "언더아머"),
    ("언더아머", "언더아머"),
    ("CALVIN KLEIN", "캘빈클라인"),
    ("캘빈클라인", "캘빈클라인"),
    ("LOUIS CASTEL", "루이카스텔"),
    ("루이카스텔", "루이카스텔"),
    ("루이까또즈", "루이까또즈"),
    ("CHASECULT", "체스컬트"),
    ("체스컬트", "체스컬트"),
    ("KANGOL", "캉골"),
    ("캉골", "캉골"),
    ("AGNES B.", "아그네스베"),
    ("AGNES B", "아그네스베"),
    ("아가네스베", "아그네스베"),
    ("아그네스베", "아그네스베"),
    ("ROA&JANE", "로아앤제인"),
    ("로아앤제인", "로아앤제인"),
    ("S-BIN JEANS", "S-BIN"),
    ("S-BIN", "S-BIN"),
    ("COLUMBIA", "컬럼비아"),
    ("콜롬비아", "컬럼비아"),
    ("컬럼비아", "컬럼비아"),
    ("STONE ISLAND", "스톤아일랜드"),
    ("스톤아일랜드", "스톤아일랜드"),
    ("MONCLER", "몽클레르"),
    ("몽클레르", "몽클레르"),
    ("MAXMARA", "막스마라"),
    ("MAX MARA", "막스마라"),
    ("막스마라", "막스마라"),
    ("ONITSUKA TIGER", "오니츠카타이거"),
    ("오니츠카타이거", "오니츠카타이거"),
    ("WOOYOUNGMI", "우영미"),
    ("우영미", "우영미"),
    ("EDITION", "에디션"),
    ("에디션", "에디션"),
    ("DEWL", "듀엘"),
    ("듀엘", "듀엘"),
    ("EIDER", "아이더"),
    ("아이더", "아이더"),
    ("NBA", "NBA"),
    ("MLB", "MLB"),
    ("BOSS", "보스"),
    ("K2", "K2"),
    ("SJYP", "SJYP"),
    ("SJ", "SJ"),
)


@dataclass(frozen=True, slots=True)
class RepairedMetadata:
    """Inferred metadata values for one recovered or incomplete SKU."""

    brand: str
    category: str
    gender_target: GenderTarget
    size: str
    garment_season: str
    market_tier: str


@lru_cache(maxsize=1)
def _bunjang_leaves() -> dict[int, BunjangCategoryLeaf]:
    try:
        leaves, _ = load_bunjang_categories()
        return leaves
    except Exception:
        return {}


def is_bogus_brand(value: str) -> bool:
    """Return True if a brand string is empty or actually a size/age/promo token."""
    cleaned = value.strip()
    if not cleaned or cleaned in {"—", "-", "기타", "없음"}:
        return True
    upper = cleaned.upper()
    if upper in _SKIP_BRACKET_TOKENS:
        return True
    if _SIZE_TOKEN_RE.fullmatch(cleaned):
        return True
    return False


def _brand_pattern_matches(pattern: str, haystack: str) -> bool:
    token = pattern.upper()
    if token == "폴로":
        # Avoid misclassifying generic '폴로 티셔츠/카라티/셔츠' when not Ralph Lauren.
        cleaned = re.sub(
            r"폴로\s*(?:티셔츠|티|카라티|셔츠|피케|니트)",
            " ",
            haystack,
        )
        return "폴로" in cleaned
    # Short ASCII brand abbreviations require word boundaries to prevent substring collisions.
    if len(token) <= 4 and token.isascii() and token.replace("-", "").isalnum():
        return re.search(rf"(?<![A-Z0-9]){re.escape(token)}(?![A-Z0-9])", haystack) is not None
    return token in haystack


def _extract_brand(title: str, description: str, current_brand: str) -> str:
    if not is_bogus_brand(current_brand):
        return current_brand.strip()
    haystack = f"{title} {description[:200]}".upper()
    for pattern, canonical in _KNOWN_BRAND_PATTERNS:
        if _brand_pattern_matches(pattern, haystack):
            return canonical
    for token in re.findall(r"\[([^\]]+)\]", title):
        candidate = token.strip()
        if not is_bogus_brand(candidate):
            return candidate
    return ""


def _extract_size(title: str, current_size: str) -> str:
    cleaned = current_size.strip()
    if cleaned and cleaned.upper() not in {"FREE", "F", "—", "-"}:
        return cleaned
    for token in re.findall(r"\[([^\]]+)\]", title):
        candidate = token.strip()
        if candidate in _SKIP_BRACKET_TOKENS and candidate.upper() not in {"F1", "원사이즈"}:
            continue
        if _SIZE_TOKEN_RE.fullmatch(candidate):
            if candidate in {"원사이즈", "프리"}:
                return "Free"
            return candidate if any("가" <= ch <= "힣" for ch in candidate) else candidate.upper()
    return cleaned or "Free"


def _infer_from_bunjang_category_id(category_id: str) -> tuple[str, GenderTarget | None]:
    raw = str(category_id or "").strip()
    if not raw.isdigit():
        return "", None
    leaf = _bunjang_leaves().get(int(raw))
    if leaf is None:
        return "", None
    top = leaf.top_name
    gender: GenderTarget | None = None
    if "여성" in top:
        gender = GenderTarget.WOMEN
    elif "남성" in top:
        gender = GenderTarget.MEN
    elif "키즈" in top or "유아" in top or "아동" in top:
        gender = GenderTarget.KIDS
    category = leaf.name or leaf.mid_name or ""
    return category, gender


def infer_sku_metadata(
    *,
    title: str,
    description: str = "",
    current_brand: str = "",
    current_category: str = "",
    current_gender: GenderTarget | str = GenderTarget.MEN,
    current_size: str = "Free",
    bunjang_category_id: str = "",
    price_krw: int = 0,
    attributes: dict[str, Any] | None = None,
) -> RepairedMetadata:
    """Infer clean brand, category, gender, size, season, and 3-tier from all signals."""
    brand = _extract_brand(title, description, current_brand)
    size = _extract_size(title, current_size)
    combined = f"{title} {brand} {description[:300]}"
    lowered = combined.casefold()

    cat_from_id, gender_from_id = _infer_from_bunjang_category_id(bunjang_category_id)

    # Category — also repair known misclassifications such as 바디수트 -> 정장/수트
    category = current_category.strip()
    if category == "정장/수트" and any(
        kw in lowered for kw in ("바디수트", "점프수트", "롬퍼", "우주복")
    ):
        category = ""
    if not category or category == "기타":
        if cat_from_id:
            category = cat_from_id
        else:
            for mapped_cat, keywords in _CATEGORY_RULES:
                if any(kw in lowered for kw in keywords):
                    category = mapped_cat
                    break
            if not category:
                category = "기타"

    # Gender (strong brand/garment/size signals override stale/misfiled category_id)
    brand_gender = classify_brand_gender(brand, combined)
    strong_kids = (
        brand_gender == "KIDS"
        or is_kids_only_garment(f"{category} {combined}")
        or is_unambiguous_kids_size(size, combined)
        or any(h in lowered for h in _KIDS_HINTS)
        or _AGE_SIZE_RE.fullmatch(size) is not None
        or (
            size in _KIDS_SIZES
            and (
                "키즈" in lowered
                or "아동" in lowered
                or (size.isdigit() and (int(size) <= 80 or int(size) >= 120))
            )
        )
    )
    gender: GenderTarget | None
    if strong_kids:
        gender = GenderTarget.KIDS
    elif gender_from_id is not None:
        gender = gender_from_id
    elif brand_gender == "MEN" or any(h in lowered for h in _MEN_HINTS):
        gender = GenderTarget.MEN
    elif (
        brand_gender == "WOMEN"
        or any(h in lowered for h in _WOMEN_HINTS)
        or size.upper() in _WOMEN_SIZES
    ):
        gender = GenderTarget.WOMEN
    else:
        existing = (
            current_gender
            if isinstance(current_gender, GenderTarget)
            else GenderTarget(str(current_gender or "UNISEX"))
        )
        gender = existing if existing != GenderTarget.MEN else GenderTarget.UNISEX

    category = heal_corrupted_category(category, gender)

    # Season
    if any(h in lowered for h in _WINTER_HINTS):
        season = "WINTER"
    elif any(h in lowered for h in _SUMMER_HINTS):
        season = "SUMMER"
    else:
        season = "SPRING_FALL"

    # 3-Tier
    tier = resolve_market_tier(
        brand=brand,
        p50_krw=price_krw,
        sample_count=3 if price_krw > 0 else 0,
    )
    tier_value = tier.value if hasattr(tier, "value") else str(tier)

    return RepairedMetadata(
        brand=brand,
        category=category,
        gender_target=gender,
        size=size,
        garment_season=season,
        market_tier=tier_value,
    )

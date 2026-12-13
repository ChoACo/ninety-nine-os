"""Brand, audience, and size normalization rules (Layer 0)."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping
from typing import Any

from nnos.domain.categories import is_size_exempt_category
from nnos.domain.gender_taxonomy import (
    classify_brand_gender,
    heal_corrupted_category,
    is_kids_only_garment,
    is_unambiguous_kids_size,
)

_UNKNOWN_SIZE_VALUES = {
    "",
    "확인 필요",
    "확인바람",
    "미확인",
    "미상",
    "기타",
    "free",
    "one size",
    "onesize",
}
_INVALID_BARE_SIZE_TOKENS: frozenset[str] = frozenset({
    "Y",
    "YR",
    "YRS",
    "YEAR",
    "YEARS",
    "MO",
    "MOS",
    "MONTH",
    "MONTHS",
    "CM",
    "MM",
    "INCH",
    "INCHES",
    "SIZE",
    "TAG",
    "KIDS",
    "KID",
    "BOYS",
    "BOY",
    "GIRLS",
    "GIRL",
    "YOUTH",
    "JUNIOR",
    "BABY",
    "ADULT",
    "MEN",
    "WOMEN",
    "UNISEX",
    "N/A",
    "NA",
    "NONE",
    "NULL",
    "UNKNOWN",
})
_AUDIENCE_PREFIX_RE = re.compile(
    r"^(?:유아동의류|유아동복|아동의류|아동복|유아복|유아동|"
    r"여주니어|남주니어|주니어|베이비|여아|남아|키즈|아동|유아)(?:[\s>/·-]+|$)",
    re.I,
)
_KIDS_MASK_RE = re.compile(
    r"\b(?:KID\s*(?:MOHAIR|SKIN|LEATHER)|BABY\s*(?:ALPACA|CASHMERE|LAMBSWOOL)|"
    r"BOYFRIEND|GIRLFRIEND)\b|"
    r"키드\s*(?:모헤어|스킨)|베이비\s*(?:알파카|캐시미어)|보이프렌드",
    re.I,
)
_ADULT_BRANDS = (
    "우영미",
    "wooyoungmi",
    "마르지엘라",
    "메종마르지엘라",
    "maison margiela",
    "솔리드옴므",
    "solid homme",
    "시스템옴므",
    "system homme",
    "타임옴므",
    "time homme",
    "아크네스튜디오",
    "acne studios",
    "아워레가시",
    "our legacy",
    "스톤아일랜드",
    "stone island",
    "릭오웬스",
    "rick owens",
    "준지",
    "juun.j",
    "아미",
    "ami",
    "아페쎄",
    "a.p.c.",
    "메종키츠네",
    "maison kitsune",
    "톰브라운",
    "thom browne",
    "슈프림",
    "supreme",
    "스투시",
    "stussy",
    "팔라스",
    "palace",
    "엔지니어드가먼츠",
    "니들스",
    "비즈빔",
)

_BRAND_ALIASES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("DAKS", "닥스", "다크스"), "닥스 / DAKS"),
    (("DYNAFIT", "다이나핏", "다이나피트"), "다이나핏 / DYNAFIT"),
    (("HAZZYS", "HAZZY'S", "헤지스", "헤찌스", "하찌스"), "헤지스 / HAZZYS"),
    (
        ("TOMMYHILFIGER", "TOMMY HILFIGER", "타미힐피거", "톰미힐피거"),
        "타미 힐피거 / TOMMY HILFIGER",
    ),
    (("LACOSTE", "라코스테"), "라코스테 / LACOSTE"),
    (("NEW BALANCE", "NEWBALANCE", "뉴발란스"), "뉴발란스 / NEW BALANCE"),
    (("JUSTFIT", "JUST FIT", "저스트핏"), "저스트핏 / JUSTFIT"),
)

_TITLE_COLOR_WORDS = (
    "블랙앤화이트", "검정색", "빨간색", "아이보리", "차콜", "버건디", "옐로우",
    "오렌지", "올리브", "네이비", "화이트", "그레이", "베이지", "브라운",
    "블랙", "검정", "흰색", "회색", "블루", "청색", "카키", "그린", "녹색",
    "레드", "와인", "핑크", "퍼플", "크림", "Black", "White", "Gray", "Grey",
    "Navy", "Blue", "Beige", "Brown", "Khaki", "Green", "Red", "Pink", "Ivory",
    "Charcoal", "Olive", "Yellow", "Purple", "Orange", "Cream",
)
_TITLE_COLOR_EN_RE = re.compile(
    r"(?<![0-9A-Za-z])(?:"
    + "|".join(re.escape(word) for word in sorted(_TITLE_COLOR_WORDS, key=len, reverse=True))
    + r")(?![0-9A-Za-z])",
    re.IGNORECASE,
)
_TITLE_COLOR_KO_RE = re.compile(
    r"(?<![가-힣])(?:"
    + "|".join(
        re.escape(word)
        for word in sorted(
            (word for word in _TITLE_COLOR_WORDS if re.search(r"[가-힣]", word)),
            key=len,
            reverse=True,
        )
    )
    + ")"
)

_THREE_PART_BODY_SIZE_RE = re.compile(
    r"(?<!\d)(\d{2,3})\s*[-–]\s*\d{2,3}\s*[-–]\s*1[4-9]\d(?!\d)"
)
_WAIST_LABEL_RE = re.compile(
    r"(?:허리\s*(?:둘레)?|waist)\s*[:：]?\s*(\d{2,3}(?:[.,]\d+)?)\s*(?:cm|센티미터)?",
    re.IGNORECASE,
)
_BOTTOM_CATEGORY_TERMS = (
    "하의",
    "바지",
    "팬츠",
    "슬랙스",
    "데님",
    "청바지",
    "레깅스",
    "반바지",
    "쇼츠",
    "trouser",
    "pants",
    "jean",
)
_ADULT_SIZE_RANGE_RE = re.compile(
    r"(?<!\d)(?:EU|IT|FR)?\s*(?:4[4-9]|5[0-6])\s*[-~]\s*(?:4[4-9]|5[0-6])(?!\d)"
)
_ADULT_EU_SIZE_RE = re.compile(
    r"(?<!\d)(?:EU|IT|FR)\s*(?:4[4-9]|5[0-6])(?!\d)"
)
_ADULT_BODY_SIZE_RANGE_RE = re.compile(
    r"(?<!\d)(?:85|90|95|100|105|110|115)\s*[-~]\s*"
    r"(?:85|90|95|100|105|110|115)(?!\d)"
)
_ADULT_MEASUREMENT_RANGE_RE = re.compile(
    r"\b(?:CHEST|BUST|WAIST|SHOULDER|가슴|허리|어깨)\s*[:：]?\s*"
    r"(?:9[0-9]|1[0-2][0-9])\s*[-~]\s*(?:9[0-9]|1[0-2][0-9])\b"
)
_GBT_ADULT_SIZE_RE = re.compile(r"(?<!\d)(1[5-9]\d)\s*/\s*(\d{2,3})([ABCY]?)\b", re.I)
_EXPLICIT_KIDS_RE = re.compile(
    r"\b(?:KIDS?|JUNIOR|BABY|TODDLER|INFANT|BOYS?|GIRLS?|YOUTH)\b|"
    r"남아|여아|유아|베이비|주니어|아동|키즈|신생아|바디수트|보디수트|우주복|롬퍼|배냇저고리|"
    r"\b\d{1,2}\s*(?:개월|세|MONTHS?|MOS?|YEARS?|YRS?)\b|"
    r"\b(?:3M|6M|9M|12M|18M|24M|36M|[2-7]T|\d{1,2}-\d{1,2}Y)\b|"
    r"(?<!\d)(?:60|65|70|75|80|85|90|95|100|110|120|130|140|150|160|170)\s*호(?![가-힣])",
    re.I,
)
_NUMBERED_SIZE_LABEL_RE = re.compile(r"(?<!\d)(\d{2,3})\s*사이즈(?![가-힣])", re.I)
_CATEGORY_PATH_ROOT_RE = re.compile(r"(?:^|\s)(?:아동복|아동의류|유아동|키즈|여성의류|남성의류)$")

_LATIN_SPECIAL_FOLDS = {
    "ø": "o",
    "Ø": "O",
    "ß": "ss",
    "æ": "ae",
    "Æ": "AE",
    "œ": "oe",
    "Œ": "OE",
    "ł": "l",
    "Ł": "L",
    "đ": "d",
    "Đ": "D",
}


def fold_latin_diacritics(text: str) -> str:
    """Remove Latin diacritics while leaving every non-Latin character untouched."""
    folded: list[str] = []
    previous_was_latin = False
    for character in text:
        special = _LATIN_SPECIAL_FOLDS.get(character)
        if special is not None:
            folded.append(special)
            previous_was_latin = True
        elif unicodedata.name(character, "").startswith("LATIN"):
            decomposed = unicodedata.normalize("NFKD", character)
            folded.append(
                "".join(
                    _LATIN_SPECIAL_FOLDS.get(part, part)
                    for part in decomposed
                    if unicodedata.category(part) != "Mn"
                )
            )
            previous_was_latin = True
        elif unicodedata.category(character) == "Mn" and previous_was_latin:
            # Also accept text that arrived already decomposed (for example
            # ``e`` followed by COMBINING ACUTE ACCENT).
            continue
        else:
            folded.append(character)
            previous_was_latin = False
    return "".join(folded)


def normalize_product_title(value: object, *, max_length: int = 40) -> str:
    """Remove category paths/repeated size labels and safely fit a marketplace title."""
    text = fold_latin_diacritics(re.sub(r"\s+", " ", str(value or ""))).strip()
    # Category breadcrumbs belong in the category field, never in customer-facing titles.
    if ">" in text:
        text = text.split(">", 1)[0].rstrip(" \t-–|/,·:")
        text = _CATEGORY_PATH_ROOT_RE.sub("", text).strip(" \t-–|/,·:")

    # Keep a leading editorial size marker, but remove repeated copies of that
    # exact standalone size anywhere else in the title (e.g. ``[M] ... M``).
    leading_size = re.match(r"^\[\s*([^\]]+)\s*\]\s+", text)
    if leading_size:
        duplicate_pattern = _marked_size_token_pattern(leading_size.group(1))
        if duplicate_pattern is not None:
            text = (
                text[: leading_size.end()]
                + duplicate_pattern.sub(" ", text[leading_size.end() :])
            )

    numbered_sizes = {match.group(1) for match in _NUMBERED_SIZE_LABEL_RE.finditer(text)}
    for number in numbered_sizes:
        if re.search(rf"(?<!\d){re.escape(number)}(?!\d)", _NUMBERED_SIZE_LABEL_RE.sub("", text)):
            text = re.sub(
                rf"(?<!\d){re.escape(number)}\s*사이즈(?![가-힣])", " ", text, flags=re.I
            )
        else:
            text = re.sub(
                rf"(?<!\d){re.escape(number)}\s*사이즈(?![가-힣])", number, text, flags=re.I
            )
    text = re.sub(r"\s+", " ", text).strip(" \t-–|/,·:")
    if len(text) <= max_length:
        return text

    words = text.split()
    shortened = ""
    for word in words:
        candidate = f"{shortened} {word}".strip()
        if len(candidate) > max_length:
            break
        shortened = candidate
    if shortened:
        return shortened.rstrip(" \t-–|/,·:")
    return text[:max_length].rstrip(" \t-–|/,·:")


def normalize_exact_match_title(value: object) -> str:
    """Normalize only whitespace, Latin accents, and case for exact matching."""
    text = fold_latin_diacritics(str(value or ""))
    return re.sub(r"\s+", " ", text).strip().casefold()


def _title_size_key(value: str) -> str:
    compact = re.sub(r"\s+", "", value).casefold()
    compact = re.sub(r"사이즈$", "", compact)
    return compact


def _marked_size_token_pattern(value: str) -> re.Pattern[str] | None:
    """Build a whole-token matcher only for recognized garment-size markers."""
    marker = _title_size_key(value)
    age_range = re.fullmatch(r"(\d{1,3})[-–~](\d{1,3})세", marker)
    if age_range:
        token = (
            rf"{age_range.group(1)}\s*[-–~]\s*{age_range.group(2)}\s*세"
        )
    elif re.fullmatch(r"\d{1,3}", marker):
        token = re.escape(marker)
    elif marker in {
        "2xs",
        "xxs",
        "xs",
        "s",
        "m",
        "l",
        "xl",
        "xxl",
        "2xl",
        "3xl",
        "4xl",
        "free",
        "onesize",
    }:
        token = re.escape(marker)
    else:
        return None
    return re.compile(
        rf"(?<![\w])(?:{token})(?:\s*사이즈)?(?![\w])",
        re.IGNORECASE,
    )


def preserve_printed_size(value: object, source: object) -> str:
    """Keep a legible printed garment size verbatim; never infer a replacement."""
    if source not in {"neck_tag", "care_tag", "garment_print"}:
        return "확인 필요"
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    return text or "확인 필요"


def _brand_key(value: object) -> str:
    folded = fold_latin_diacritics(str(value or ""))
    return re.sub(r"[^0-9A-Za-z가-힣]", "", folded).casefold()


def canonical_brand(value: object, evidence: Iterable[object] = ()) -> str:
    """Return the canonical spelling for a confirmed brand identity.

    A confirmed image identity must not be replaced by a brand mentioned only
    in styling suggestions or OCR care-label text.
    """

    raw = fold_latin_diacritics(str(value or "").strip())
    sources = [raw, *raw.split("/")] if raw else [str(item or "") for item in evidence]
    for source in sources:
        compact = _brand_key(source)
        for aliases, canonical in _BRAND_ALIASES:
            if any(_brand_key(alias) == compact for alias in aliases) or compact == _brand_key(
                canonical
            ):
                return canonical
    return raw


def remove_title_color_words(title: object, brand: object = "") -> str:
    """Remove standalone color words from a catalog title without altering its brand."""
    text = str(title or "")
    brand_parts = sorted(
        {part.strip() for part in re.split(r"[/|]", str(brand or "")) if part.strip()},
        key=len,
        reverse=True,
    )
    protected: list[str] = []
    for part in brand_parts:
        marker = f"NNOSBRAND{len(protected)}TOKEN"
        updated = re.sub(re.escape(part), marker, text, flags=re.IGNORECASE)
        if updated != text:
            protected.append(part)
            text = updated
    text = _TITLE_COLOR_EN_RE.sub(" ", text)
    text = _TITLE_COLOR_KO_RE.sub(" ", text)
    for index, part in enumerate(protected):
        text = text.replace(f"NNOSBRAND{index}TOKEN", part)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([,/·])", r"\1", text)
    text = re.sub(r"([,/·])\s*([,/·])", r"\1", text)
    return text.strip(" \t\r\n-/|·")


def normalize_gbt_adult_size(
    value: object,
    gender_target: object = "UNISEX",
    *,
    evidence: Iterable[object] = (),
) -> str | None:
    """Map an adult GB/T height/circumference label to a Korean apparel size.

    Explicit kids labeling takes precedence, but an isolated ``160`` inside a
    GB/T token is never treated as a child size.
    """
    raw = str(value or "")
    context = " ".join((raw, *(str(item or "") for item in evidence)))
    match = _GBT_ADULT_SIZE_RE.search(context)
    if match is None:
        return None
    if _EXPLICIT_KIDS_RE.search(context):
        return None
    height, circumference = int(match.group(1)), int(match.group(2))
    target = str(getattr(gender_target, "value", gender_target) or "").upper()
    if target == "MEN":
        male_sizes = {
            (165, 88): "S(90)",
            (170, 92): "M(95)",
            (175, 96): "L(100)",
            (180, 100): "XL(105)",
        }
        return male_sizes.get((height, circumference))
    ranges = {
        155: ((72, 80, "XS(44)"),),
        160: ((76, 84, "S(55)"),),
        165: ((80, 88, "M(66)"),),
        170: ((84, 92, "L(77)"),),
    }
    for minimum, maximum, label in ranges.get(height, ()):
        if minimum <= circumference <= maximum:
            return label
    return None


def is_luxury_brand(brand: object, custom_brands: Iterable[str] | None = None) -> bool:
    """Match luxury brands on token boundaries, not arbitrary substrings."""

    raw = str(brand or "").strip()
    target = _brand_key(raw)
    if not target:
        return False
    segments = {_brand_key(part) for part in re.split(r"[/()|,]+", raw) if _brand_key(part)}
    words = {
        _brand_key(word) for word in re.findall(r"[0-9A-Za-z]+|[가-힣]+", raw) if _brand_key(word)
    }
    pool = list(custom_brands) if custom_brands is not None else list(DEFAULT_LUXURY_BRANDS)
    for candidate in pool:
        key = _brand_key(candidate)
        if not key:
            continue
        if key == target or key in segments or key in words:
            return True
        minimum = 2 if re.search(r"[가-힣]", key) else 5
        if len(key) >= minimum and key in target:
            return True
    return False


def enforce_audience_guardrail(
    gender_target: object,
    category: object,
    *,
    brand: object = "",
    size: object = "",
    evidence: Iterable[object] = (),
    measurements: Mapping[str, Any] | None = None,
    manual_locked_fields: Iterable[str] = (),
) -> tuple[str, str]:
    """Correct unsupported KIDS classifications while preserving explicit labels."""

    target = str(getattr(gender_target, "value", gender_target) or "MEN").upper().strip()
    category_text = str(category or "").strip()
    if "gender_target" in set(manual_locked_fields):
        return target, heal_corrupted_category(category_text, target)
    evidence_text = " ".join(str(item or "") for item in evidence)
    combined = _KIDS_MASK_RE.sub(
        " ", f"{brand} {category_text} {size} {evidence_text}"
    ).upper()
    gbt_adult = _GBT_ADULT_SIZE_RE.search(combined)
    explicit_kids = bool(_EXPLICIT_KIDS_RE.search(combined))
    explicit_kids |= bool(
        re.search(
            r"\b(?:S|M|L|XL)\s*\(\s*(?:7|8|10|12|14|16|18|20)"
            r"(?:\s*[-~]\s*\d{1,2})?\s*\)|"
            r"(?<!\d)(?:100|110|120|130|140|150|155)\s*CM\b|"
            r"(?<!\d)(?:158\s*[-–~]\s*170|100\s*[-–~]\s*160)\s*CM\b|"
            r"(?<!\d)100\s*호\s*[-~～]\s*160\s*호|"
            r"\b\d{1,2}\s*[-–~]\s*\d{1,2}\s*Y(?:RS?)?\b",
            combined,
            re.I,
        )
    )
    explicit_kids_in_evidence = bool(
        _EXPLICIT_KIDS_RE.search(
            _KIDS_MASK_RE.sub(" ", f"{brand} {size} {evidence_text}").upper()
        )
    )
    explicit_kids_in_evidence |= bool(
        re.search(
            r"\b(?:S|M|L|XL)\s*\(\s*(?:7|8|10|12|14|16|18|20)"
            r"(?:\s*[-~]\s*\d{1,2})?\s*\)|"
            r"(?<!\d)(?:100|110|120|130|140|150|155)\s*CM\b|"
            r"(?<!\d)(?:158\s*[-–~]\s*170|100\s*[-–~]\s*160)\s*CM\b|"
            r"(?<!\d)100\s*호\s*[-~～]\s*160\s*호|"
            r"\b\d{1,2}\s*[-–~]\s*\d{1,2}\s*Y(?:RS?)?\b",
            _KIDS_MASK_RE.sub(" ", f"{brand} {size} {evidence_text}").upper(),
            re.I,
        )
    )
    brand_gender = classify_brand_gender(brand, evidence_text)
    kids_garment = is_kids_only_garment(f"{category_text} {evidence_text}")
    kids_size_strict = is_unambiguous_kids_size(size, evidence_text)
    if (
        explicit_kids_in_evidence
        or brand_gender == "KIDS"
        or kids_garment
        or kids_size_strict
    ):
        return "KIDS", heal_corrupted_category(category_text, "KIDS")

    adult_brand = any(
        term.casefold() in f"{brand} {evidence_text}".casefold() for term in _ADULT_BRANDS
    )
    size_text = str(size or "").strip().upper()
    women_numeric_size = size_text in {"55", "66", "77", "88"}
    adult_size = bool(
        re.fullmatch(r"(?:EU|IT|FR)?\s*(?:44|46|48|50|52|54|56)", size_text)
    )
    adult_size |= gbt_adult is not None and not explicit_kids
    adult_size |= bool(_ADULT_SIZE_RANGE_RE.fullmatch(size_text))
    adult_size |= bool(_ADULT_BODY_SIZE_RANGE_RE.fullmatch(size_text))
    # OCR evidence may carry the only explicit size string.
    adult_size |= bool(_ADULT_SIZE_RANGE_RE.search(combined))
    adult_size |= bool(_ADULT_BODY_SIZE_RANGE_RE.search(combined))
    adult_size |= bool(_ADULT_EU_SIZE_RE.search(combined))
    adult_size |= bool(
        re.fullmatch(r"(?:85|90|95|100|105|110|115|55|66|77|88)", size_text)
    )
    adult_size |= bool(
        re.fullmatch(r"(?:2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|4XL|FREE|\d{2})", size_text)
    )
    adult_size |= bool(
        re.fullmatch(
            r"(?:24|25|26|27|28|29|30|31|32|33|34|35|36|37|38|39|40|41|42|43|44)"
            r"(?:\s*(?:INCH|인치|[\"″]))?",
            size_text,
        )
    )
    adult_body = bool(
        re.search(r"\b(?:16\d|17\d|18\d)\s*CM\b|\b\d{2,3}-\d{2,3}-1[6-9]\d\b", combined)
    )
    adult_body |= bool(_ADULT_MEASUREMENT_RANGE_RE.search(combined))
    measurements = measurements or {}
    adult_measure = False
    for key, threshold in (
        ("shoulder_cm", 41),
        ("chest_cm", 48),
        ("waist_cm", 36),
        ("shoulder", 41),
        ("chest", 48),
        ("waist", 36),
    ):
        try:
            adult_measure |= float(measurements.get(key) or 0) >= threshold
        except (TypeError, ValueError):
            continue
    women_explicit = bool(
        re.search(
            r"\b(?:WOMEN|WOMENS|WOMEN'S|FEMME|DONNA|LADIES|LADY|FEMALE)\b|여성|숙녀",
            combined,
            re.I,
        )
    )
    men_explicit = bool(
        re.search(r"\b(?:MENS|MEN'S|MEN|HOMME|UOMO|MALE|GENTS)\b|남성|신사", combined, re.I)
    )
    unisex_explicit = bool(re.search(r"\bUNISEX\b|남녀공용", combined, re.I))
    women_item = any(term in category_text for term in ("원피스", "스커트", "치마", "블라우스"))
    men_brand = brand_gender == "MEN" or any(
        term in f"{brand} {evidence_text}".casefold()
        for term in ("우영미", "wooyoungmi", "솔리드옴므", "solid homme", "homme", "uomo")
    )
    women_brand = brand_gender == "WOMEN"
    if target != "KIDS":
        if women_explicit:
            return "WOMEN", heal_corrupted_category(category_text, "WOMEN")
        if unisex_explicit:
            return "UNISEX", heal_corrupted_category(category_text, "UNISEX")
        if men_explicit or men_brand:
            return "MEN", heal_corrupted_category(category_text, "MEN")
        if women_numeric_size or women_brand:
            return "WOMEN", heal_corrupted_category(category_text, "WOMEN")
    if target == "KIDS" and (
        adult_brand
        or adult_size
        or adult_body
        or adult_measure
        or women_explicit
        or men_explicit
        or unisex_explicit
        or (women_item and not explicit_kids)
    ):
        if (
            women_explicit
            or women_numeric_size
            or (women_brand and not men_explicit)
            or (women_item and not men_explicit)
        ):
            target = "WOMEN"
        elif unisex_explicit:
            target = "UNISEX"
        elif gbt_adult is not None and not men_explicit:
            target = "UNISEX"
        else:
            target = "MEN"
        if men_brand:
            target = "MEN"
        category_text = _AUDIENCE_PREFIX_RE.sub("", category_text).strip(" >/·-") or "기타"
    elif target not in {"KIDS", "MEN", "WOMEN", "UNISEX"}:
        if women_explicit or women_item:
            target = "WOMEN"
        elif men_explicit or men_brand:
            target = "MEN"
        elif unisex_explicit:
            target = "UNISEX"
        else:
            target = "MEN"
    elif women_item and target in {"MEN", "UNISEX"} and not men_explicit:
        target = "WOMEN"
    return target, category_text


def _is_bottom_category(category: object) -> bool:
    text = str(category or "").casefold()
    return any(term in text for term in _BOTTOM_CATEGORY_TERMS)


def _waist_cm_to_inches(value: str | float) -> str | None:
    try:
        centimeters = float(str(value).replace(",", "."))
    except (TypeError, ValueError):
        return None
    if not 50 <= centimeters <= 130:
        return None
    return str(int(centimeters / 2.54 + 0.5))


def normalize_size(
    value: object,
    *,
    evidence: Iterable[object] = (),
    current: object = "",
    category: object = "",
) -> str:
    """Normalize retail sizes without converting plain bottom labels as waist cm."""

    raw = re.sub(r"\s+", " ", str(value or "").strip())
    evidence = list(evidence)
    bare_raw = raw.strip("[](){} ").casefold()
    if bare_raw.upper() in _INVALID_BARE_SIZE_TOKENS:
        return "Free" if is_size_exempt_category(category) else "확인 필요"
    if is_size_exempt_category(category) and (
        raw.casefold() in _UNKNOWN_SIZE_VALUES or bare_raw in _UNKNOWN_SIZE_VALUES
    ):
        return "Free"
    evidence_text = " ".join(str(item or "") for item in evidence).upper()
    if _is_bottom_category(category) and not re.search(
        r"\d+(?:[.,]\d+)?\s*(?:INCH|인치|[\"″])", raw, re.IGNORECASE
    ):
        waist_match = _WAIST_LABEL_RE.search(raw)
        if waist_match:
            converted = _waist_cm_to_inches(waist_match.group(1))
            if converted:
                return converted
        cm_match = re.fullmatch(
            r"(?:SIZE\s*[:：]?\s*)?(\d{2,3}(?:[.,]\d+)?)\s*(?:CM|센티미터)",
            raw,
            re.IGNORECASE,
        )
        if cm_match:
            converted = _waist_cm_to_inches(cm_match.group(1))
            if converted:
                return converted
        plain_numeric = re.fullmatch(
            r"(?:SIZE\s*[:：]?\s*)?(\d{2,3})", raw, re.IGNORECASE
        )
        evidence_waist = _WAIST_LABEL_RE.search(evidence_text)
        inferred_body_size = next(
            (
                int((int(match.group(1)) + 2.5) // 5 * 5)
                for text in [raw, *[str(item or "") for item in evidence]]
                if (match := _THREE_PART_BODY_SIZE_RE.search(text))
            ),
            None,
        )
        explicit_cm_in_evidence = None
        if plain_numeric is not None:
            explicit_cm_in_evidence = re.search(
                rf"(?<!\d){int(plain_numeric.group(1))}(?:[.,]0+)?\s*(?:CM|센티미터)",
                evidence_text,
            )
        if plain_numeric:
            number = int(plain_numeric.group(1))
            if evidence_waist and number == int(
                float(evidence_waist.group(1).replace(",", "."))
            ):
                converted = _waist_cm_to_inches(evidence_waist.group(1))
                if converted:
                    return converted
            elif (
                inferred_body_size is None
                and explicit_cm_in_evidence
                and 50 <= number <= 130
            ):
                converted = _waist_cm_to_inches(number)
                if converted:
                    return converted
        elif evidence_waist and raw.casefold() in {
            "",
            "확인 필요",
            "미확인",
            "unknown",
        }:
            converted = _waist_cm_to_inches(evidence_waist.group(1))
            if converted:
                return converted
    # Body measurements (bust-waist-height) are not retail sizes. Prefer an
    # explicitly labelled size anywhere on the labels, regardless of order.
    body = r"(?<!\d)\d{2,3}\s*[-–]\s*(?:\d{2,3}\s*[-–]\s*)?1[4-9]\d(?!\d)"
    body_texts = [
        text for text in [raw, *[str(item or "") for item in evidence]] if re.search(body, text)
    ]
    if body_texts:
        candidates = re.sub(body, " ", raw.upper() + " " + evidence_text)
        explicit = re.search(
            r"(?:SIZE|사이즈|호칭)\s*[:：]?\s*"
            r"(2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|\d{1,3})(?![A-Z0-9-])",
            candidates,
        )
        standalone = re.fullmatch(
            r"\s*(2XS|XXS|XS|S|M|L|XL|XXL|2XL|3XL|44|55|66|77|88|90|95|100|105|110)\s*",
            re.sub(body, "", raw.upper()).strip(" /(),"),
        )
        body_match = explicit or standalone
        if body_match is not None:
            return body_match.group(1)
        for item in evidence:
            for line in str(item or "").splitlines():
                match = re.fullmatch(
                    r"\s*(XXS|XS|S|M|L|XL|2XL|3XL|44|55|66|77|88|90|95|100|105|110)\s*",
                    line.upper(),
                )
                if match:
                    return match.group(1)
        for body_text in body_texts:
            body_size = _THREE_PART_BODY_SIZE_RE.search(body_text)
            if body_size:
                circumference = int(body_size.group(1))
                if 60 <= circumference <= 130:
                    return str(int((circumference + 2.5) // 5 * 5))
        return "확인 필요"
    if not raw or raw.casefold() in {
        "free",
        "f",
        "프리",
        "프리사이즈",
        "free size",
        "freesize",
        "one size",
        "onesize",
        "무관",
        "unknown",
        "none",
    }:
        return "Free"
    upper = raw.upper().replace("２", "2")
    alpha = re.search(
        r"(?<![A-Z0-9])(3XL|XXXL|2XL|XXL|XL|L|M|S|XS|XXS)(?![A-Z0-9])",
        upper,
    )
    if alpha:
        token = alpha.group(1)
        return "2XL" if token == "2XL" else token
    numeric = re.fullmatch(
        r"(?:SIZE\s*[:：]?\s*)?(\d{1,3})(?:\s*(?:INCH|인치|[\"″]))?", upper
    )
    if numeric:
        numeric_text = numeric.group(1)
        if numeric_text == "2" and re.search(r"\bI\s*AM\s*I\s*2\b", evidence_text):
            independent_size = re.search(
                r"(?:SIZE|사이즈)\s*[:：]?\s*2(?:\D|$)", evidence_text
            )
            if independent_size is None:
                return "Free"
        return numeric_text
    return raw


def enforce_size_measurement_evidence(data: Mapping[str, Any]) -> dict[str, Any]:
    """Fail closed when AI size/measurement provenance is missing or untrusted."""
    guarded = dict(data)
    size_sources = {"neck_tag", "care_tag", "garment_print", "none"}
    measurement_sources = {"tape_measure", "printed_size_chart", "none"}

    size_source = guarded.get("size_source")
    if not isinstance(size_source, str) or size_source not in size_sources:
        size_source = "none"
    raw_size_token = str(guarded.get("size") or "").strip().strip("[](){} ").upper()
    if raw_size_token in _INVALID_BARE_SIZE_TOKENS:
        size_source = "none"
    guarded["size_source"] = size_source
    if size_source == "none":
        guarded["size"] = "확인 필요"

    measurement_source = guarded.get("measurement_source")
    if (
        not isinstance(measurement_source, str)
        or measurement_source not in measurement_sources
    ):
        measurement_source = "none"
    guarded["measurement_source"] = measurement_source
    if measurement_source == "none":
        guarded["measurements"] = None
        for field in ("item_comment", "description"):
            text = guarded.get(field)
            if isinstance(text, str):
                guarded[field] = re.sub(
                    r"(?im)^\s*[•*-]?\s*Measurements?\s*:\s*.*(?:\r?\n|$)",
                    "",
                    text,
                )
    return guarded


DEFAULT_LUXURY_BRANDS: tuple[str, ...] = (
    "버버리",
    "BURBERRY",
    "구찌",
    "GUCCI",
    "프라다",
    "PRADA",
    "루이비통",
    "LOUIS VUITTON",
    "샤넬",
    "CHANEL",
    "몽클레르",
    "몽클레어",
    "MONCLER",
    "스톤아일랜드",
    "STONE ISLAND",
    "톰브라운",
    "THOM BROWNE",
    "발렌시아가",
    "BALENCIAGA",
    "입생로랑",
    "생로랑",
    "SAINT LAURENT",
    "YSL",
    "페라가모",
    "FERRAGAMO",
    "SALVATORE FERRAGAMO",
    "아르마니",
    "조르지오아르마니",
    "엠포리오아르마니",
    "ARMANI",
    "GIORGIO ARMANI",
    "EMPORIO ARMANI",
    "디올",
    "크리스찬디올",
    "DIOR",
    "CHRISTIAN DIOR",
    "에르메스",
    "HERMES",
    "펜디",
    "FENDI",
    "보테가베네타",
    "BOTTEGA VENETA",
    "셀린느",
    "CELINE",
    "로에베",
    "LOEWE",
    "지방시",
    "GIVENCHY",
    "발렌티노",
    "VALENTINO",
    "메종마르지엘라",
    "마르지엘라",
    "MAISON MARGIELA",
    "아크네스튜디오",
    "ACNE STUDIOS",
)


__all__ = [
    "DEFAULT_LUXURY_BRANDS",
    "canonical_brand",
    "enforce_size_measurement_evidence",
    "enforce_audience_guardrail",
    "is_size_exempt_category",
    "_waist_cm_to_inches",
    "fold_latin_diacritics",
    "is_luxury_brand",
    "normalize_size",
    "normalize_gbt_adult_size",
    "normalize_exact_match_title",
    "normalize_product_title",
    "preserve_printed_size",
    "remove_title_color_words",
]

"""Unified gender classification taxonomy and category healing (Layer 0).

Single source of truth shared across:
- ``nnos.domain.normalization.enforce_audience_guardrail``
- ``nnos.domain.metadata_repair.infer_sku_metadata``
- ``nnos.intelligence.openrouter_client`` (post-parse & prompt alignment)
- ``nnos.gpu.label_ocr`` (OCR audience resolution)
- ``nnos.services.analysis_service`` & ``nnos.services.bunjang_service``
"""

from __future__ import annotations

import re

# Fiber / styling phrases that look like kids words but belong to adult garments.
NON_KIDS_PHRASE_MASK_RE = re.compile(
    r"\b(?:KID\s*(?:MOHAIR|SKIN|LEATHER)|BABY\s*(?:ALPACA|CASHMERE|LAMBSWOOL|G)|"
    r"BOYFRIEND|GIRLFRIEND|BABY[- ]?G)\b|"
    r"키드\s*(?:모헤어|스킨)|베이비\s*(?:알파카|캐시미어|지)|보이프렌드",
    re.IGNORECASE,
)

# Dedicated kids / baby / junior brands (Korean + Global).
KIDS_ONLY_BRANDS: tuple[str, ...] = (
    # Korean & domestic baby/kids
    "베베드피노",
    "베베 드 피노",
    "bebe de pino",
    "bebedepino",
    "블루독",
    "블루독베이비",
    "bluedog",
    "밍크뮤",
    "minkmui",
    "압소바",
    "absorba",
    "에뜨와",
    "ettoi",
    "알로봇",
    "rlobot",
    "r.robot",
    "알로앤루",
    "allo&lugh",
    "모이몰른",
    "moimoln",
    "아가방",
    "agabang",
    "컬리수",
    "curlysue",
    "오즈키즈",
    "ozkiz",
    "로아앤제인",
    "roa&jane",
    "베네베네",
    "benebene",
    "리틀그라운드",
    "little ground",
    "프렌치캣",
    "frenchcat",
    "삠뽀요",
    "베베쥬",
    "밀크마일",
    "래핑차일드",
    "laughing child",
    "클랜씨",
    "clanc",
    "젤리멜로",
    "jellymallow",
    "로토토베베",
    "플레이키즈프로",
    "playkids pro",
    "리틀스텔라",
    "아이스비스킷",
    "icebiscuit",
    "탑텐키즈",
    "topten kids",
    "top ten kids",
    "아디다스키즈",
    "아디다스 키즈",
    "adidas kids",
    "나이키키즈",
    "나이키 키즈",
    "nike kids",
    "노스페이스키즈",
    "노스페이스 키즈",
    "the north face kids",
    "뉴발란스키즈",
    "뉴발란스 키즈",
    "new balance kids",
    "닥스키즈",
    "닥스 키즈",
    "daks kids",
    "빈폴키즈",
    "빈폴 키즈",
    "beanpole kids",
    "헤지스키즈",
    "헤지스 키즈",
    "hazzys kids",
    "폴로키즈",
    "랄프로렌키즈",
    "ralph lauren kids",
    "polo kids",
    "타미힐피거키즈",
    "타미키즈",
    "tommy hilfiger kids",
    "버버리키즈",
    "burberry kids",
    "몽클레르키즈",
    "moncler kids",
    "moncler enfant",
    "구찌키즈",
    "gucci kids",
    "펜디키즈",
    "fendi kids",
    "디올키즈",
    "baby dior",
    "스톤아일랜드주니어",
    "stone island junior",
    "스텔라맥카트니키즈",
    "stella mccartney kids",
    "네파키즈",
    "블랙야크키즈",
    "내셔널지오그래픽키즈",
    "디스커버리키즈",
    "mlb키즈",
    "mlb kids",
    "자라키즈",
    "zara kids",
    "zara baby",
    "h&m kids",
    "h&m baby",
    "유니클로키즈",
    "무신사스탠다드키즈",
    "아이더키즈",
    "k2키즈",
    "휠라키즈",
    "fila kids",
    "엄브로키즈",
    "umbro kids",
    "데상트키즈",
    "스노우피크키즈",
    "파타고니아키즈",
    "캉골키즈",
    "지프키즈",
    "게스키즈",
    "guess kids",
    "베네통키즈",
    "리바이스키즈",
    "levi's kids",
    "마리떼키즈",
    "코닥키즈",
    "커버낫키즈",
    # Global baby/kids
    "bonpoint",
    "봉쁘앙",
    "jacadi",
    "자카디",
    "petit bateau",
    "쁘띠바또",
    "bobo choses",
    "보보쇼즈",
    "mini rodini",
    "미니로디니",
    "tiny cottons",
    "tinycottons",
    "타이니코튼",
    "the animals observatory",
    "miki house",
    "mikihouse",
    "미키하우스",
    "carter's",
    "carters",
    "카터스",
    "oshkosh",
    "오시코시",
    "gap kids",
    "gapkids",
    "baby gap",
    "babygap",
    "갭키즈",
    "베이비갭",
    "catimini",
    "까띠미니",
    "tartine et chocolat",
    "타르틴쇼콜라",
    "konges slojd",
    "콩제슬레드",
    "wolf & rita",
    "marlmarl",
    "마를마를",
    "familiar",
    "petit main",
    "cat & jack",
    "janie and jack",
    "gymboree",
    "mothercare",
    "next baby",
)

# Structural kids sub-brand suffix/token inside a brand string.
_KIDS_BRAND_TOKEN_RE = re.compile(
    r"(?:키즈|베이비|주니어|유아|아동|베베(?![가-힣])|"
    r"(?<![A-Z])(?:KIDS?|BABY|JUNIOR|ENFANT|BEBE|TODDLER|INFANT)(?![A-Z]))",
    re.IGNORECASE,
)

# Garment types that are exclusively baby/kids clothing regardless of numeric size.
KIDS_ONLY_GARMENTS: tuple[str, ...] = (
    "바디수트",
    "보디수트",
    "우주복",
    "롬퍼",
    "배냇저고리",
    "턱받이",
    "보행기화",
    "걸음마신발",
    "아동상하복",
    "유아상하복",
    "신생아",
    "백일복",
    "돌복",
    "등원룩",
    "어린이집",
    "onesie",
    "romper",
)

# Dedicated women-only brands (checked AFTER kids & men sub-lines like SYSTEM HOMME).
WOMEN_ONLY_BRANDS: tuple[str, ...] = (
    "쉬즈미스",
    "she's miss",
    "미쏘",
    "mixxo",
    "mix xo",
    "ab.f.z",
    "럭키슈에뜨",
    "lucky chouette",
    "마인",
    "지컷",
    "g-cut",
    "온앤온",
    "on&on",
    "리스트",
    "올리브데올리브",
    "olive des olive",
    "쥬시쥬디",
    "jucy judy",
    "스튜디오톰보이",
    "스튜디오 톰보이",
    "studio tomboy",
    "톰보이",
    "써스데이아일랜드",
    "써스데이 아일랜드",
    "thursday island",
    "듀엘",
    "dewl",
    "로엠",
    "roem",
    "막스마라",
    "maxmara",
    "max mara",
    "마쥬",
    "maje",
    "모조에스핀",
    "mojo.s.phine",
    "미샤",
    "michaa",
    "잇미샤",
    "it michaa",
    "지고트",
    "jj지고트",
    "jigott",
    "보브",
    "vov",
    "샤틴",
    "satin",
    "에고이스트",
    "egoist",
    "케네스레이디",
    "kenneth lady",
    "오즈세컨",
    "o'2nd",
    "구호",
    "kuho",
    "르베이지",
    "lebeige",
    "나이스클랍",
    "nice claup",
    "주크",
    "zooc",
    "아이잗바바",
    "izzat baba",
    "더아이잗",
    "르샵",
    "leshop",
    "자라우먼",
    "자라 우먼",
    "zara woman",
    "whaleco",
)

# Dedicated men-only brands (checked BEFORE women brands so SYSTEM HOMME -> MEN).
MEN_ONLY_BRANDS: tuple[str, ...] = (
    "우영미",
    "wooyoungmi",
    "솔리드옴므",
    "solid homme",
    "시스템옴므",
    "system homme",
    "타임옴므",
    "time homme",
    "지이크파렌하이트",
    "지이크",
    "sieg",
    "지오지아",
    "ziozia",
    "앤드지",
    "andz",
    "커스텀멜로우",
    "customellow",
    "티아이포맨",
    "t.i for men",
    "갤럭시",
    "로가디스",
    "rogatis",
    "캠브리지멤버스",
    "마에스트로",
    "바쏘옴므",
    "basso homme",
    "킨록",
    "코모도",
    "comodo",
    "송지오옴므",
    "디올옴므",
    "dior homme",
    "산드로옴므",
    "sandro homme",
    "준지",
    "juun.j",
    "homme",
    "uomo",
)

# Unambiguous kids sizes: 60~170호, baby months, toddler T, youth Y/세, or baby 60/65/70/75/80.
EXPLICIT_KIDS_SIZE_RE = re.compile(
    r"(?<!\d)(?:60|65|70|75|80|85|90|95|100|110|120|130|140|150|160|170)\s*호(?![가-힣])|"
    r"(?<![A-Z0-9])(?:3|6|9|12|18|24|36)\s*M(?![A-Z0-9])|"
    r"(?<![A-Z0-9])[2-7]\s*T(?![A-Z0-9])|"
    r"(?<![A-Z0-9])\d{1,2}\s*[-~–]\s*\d{1,2}\s*Y(?:RS?)?(?![A-Z0-9])|"
    r"(?<![A-Z0-9])(?:[1-9]|1[0-6])\s*(?:세|개월|YRS?|YEARS?|MOS?|MONTHS?)(?![A-Z0-9가-힣])",
    re.IGNORECASE,
)

# Standalone numeric baby sizes (60~80) are never adult clothing sizes in Korea.
BABY_ONLY_NUMERIC_SIZES: frozenset[str] = frozenset({"60", "65", "70", "75", "80"})

# Corrupted category fragments produced when an older regex sliced "아동의류" -> "의류",
# "아동복" -> "복", "유아동복" -> "동복".
_CORRUPTED_CATEGORY_PREFIX_RE = re.compile(
    r"^(?:의류|동복|복)(?:[\s>/·-]+|$)",
)


def _brand_matches(brand_text: str, candidates: tuple[str, ...]) -> bool:
    if not brand_text:
        return False
    lowered = brand_text.casefold()
    compact = re.sub(r"[\s._-]+", "", lowered)
    for token in candidates:
        t_low = token.casefold()
        if len(t_low) <= 4 and t_low.isascii() and t_low.isalnum():
            if re.search(rf"(?<![a-z0-9]){re.escape(t_low)}(?![a-z0-9])", lowered):
                return True
            continue
        if t_low in lowered:
            return True
        t_compact = re.sub(r"[\s._-]+", "", t_low)
        if len(t_compact) >= 4 and t_compact in compact:
            return True
    return False


def classify_brand_gender(brand: object, context: object = "") -> str | None:
    """Return ``KIDS``, ``MEN``, ``WOMEN``, or ``None`` for a known single-audience brand."""
    raw_brand = NON_KIDS_PHRASE_MASK_RE.sub(" ", str(brand or "")).strip()
    raw_context = NON_KIDS_PHRASE_MASK_RE.sub(" ", str(context or "")).strip()
    combined = f"{raw_brand} {raw_context}".strip()
    if not combined:
        return None

    # 1. Kids brands & kids sub-lines ALWAYS win first (e.g., BEBE DE PINO, DAKS KIDS).
    if _brand_matches(combined, KIDS_ONLY_BRANDS):
        return "KIDS"
    if raw_brand and _KIDS_BRAND_TOKEN_RE.search(raw_brand):
        return "KIDS"

    # 2. Men-only brands / HOMME / UOMO sub-lines BEFORE women brands
    #    (so SYSTEM HOMME / TIME HOMME / SANDRO HOMME classify as MEN, not WOMEN).
    if _brand_matches(combined, MEN_ONLY_BRANDS):
        return "MEN"

    # 3. Women-only brands.
    if _brand_matches(combined, WOMEN_ONLY_BRANDS):
        return "WOMEN"

    # Handle bare SYSTEM / TIME only when brand itself matches and no HOMME is present.
    brand_compact = re.sub(r"[\s._-]+", "", raw_brand.casefold())
    if brand_compact in {"시스템", "system", "타임", "time"}:
        return "WOMEN"

    return None


def is_kids_only_garment(text: object) -> bool:
    """Return True if the text names an exclusively baby/kids garment type."""
    cleaned = NON_KIDS_PHRASE_MASK_RE.sub(" ", str(text or "")).casefold()
    return any(term in cleaned for term in KIDS_ONLY_GARMENTS)


def is_unambiguous_kids_size(size: object, evidence: object = "") -> bool:
    """Return True if size/evidence contains an unmistakable baby/kids size marker."""
    size_text = str(size or "").strip()
    if size_text in BABY_ONLY_NUMERIC_SIZES:
        return True
    combined = NON_KIDS_PHRASE_MASK_RE.sub(" ", f"{size_text} {evidence or ''}")
    return bool(EXPLICIT_KIDS_SIZE_RE.search(combined))


def heal_corrupted_category(category: object, gender_target: object = "") -> str:
    """Repair sliced category prefixes such as ``의류 상의 티셔츠``, ``동복 ...``, ``복/...``."""
    text = str(category or "").strip()
    if not text:
        return text
    match = _CORRUPTED_CATEGORY_PREFIX_RE.match(text)
    if match is None:
        return text
    rest = text[match.end() :].strip(" >/·-")
    target = str(getattr(gender_target, "value", gender_target) or "").upper().strip()
    if not rest:
        return "아동의류" if target == "KIDS" else "기타"
    if target == "KIDS":
        return f"아동의류 > {rest}" if ">" in text or "/" in text else f"아동의류 {rest}"
    return rest


__all__ = [
    "BABY_ONLY_NUMERIC_SIZES",
    "EXPLICIT_KIDS_SIZE_RE",
    "KIDS_ONLY_BRANDS",
    "KIDS_ONLY_GARMENTS",
    "MEN_ONLY_BRANDS",
    "NON_KIDS_PHRASE_MASK_RE",
    "WOMEN_ONLY_BRANDS",
    "classify_brand_gender",
    "heal_corrupted_category",
    "is_kids_only_garment",
    "is_unambiguous_kids_size",
]

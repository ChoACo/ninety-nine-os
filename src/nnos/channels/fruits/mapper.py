"""Pure mapping of Ninety-Nine OS SKU data to FruitsFamily form values."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from nnos.domain.entities import Sku
from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import canonical_brand, remove_title_color_words

FRUITS_COLORS: dict[int, str] = {
    1: "블랙",
    2: "화이트",
    3: "베이지",
    4: "브라운",
    5: "레드",
    6: "핑크",
    7: "그레이",
    8: "그린",
    9: "블루",
    10: "네이비",
    11: "옐로우",
    12: "퍼플",
    13: "오렌지",
    14: "카키",
    15: "민트",
    16: "라벤더",
    17: "와인",
    18: "스카이 블루",
    19: "아이보리",
    20: "차콜",
    21: "골드",
    22: "실버",
}

_COLOR_ALIASES: dict[int, tuple[str, ...]] = {
    1: ("black", "검정", "검은색", "흑청", "오프블랙"),
    2: ("white", "흰색", "오프화이트", "백색"),
    3: ("beige", "크림", "cream", "오트밀", "샌드베이지", "에크루"),
    4: ("brown", "카멜", "모카", "코코아", "밤색"),
    5: ("red", "빨강"),
    6: ("pink",),
    7: ("gray", "grey", "회색", "멜란지", "애쉬그레이", "라이트그레이"),
    8: ("green", "초록", "포레스트", "세이지", "딥그린"),
    9: ("blue", "파랑", "중청", "진청", "코발트", "로얄블루"),
    10: ("navy", "남색", "인디고", "곤색", "다크네이비", "미드나잇"),
    11: ("yellow", "노랑", "머스타드", "버터", "레몬"),
    12: ("purple", "보라"),
    13: ("orange", "주황", "코랄", "살몬", "테라코타", "피치"),
    14: ("khaki", "올리브", "국방색", "아미그린"),
    15: ("mint", "청록", "터쿼이즈", "아쿠아", "틸"),
    16: ("lavender", "연보라", "라일락"),
    17: ("wine", "버건디", "마룬", "자주", "보르도"),
    18: ("sky blue", "스카이블루", "소라", "하늘색", "라이트블루", "연청"),
    19: ("ivory", "미색", "내추럴"),
    20: ("charcoal", "차콜그레이", "다크그레이", "먹색", "진회색"),
    21: ("gold",),
    22: ("silver",),
}

_CATEGORY_RULES: tuple[tuple[tuple[str, ...], str, str | None], ...] = (
    (("패딩", "다운"), "아우터", "패딩"),
    (("코트",), "아우터", "코트"),
    (("후드집업", "후드 집업"), "아우터", "후드집업"),
    (("청자켓", "데님자켓", "트러커"), "아우터", "데님자켓"),
    (("가죽자켓", "레더자켓", "라이더자켓", "무스탕"), "아우터", "가죽자켓"),
    (("블레이저", "테일러드"), "아우터", "블레이저"),
    (("플리스", "후리스", "보아", "셰르파", "쉐르파"), "아우터", "플리스"),
    (("블루종", "봄버", "항공점퍼", "스타디움"), "아우터", "봄버/블루종"),
    (("조끼", "베스트"), "아우터", "베스트"),
    (("셋업", "수트", "정장"), "아우터", "셋업"),
    (("져지", "트랙탑"), "아우터", "져지 "),
    (("자켓", "재킷", "점퍼", "바람막이", "아우터"), "아우터", None),
    (("후드",), "상의", "후드티"),
    (("맨투맨", "스웨트셔츠"), "상의", "맨투맨"),
    (("니트", "스웨터"), "상의", "니트"),
    (("블라우스",), "상의", "블라우스"),
    (("셔츠", "남방"), "상의", "셔츠"),
    (("가디건",), "상의", "가디건"),
    (("슬리브리스", "민소매", "나시"), "상의", "슬리브리스"),
    (("긴팔", "롱슬리브"), "상의", "긴팔 티셔츠"),
    (("반팔", "티셔츠", "상의", "티"), "상의", "반팔 티셔츠"),
    (("점프수트", "오버롤"), "하의", "점프수트"),
    (("레깅스",), "하의", "레깅스"),
    (("데님팬츠", "청바지", "데님"), "하의", "데님팬츠"),
    (("면바지", "코튼", "치노"), "하의", "코튼팬츠"),
    (("카고",), "하의", "카고팬츠"),
    (("스웨트팬츠", "스웻팬츠"), "하의", "스웨트팬츠"),
    (("트레이닝", "트랙팬츠"), "하의", "트랙팬츠"),
    (("조거",), "하의", "조거팬츠"),
    (("슬랙스",), "하의", "슬랙스"),
    (("반바지", "쇼츠"), "하의", "반바지"),
    (("롱원피스", "롱 원피스", "맥시원피스"), "원피스", "롱 원피스"),
    (("미니원피스", "미니 원피스"), "원피스", "미니 원피스"),
    (("원피스", "드레스"), "원피스", "미디 원피스"),
    (("롱스커트", "롱 스커트"), "치마", "롱 스커트"),
    (("미니스커트", "미니 스커트"), "치마", "미니 스커트"),
    (("스커트", "치마"), "치마", "미디 스커트"),
    (("백팩",), "가방", "백팩"),
    (("크로스백",), "가방", "크로스백"),
    (("숄더백",), "가방", "숄더백"),
    (("토트백", "에코백"), "가방", "토트백"),
    (("클러치",), "가방", "클러치"),
    (("가방",), "가방", None),
    (("모자", "볼캡", "야구모자", "스냅백", "캡"), "모자", "캡"),
    (("비니",), "모자", "비니"),
    (("버킷햇", "벙거지", "버킷"), "모자", "버킷"),
    (("머플러", "목도리", "장갑", "스카프"), "액세서리", "머플러/장갑/스카프"),
    (("벨트", "밸트"), "액세서리", "벨트"),
    (("지갑",), "액세서리", "지갑"),
    (("선글라스",), "액세서리", "선글라스"),
    (("안경",), "액세서리", "안경"),
    (("양말",), "액세서리", "양말"),
    (("넥타이",), "액세서리", "기타(액세서리)"),
    (("키링",), "액세서리", "키링"),
    (("액세서리", "악세사리", "잡화"), "액세서리", None),
    (("신발", "스니커", "운동화"), "신발", "스니커즈"),
    (("부츠", "워커"), "신발", "부츠"),
    (("플랫", "단화"), "신발", "플랫 슈즈"),
    (("힐", "펌프스"), "신발", "힐/펌프스"),
    (("구두", "로퍼"), "신발", "구두/로퍼"),
    (("샌들", "슬리퍼"), "신발", "샌들/슬리퍼"),
    (("목걸이",), "주얼리", "목걸이"),
    (("반지",), "주얼리", "반지"),
    (("팔찌",), "주얼리", "팔찌"),
    (("귀걸이", "피어싱"), "주얼리", "귀걸이"),
    (("시계",), "주얼리", "시계"),
    (("주얼리", "쥬얼리"), "주얼리", None),
    (("향수",), "향수", "향수"),
    (("라이프", "가구", "카메라", "책", "소품"), "라이프", None),
    (("굿즈", "피규어"), "굿즈", None),
)

_MEASUREMENT_ALIASES: dict[str, tuple[str, ...]] = {
    "shoulder": ("shoulder", "shoulder_cm", "shoulder_width", "어깨", "어깨너비"),
    "chest": ("chest", "chest_cm", "chest_width", "가슴", "가슴단면"),
    "sleeve": ("sleeve", "sleeve_cm", "sleeve_length", "소매", "소매길이"),
    "length": ("length", "length_cm", "총장", "기장"),
    "waist": ("waist", "waist_cm", "허리", "허리단면"),
    "hip": ("hip", "hips", "엉덩이", "엉덩이단면"),
    "thigh": ("thigh", "허벅지", "허벅지단면"),
    "rise": ("rise", "밑위"),
    "hem": ("hem", "밑단", "밑단단면"),
}


def _text(value: object) -> str:
    if isinstance(value, str):
        return value.strip()
    return str(value).strip() if value is not None else ""


def _gender(sku: Sku, text: str) -> tuple[str, list[str]]:
    target = sku.gender_target
    if target == GenderTarget.KIDS or str(target).upper() in {"KIDS", "GENDERTARGET.KIDS"}:
        return "", ["후루츠패밀리 폼에 아동 성별 옵션이 없어 등록을 차단했습니다."]
    if target == GenderTarget.WOMEN or str(target).upper() in {"WOMEN", "GENDERTARGET.WOMEN"}:
        return "여성", []
    if target in {GenderTarget.MEN, GenderTarget.UNISEX}:
        if target == GenderTarget.UNISEX and any(
            term in text.casefold() for term in ("원피스", "스커트", "치마", "블라우스")
        ):
            return "여성", []
        return "남성", []
    return "", ["성별을 후루츠패밀리 옵션으로 확정할 수 없습니다."]


def _category(sku: Sku, search_text: str, gender: str) -> tuple[str, str, list[str]]:
    primary = _text(sku.category)
    combined = " ".join((primary, search_text)).casefold()
    categories = (
        "아우터",
        "상의",
        "하의",
        "원피스",
        "치마",
        "가방",
        "모자",
        "액세서리",
        "주얼리",
        "신발",
        "향수",
        "라이프",
        "굿즈",
    )
    locked_category = next(
        (category for category in categories if category in primary),
        None,
    )
    selected: tuple[str, str | None] | None = None
    for terms, category, subcategory in _CATEGORY_RULES:
        if locked_category is not None and category != locked_category:
            continue
        if any(term.casefold() in combined for term in terms):
            selected = category, subcategory
            break
    if selected is None and locked_category is not None:
        selected = locked_category, None
    if selected is None:
        return "", "", ["카테고리를 후루츠패밀리 옵션으로 확정할 수 없습니다."]

    category, subcategory = selected
    if gender == "여성" and category == "상의" and subcategory == "반팔 티셔츠":
        # The dynamic catalog has the same top-level clothing options for both genders.
        pass
    if subcategory is None:
        defaults = {
            "아우터": "기타(아우터)",
            "상의": "기타(상의)",
            "하의": "기타(하의)",
            "신발": "기타(신발)",
            "가방": "기타(가방)",
            "모자": "기타(모자)",
            "액세서리": "기타(액세서리)",
            "주얼리": "기타(주얼리)",
            "라이프": "기타(라이프)",
            "굿즈": "기타(굿즈)",
        }
        subcategory = defaults.get(category, category)
    return category, subcategory, []


def _size(value: object, *, category: str, gender: str) -> tuple[str, list[str]]:
    raw = re.sub(r"\s+", " ", _text(value)).upper()
    aliases = {
        "FREE": "OS", "F": "OS", "프리": "OS", "프리사이즈": "OS",
        "ONE SIZE": "OS", "ONESIZE": "OS", "2XS": "XXS", "2XL": "XXL",
        "XXXL": "3XL", "XXXXL": "4XL",
    }
    normalized = aliases.get(raw, raw)
    valid = {"OS", "1", "2", "3", "4", "5", "XXS", "XS", "S", "M", "L", "XL", "XXL", "3XL", "4XL"}
    if normalized in valid:
        return normalized, []

    number_match = re.search(r"(?<!\d)(\d{2,3})(?!\d)", raw)
    if number_match:
        number = int(number_match.group(1))
        is_bottom = any(term in category for term in ("하의", "치마", "팬츠", "바지", "스커트"))
        is_women = gender == "여성" or any(
            term in category for term in ("원피스", "치마", "스커트", "블라우스")
        )
        # Explicit EU/IT/FR sizes, and the common 44–56 European size run.
        if re.search(r"\b(?:EU|IT|FR)\s*\d{2}\b", raw) or (not is_bottom and 44 <= number <= 56):
            eu = {44: "XS", 46: "S", 48: "M", 50: "L", 52: "XL", 54: "XXL", 56: "3XL"}
            if number in eu:
                return eu[number], []
        if is_bottom and re.search(r"(?:INCH|인치|[\"″])", raw):
            inch_map = (
                {(23, 24): "XS", (25, 26): "S", (27, 28): "M", (29, 30): "L", (31, 32): "XL"}
                if is_women
                else {
                    (27, 28): "S",
                    (29, 30): "M",
                    (31, 32): "L",
                    (33, 34): "XL",
                    (35, 36): "XXL",
                    (37, 38): "3XL",
                }
            )
            for (lower, upper), mapped in inch_map.items():
                if lower <= number <= upper:
                    return mapped, []
        if is_women and number in {44, 55, 66, 77, 88}:
            return {44: "XS", 55: "S", 66: "M", 77: "L", 88: "XL"}[number], []
        korean = {
            80: "XS",
            85: "S",
            90: "S",
            95: "M",
            100: "L",
            105: "XL",
            110: "XXL",
            115: "3XL",
            120: "4XL",
        }
        if number in korean:
            return korean[number], []
    accessory = any(
        term in category
        for term in ("가방", "모자", "액세서리", "주얼리", "향수", "라이프", "굿즈")
    )
    if accessory and raw in {"", "기타", "확인 필요", "미확인", "미상"}:
        return "OS", []
    return "", [f"사이즈({raw or '미입력'})를 폼 옵션으로 확정할 수 없습니다."]


def _condition(value: object) -> tuple[str, list[str]]:
    raw = _text(value)
    values = {
        "새상품": "새상품", "미사용": "새상품", "사용감 없음": "아주 좋은 상태",
        "거의 새것": "아주 좋은 상태", "사용감 적음": "약간의 사용감",
        "중고": "약간의 사용감", "사용감 많음": "사용감 있음",
        "사용감 있음": "사용감 있음", "아주 좋은 상태": "아주 좋은 상태",
        "약간의 사용감": "약간의 사용감",
    }
    result = values.get(raw)
    return (result, []) if result else ("", ["상품 상태를 폼 옵션으로 확정할 수 없습니다."])


def _color_id(sku: Sku, sources: Sequence[str]) -> tuple[int | None, list[str]]:
    aliases = [
        (alias.casefold(), color_id)
        for color_id, label in FRUITS_COLORS.items()
        for alias in (label, *_COLOR_ALIASES[color_id])
    ]
    masks = [term for term in (_text(sku.brand), "블루종", "그린택", "레드탭", "청바지") if term]
    for source in sources:
        masked = source.casefold()
        for term in sorted(masks, key=len, reverse=True):
            masked = masked.replace(term.casefold(), " " * len(term))
        for alias, color_id in sorted(aliases, key=lambda item: len(item[0]), reverse=True):
            if alias and alias in masked:
                return color_id, []
    return None, ["색상을 폼의 1~22 옵션으로 확정할 수 없습니다."]


def _brand_candidates(value: object) -> tuple[list[str], str]:
    raw = _text(value)
    if not raw:
        return [], ""
    canonical = canonical_brand(raw)
    parts = [part.strip() for part in canonical.split("/") if part.strip()]
    english = next((part for part in parts if re.search(r"[A-Za-z]", part)), "")
    candidates = list(dict.fromkeys([english, *parts, canonical, raw]))
    return [candidate for candidate in candidates if candidate], english or canonical


def _measurements(values: Mapping[str, Any]) -> dict[str, Any]:
    aliases = {
        alias.casefold(): key
        for key, names in _MEASUREMENT_ALIASES.items()
        for alias in names
    }
    result: dict[str, Any] = {}
    for key, value in values.items():
        if value is None or str(value).strip() == "":
            continue
        result[aliases.get(str(key).strip().casefold(), str(key).strip())] = value
    return result


def map_sku_to_fruits(
    sku: Sku,
    *,
    photos: Sequence[str] = (),
    price_krw: int | None = None,
    title_override: str | None = None,
    body_override: str | None = None,
    attributes: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Map canonical SKU and request overrides to a form-ready dictionary."""
    extra = dict(sku.attributes)
    if attributes:
        extra.update(attributes)
    title = _text(title_override) or _text(sku.title) or _text(sku.seo_title)
    title = remove_title_color_words(title, sku.brand)
    description = body_override if body_override is not None else sku.description
    description_text = str(description or "")[:2500]
    title = title[:80]
    color_sources = [
        _text(sku.color),
        _text(sku.seo_title),
        _text(title_override) or _text(sku.title),
        _text(description),
        _text(extra.get("color")),
        _text(extra.get("seo_title")),
        _text(extra.get("title")),
        _text(extra.get("description")),
    ]
    searchable = " ".join(
        filter(
            None,
            (
                _text(sku.category),
                _text(sku.title),
                _text(sku.seo_title),
                _text(sku.description),
                _text(extra.get("search_keywords")),
                _text(extra.get("hashtags")),
            ),
        )
    )
    gender, reasons = _gender(sku, searchable)
    missing_fields: list[str] = []
    if not gender:
        missing_fields.append("성별")
    category, subcategory, category_reasons = (
        _category(sku, searchable, gender) if gender else ("", "", [])
    )
    reasons.extend(category_reasons)
    if not category:
        missing_fields.append("카테고리")
    size, size_reasons = _size(sku.size, category=category, gender=gender)
    reasons.extend(size_reasons)
    if not size:
        missing_fields.append("사이즈")
    condition, condition_reasons = _condition(sku.condition_grade)
    reasons.extend(condition_reasons)
    if not condition:
        missing_fields.append("상품 상태")
    color_id, color_reasons = _color_id(sku, color_sources)
    reasons.extend(color_reasons)
    if color_id is None:
        missing_fields.append("색상")

    if not title:
        reasons.append("상품 제목을 입력해야 합니다.")
        missing_fields.append("상품명")
    if len(str(description or "")) > 2500:
        reasons.append("설명이 2500자를 넘어 뒷부분을 잘랐습니다.")
    if not photos:
        reasons.append("등록할 사진이 없습니다.")
        missing_fields.append("사진")
    if len(photos) > 10:
        reasons.append("후루츠패밀리 사진은 최대 10장까지 첨부할 수 있습니다.")
        missing_fields.append("사진 수(최대 10장)")
    if not _text(sku.brand):
        reasons.append("브랜드를 후루츠패밀리 옵션으로 선택해야 합니다.")
        missing_fields.append("브랜드")

    price = price_krw if price_krw is not None else sku.base_list_price_krw
    if isinstance(price, bool) or not isinstance(price, int) or price < 0:
        reasons.append("판매가는 0원 이상의 정수 KRW여야 합니다.")
        price = 0
    return {
        "sku_id": sku.sku_id,
        "photos": list(photos[:10]),
        "title": title,
        "description": description_text,
        "gender": gender,
        "category": category,
        "subcategory": subcategory,
        "size": size,
        "condition": condition,
        "color_id": color_id,
        "brand_candidates": _brand_candidates(sku.brand)[0],
        "brand_search_query": _brand_candidates(sku.brand)[1],
        "brand_id": "",
        "measurements": _measurements(sku.measurements),
        "price": price,
        "shipping_fee": int(extra.get("shipping_fee", 0)),
        "shipping_fee_island": int(extra.get("shipping_fee_island", 0)),
        "fee_assigned": str(extra.get("fee_assigned", "SELLER")),
        "is_negotiable": bool(extra.get("is_negotiable", False)),
        "review_required": bool(reasons),
        "review_reasons": list(dict.fromkeys(reasons)),
        "missing_fields": list(dict.fromkeys(missing_fields)),
    }


fruits_product_spec = map_sku_to_fruits

__all__ = ["FRUITS_COLORS", "fruits_product_spec", "map_sku_to_fruits"]

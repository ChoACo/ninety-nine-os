"""Bunjang category rules and the official 668-leaf catalog (Layer 0).

Leaf IDs were verified against public category pages on 2026-09-23
(``https://m.bunjang.co.kr/categories/{id}``). Size options remain governed by
the bundled official workbook, not by leaf names.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

_CATALOG_ENV_KEY = "NNOS_BUNJANG_CATEGORY_PATH"


@dataclass(frozen=True, slots=True)
class BunjangCategoryLeaf:
    """One terminal category in the official three-level tree."""

    id: int
    top_id: int
    top_name: str
    mid_id: int | None
    mid_name: str
    name: str
    path: str


def _catalog_path() -> Path:
    override = os.environ.get(_CATALOG_ENV_KEY, "").strip()
    if override:
        return Path(override).expanduser().resolve(strict=False)
    return (
        Path(__file__).resolve().parents[3]
        / "assets"
        / "catalogs"
        / "bunjang_categories.json"
    )


def _key(value: object) -> str:
    return re.sub(r"[\s>/·_-]+", "", str(value or "")).casefold()


@lru_cache(maxsize=1)
def load_bunjang_categories() -> tuple[dict[int, BunjangCategoryLeaf], dict[str, int]]:
    """Load the official tree and index every leaf ID, name, and full path."""

    payload = json.loads(_catalog_path().read_text(encoding="utf-8"))
    leaves: dict[int, BunjangCategoryLeaf] = {}
    paths: dict[str, int] = {}

    def add_leaf(
        node: dict[str, Any],
        top: dict[str, Any],
        mid: dict[str, Any] | None,
        current: list[str],
    ) -> None:
        leaf = BunjangCategoryLeaf(
            id=int(node["id"]),
            top_id=int(top["id"]),
            top_name=str(top["name"]),
            mid_id=int(mid["id"]) if mid else None,
            mid_name=str(mid["name"]) if mid else "",
            name=str(node["name"]),
            path=" > ".join(current),
        )
        leaves[leaf.id] = leaf
        for label in (leaf.path, " > ".join(current[1:]), leaf.name, str(leaf.id)):
            paths.setdefault(_key(label), leaf.id)

    def walk(
        node: dict[str, Any],
        top: dict[str, Any] | None,
        mid: dict[str, Any] | None,
        names: list[str],
        depth: int,
    ) -> None:
        if depth == 0:
            top = node
        current = names + [str(node.get("name", ""))]
        children = node.get("categories") or []
        if not children:
            if top is not None:
                add_leaf(node, top, mid, current)
            return
        for child in children:
            child_mid = child if depth == 0 and child.get("categories") else mid
            walk(child, top, child_mid, current, depth + 1)

    for top in payload.get("data", []):
        walk(top, None, None, [], 0)
    return leaves, paths


BUNJANG_LEAVES_BY_ID, BUNJANG_CATEGORY_PATH_INDEX = load_bunjang_categories()

# ``데님`` and ``후드`` are intentionally absent: they describe fabric or a
# garment feature, so an accessory such as ``데님 가방`` must stay an accessory.
_GARMENT_CORE_NOUNS = (
    "원피스",
    "드레스",
    "스커트",
    "치마",
    "블라우스",
    "셔츠",
    "남방",
    "코트",
    "패딩",
    "다운",
    "자켓",
    "재킷",
    "블레이저",
    "점퍼",
    "바람막이",
    "가디건",
    "카디건",
    "후드티",
    "후드집업",
    "집업",
    "맨투맨",
    "스웨터",
    "티셔츠",
    "반팔",
    "긴팔",
    "바지",
    "팬츠",
    "슬랙스",
    "청바지",
    "조거",
    "레깅스",
    "반바지",
    "쇼츠",
    "우주복",
    "바디수트",
    "롬퍼",
    "조끼",
    "점프수트",
    "오버롤",
    "셋업",
    "정장",
    "수트",
    "트레이닝복",
    "민소매",
    "나시",
)
_SHOE_TERMS = ("신발", "운동화", "스니커", "부츠", "구두", "샌들", "로퍼", "워커", "슬리퍼", "플랫")
_SIZE_EXEMPT_TERMS = (
    "가방",
    "백팩",
    "크로스백",
    "숄더백",
    "토트백",
    "클러치",
    "지갑",
    "캐리어",
    "보스턴백",
    "모자",
    "볼캡",
    "비니",
    "버킷햇",
    "목도리",
    "머플러",
    "넥워머",
    "스카프",
    "숄",
    "넥타이",
    "벨트",
    "밸트",
    "장갑",
    "안경",
    "선글라스",
    "시계",
    "주얼리",
    "쥬얼리",
    "목걸이",
    "반지",
    "팔찌",
    "귀걸이",
    "피어싱",
    "브로치",
    "양말",
    "스타킹",
    "우산",
    "양산",
    "키링",
    "키케이스",
    "액세서리",
    "악세사리",
    "패션잡화",
)


def is_size_exempt_category(category: object, *, category_id: int | None = None) -> bool:
    """Return True when a category's listing form does not use garment sizes."""

    if category_id is not None:
        try:
            code = int(category_id)
            if str(code).startswith(("430", "400", "421", "422")) or (
                500116002 <= code <= 500116006
            ):
                return True
        except (TypeError, ValueError):
            pass
    text = str(category or "").casefold()
    if any(term.casefold() in text for term in _GARMENT_CORE_NOUNS) or any(
        term in text for term in _SHOE_TERMS
    ):
        return False
    return any(term.casefold() in text for term in _SIZE_EXEMPT_TERMS)


# Male/female clothing maps mirror the official 35-column export template.
CATEGORY_ID_MAP: dict[str, int] = {
    "남성의류 패딩/다운": 320300300,
    "남성의류 코트": 320300100,
    "남성의류 자켓": 320300400,
    "남성의류 점퍼/바람막이": 320300200,
    "남성의류 가디건": 320300600,
    "남성의류 조끼/베스트": 320300500,
    "남성의류 후드/집업": 320210600,
    "남성의류 맨투맨": 320210500,
    "남성의류 니트/스웨터": 320210700,
    "남성의류 셔츠/남방": 320210400,
    "남성의류 반팔 티셔츠": 320210100,
    "남성의류 긴팔 티셔츠": 320210200,
    "남성의류 민소매 티셔츠": 320210300,
    "남성의류 면바지": 320120100,
    "남성의류 데님/청바지": 320120600,
    "남성의류 슬랙스/팬츠": 320120200,
    "남성의류 트레이닝/조거": 320120300,
    "남성의류 반바지": 320120700,
    "남성의류 기타 바지": 320120999,
    "남성의류 점프수트": 320400,
    "남성의류 정장/셋업": 320500100,
    "남성의류 트레이닝 셋업": 320500200,
    "기타/미분류": 320500999,
}

WOMEN_CATEGORY_ID_MAP: dict[str, int] = {
    "여성의류 패딩/다운": 310300200,
    "여성의류 코트": 310300300,
    "여성의류 자켓": 310300400,
    "여성의류 점퍼/바람막이": 310300100,
    "여성의류 가디건": 310300600,
    "여성의류 후드/집업": 310260700,
    "여성의류 맨투맨": 310260600,
    "여성의류 니트/스웨터": 310260800,
    "여성의류 셔츠/남방": 310260400,
    "여성의류 반팔 티셔츠": 310260100,
    "여성의류 긴팔 티셔츠": 310260200,
    "여성의류 민소매 티셔츠": 310260300,
    "여성의류 데님/청바지": 310150080,
    "여성의류 면바지": 310150030,
    "여성의류 레깅스": 310150070,
    "여성의류 슬랙스/팬츠": 310150010,
    "여성의류 트레이닝/조거": 310150040,
    "여성의류 반바지": 310150090,
    "여성의류 기타 바지": 310150999,
    "여성의류 롱 원피스": 310120030,
    "여성의류 미디 원피스": 310120110,
    "여성의류 미니 원피스": 310120020,
    "여성의류 롱 스커트": 310130030,
    "여성의류 미디 스커트": 310130080,
    "여성의류 미니 스커트": 310130040,
    "여성의류 조끼/베스트": 310300500,
    "여성의류 블라우스": 310260500,
    "여성의류 점프수트": 310250,
    "여성의류 정장/셋업": 310400100,
    "여성의류 트레이닝 셋업": 310400200,
    "여성의류 기타/미분류": 310400999,
}

CATEGORY_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("패딩", "다운"), CATEGORY_ID_MAP["남성의류 패딩/다운"]),
    (("코트",), CATEGORY_ID_MAP["남성의류 코트"]),
    (("자켓", "재킷", "블레이저"), CATEGORY_ID_MAP["남성의류 자켓"]),
    (("점퍼", "바람막이", "윈드브레이커"), CATEGORY_ID_MAP["남성의류 점퍼/바람막이"]),
    (("가디건", "카디건"), CATEGORY_ID_MAP["남성의류 가디건"]),
    (("후드", "집업"), CATEGORY_ID_MAP["남성의류 후드/집업"]),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), CATEGORY_ID_MAP["남성의류 맨투맨"]),
    (("니트", "스웨터"), CATEGORY_ID_MAP["남성의류 니트/스웨터"]),
    (("반팔", "숏슬리브"), CATEGORY_ID_MAP["남성의류 반팔 티셔츠"]),
    (("긴팔", "롱슬리브"), CATEGORY_ID_MAP["남성의류 긴팔 티셔츠"]),
    (("셔츠", "남방"), CATEGORY_ID_MAP["남성의류 셔츠/남방"]),
    (("데님", "청바지", "진팬츠"), CATEGORY_ID_MAP["남성의류 데님/청바지"]),
    (("트레이닝", "조거", "스웻팬츠"), CATEGORY_ID_MAP["남성의류 트레이닝/조거"]),
    (("반바지", "쇼츠"), CATEGORY_ID_MAP["남성의류 반바지"]),
    (("슬랙스", "팬츠", "바지"), CATEGORY_ID_MAP["남성의류 슬랙스/팬츠"]),
)

WOMEN_CATEGORY_RULES: tuple[tuple[tuple[str, ...], int], ...] = (
    (("패딩", "다운"), WOMEN_CATEGORY_ID_MAP["여성의류 패딩/다운"]),
    (("코트",), WOMEN_CATEGORY_ID_MAP["여성의류 코트"]),
    (("자켓", "재킷", "블레이저"), WOMEN_CATEGORY_ID_MAP["여성의류 자켓"]),
    (("점퍼", "바람막이", "윈드브레이커"), WOMEN_CATEGORY_ID_MAP["여성의류 점퍼/바람막이"]),
    (("가디건", "카디건"), WOMEN_CATEGORY_ID_MAP["여성의류 가디건"]),
    (("후드", "집업"), WOMEN_CATEGORY_ID_MAP["여성의류 후드/집업"]),
    (("맨투맨", "스웨트셔츠", "스웻셔츠"), WOMEN_CATEGORY_ID_MAP["여성의류 맨투맨"]),
    (("니트", "스웨터"), WOMEN_CATEGORY_ID_MAP["여성의류 니트/스웨터"]),
    (("반팔", "숏슬리브"), WOMEN_CATEGORY_ID_MAP["여성의류 반팔 티셔츠"]),
    (("긴팔", "롱슬리브"), WOMEN_CATEGORY_ID_MAP["여성의류 긴팔 티셔츠"]),
    (("셔츠", "남방", "블라우스"), WOMEN_CATEGORY_ID_MAP["여성의류 셔츠/남방"]),
    (("데님", "청바지", "진팬츠"), WOMEN_CATEGORY_ID_MAP["여성의류 데님/청바지"]),
    (("트레이닝", "조거", "스웻팬츠"), WOMEN_CATEGORY_ID_MAP["여성의류 트레이닝/조거"]),
    (("반바지", "쇼츠"), WOMEN_CATEGORY_ID_MAP["여성의류 반바지"]),
    (("슬랙스", "팬츠", "바지"), WOMEN_CATEGORY_ID_MAP["여성의류 슬랙스/팬츠"]),
    (("롱원피스", "롱 원피스"), WOMEN_CATEGORY_ID_MAP["여성의류 롱 원피스"]),
    (("미니원피스", "미니 원피스"), WOMEN_CATEGORY_ID_MAP["여성의류 미니 원피스"]),
    (("원피스",), WOMEN_CATEGORY_ID_MAP["여성의류 미디 원피스"]),
    (("롱스커트", "롱 스커트"), WOMEN_CATEGORY_ID_MAP["여성의류 롱 스커트"]),
    (("미니스커트", "미니 스커트"), WOMEN_CATEGORY_ID_MAP["여성의류 미니 스커트"]),
    (("스커트", "치마"), WOMEN_CATEGORY_ID_MAP["여성의류 미디 스커트"]),
)

ACCESSORY_RULES = (
    (("볼캡", "야구모자"), 400070100),
    (("버킷햇", "벙거지"), 400070700),
    (("스냅백",), 400070200),
    (("비니",), 400070500),
    (("모자", "베레모", "페도라"), 400070999),
    (("목도리", "머플러", "넥워머"), 400120100),
    (("장갑",), 400120200),
    (("스카프", "숄", "반다나"), 400130100),
    (("넥타이",), 400130200),
    (("패션잡화", "액세서리", "악세사리"), 400999),
)
BAG_IDS = {
    "WOMEN": {
        "클러치": 430100400,
        "숄더백": 430100100,
        "크로스백": 430100200,
        "토트백": 430100300,
        "에코백": 430100300,
        "백팩": 430100500,
        "가방": 430100999,
    },
    "MEN": {
        "클러치": 430200100,
        "숄더백": 430200300,
        "크로스백": 430200200,
        "서류가방": 430200500,
        "브리프케이스": 430200500,
        "백팩": 430200400,
        "가방": 430200999,
    },
}
KIDS_LEAVES: dict[str, dict[str, int]] = {
    "여아": {
        "원피스": 500111003,
        "자켓": 500111008,
        "티셔츠": 500111001,
        "바지": 500111002,
        "스커트": 500111006,
        "코트": 500111009,
        "가디건": 500111007,
        "니트": 500111005,
        "셔츠": 500111004,
        "기타": 500111013,
    },
    "남아": {
        "자켓": 500113006,
        "티셔츠": 500113001,
        "바지": 500113002,
        "코트": 500113007,
        "가디건": 500113005,
        "니트": 500113004,
        "셔츠": 500113003,
        "기타": 500113011,
    },
    "여주니어": {
        "원피스": 500114003,
        "자켓": 500114008,
        "티셔츠": 500114001,
        "바지": 500114002,
        "스커트": 500114006,
        "코트": 500114009,
        "가디건": 500114007,
        "니트": 500114005,
        "셔츠": 500114004,
        "기타": 500114013,
    },
    "남주니어": {
        "자켓": 500115006,
        "티셔츠": 500115001,
        "바지": 500115002,
        "코트": 500115007,
        "가디건": 500115005,
        "니트": 500115004,
        "셔츠": 500115003,
        "기타": 500115011,
    },
    "베이비": {
        "우주복": 500110004,
        "싸개/배냇저고리": 500110010,
        "상의": 500110002,
        "바지": 500110003,
        "내의/속옷": 500110001,
        "원피스": 500110006,
        "자켓": 500110005,
        "정장/드레스": 500110007,
        "수영복": 500110008,
        "기타": 500110009,
    },
}
for _group, _additions in {
    "여아": {"상하복/세트": 500111010, "스포츠/테마": 500111012, "속옷/잠옷": 500111011},
    "남아": {"상하복/세트": 500113008, "스포츠/테마": 500113010, "속옷/잠옷": 500113009},
    "여주니어": {"상하복/세트": 500114010, "스포츠/테마": 500114012, "속옷/잠옷": 500114011},
    "남주니어": {"상하복/세트": 500115008, "스포츠/테마": 500115010, "속옷/잠옷": 500115009},
}.items():
    KIDS_LEAVES[_group].update(_additions)
KIDS_CATEGORY_ID_MAP = {
    f"{group} {name}": code for group, items in KIDS_LEAVES.items() for name, code in items.items()
}


def _normalize_gender_target(value: object) -> str:
    text = str(getattr(value, "value", value) or "").strip().upper()
    if text in {"WOMAN", "WOMEN", "LADY", "LADIES", "여성"}:
        return "WOMEN"
    if text in {"KID", "KIDS", "CHILD", "CHILDREN", "JUNIOR", "BABY", "아동", "키즈", "유아"}:
        return "KIDS"
    if text in {"UNISEX", "남녀공용"}:
        return "UNISEX"
    return "MEN"


def accessory_category(raw: str, target: str) -> int | None:
    """Resolve an accessory leaf unless a garment core noun takes precedence."""

    if any(noun in raw for noun in _GARMENT_CORE_NOUNS):
        return None
    if target == "KIDS":
        if any(term in raw for term in _SHOE_TERMS):
            return 500116001
        if any(
            term in raw
            for term in ("가방", "백팩", "크로스백", "숄더백", "토트백", "에코백", "클러치", "지갑")
        ):
            return 500116002
        if any(term in raw for term in ("모자", "볼캡", "캡", "비니", "버킷")):
            return 500116003
        if any(term in raw for term in ("양말", "스타킹")):
            return 500116004
        if any(
            term in raw
            for term in (
                "지갑",
                "목도리",
                "머플러",
                "넥워머",
                "스카프",
                "넥타이",
                "벨트",
                "장갑",
                "안경",
                "선글라스",
                "시계",
                "주얼리",
                "쥬얼리",
                "목걸이",
                "반지",
                "팔찌",
                "귀걸이",
                "피어싱",
                "우산",
                "키링",
                "키케이스",
                "액세서리",
                "악세사리",
            )
        ):
            return 500116005
    if "기타지갑" in raw:
        return 430999
    if "지갑" in raw or "카드지갑" in raw:
        return 430400 if target == "WOMEN" or "여성" in raw else 430500
    if any(term in raw for term in ("캐리어", "여행용가방", "보스턴백", "더플백", "더플")):
        return 430300100 if "캐리어" in raw else 430300999
    if any(term in raw for term in ("스니커즈", "운동화")):
        return 405100
    if any(term in raw for term in _SHOE_TERMS):
        if target == "WOMEN" or any(term in raw for term in ("여성", "여자")):
            if "구두" in raw or "힐" in raw:
                return 405200400
            if "부츠" in raw or "워커" in raw:
                return 405200200
            if "샌들" in raw or "슬리퍼" in raw:
                return 405200300
            return 405200100
        if "구두" in raw or "로퍼" in raw:
            return 405300100
        if "부츠" in raw or "워커" in raw:
            return 405300200
        if "샌들" in raw or "슬리퍼" in raw:
            return 405300300
        return 405300999
    if any(
        term in raw
        for term in (
            "등산화",
            "트레킹화",
            "농구화",
            "골프화",
            "축구화",
            "풋살화",
            "테니스화",
            "야구화",
        )
    ):
        if any(term in raw for term in ("등산화", "트레킹화")):
            return 405400100
        return 405400999
    if "시계" in raw:
        if "스트랩" in raw or "시계줄" in raw:
            return 421300100
        return 421100100 if target == "WOMEN" else 421200100
    if any(
        term in raw
        for term in ("쥬얼리", "주얼리", "목걸이", "반지", "팔찌", "귀걸이", "피어싱", "브로치")
    ):
        if "목걸이" in raw:
            return 422100500
        if "반지" in raw:
            return 422500500
        if "팔찌" in raw:
            return 422300300
        if any(term in raw for term in ("귀걸이", "피어싱")):
            return 422200500 if "귀걸이" in raw else 422200600
        return 422999
    if "선글라스" in raw:
        return 400080300
    if "안경" in raw:
        return 400080200
    if "우산" in raw or "양산" in raw:
        return 400090
    if "키링" in raw or "키케이스" in raw:
        return 400600
    if "스타킹" in raw:
        return 400140200
    if "양말" in raw:
        return 400140100
    for terms, code in ACCESSORY_RULES:
        if any(term in raw for term in terms):
            if target == "KIDS":
                return 500116003 if str(code).startswith("400070") else 500116005
            return code
    if "벨트" in raw or "밸트" in raw:
        if target == "KIDS":
            return 500116005
        return 400110200 if target == "WOMEN" else 400110100
    if "양말" in raw and target == "KIDS":
        return 500116004
    if any(
        term in raw
        for term in (
            "가방",
            "백팩",
            "크로스백",
            "숄더백",
            "토트백",
            "에코백",
            "클러치",
            "브리프케이스",
        )
    ):
        if target == "KIDS":
            return 500116002
        specific_bag = any(
            term in raw
            for term in (
                "백팩",
                "크로스백",
                "숄더백",
                "토트백",
                "에코백",
                "클러치",
                "브리프케이스",
                "서류가방",
            )
        )
        items = BAG_IDS[
            "MEN" if "남성" in raw or (target == "MEN" and specific_bag) else "WOMEN"
        ]
        return next(
            (code for name, code in items.items() if name != "가방" and name in raw),
            items["가방"],
        )
    return None


def kids_category(raw: str) -> int:
    """Resolve a kids leaf from a free-form category description."""

    group = next(
        (name for name in ("여주니어", "남주니어", "베이비", "여아", "남아") if name in raw),
        None,
    )
    if group is None:
        is_girl_garment = any(
            term in raw
            for term in (
                "원피스",
                "드레스",
                "스커트",
                "치마",
                "여아",
                "여자",
                "여성",
                "걸즈",
                "girl",
            )
        )
        if "주니어" in raw or "junior" in raw:
            group = "여주니어" if is_girl_garment else "남주니어"
        elif any(
            term in raw
            for term in ("베이비", "유아", "신생아", "우주복", "바디수트", "롬퍼", "baby")
        ):
            group = "베이비"
        elif is_girl_garment:
            group = "여아"
        else:
            group = "남아"
    items = KIDS_LEAVES[group]
    if group == "베이비" and any(term in raw for term in ("정장", "드레스")):
        return items["정장/드레스"]
    if group == "베이비" and "상의" in raw:
        return items["상의"]
    rules = (
        (("싸개", "배냇저고리"), "싸개/배냇저고리"),
        (("수영복",), "수영복"),
        (("속옷", "잠옷", "내의", "파자마"), "내의/속옷" if group == "베이비" else "속옷/잠옷"),
        (("스포츠", "운동복", "테마웨어", "트레이닝복"), "스포츠/테마"),
        (("상하복", "세트", "셋업"), "상하복/세트"),
        (("원피스", "드레스"), "원피스"),
        (("스커트", "치마"), "스커트"),
        (("우주복", "바디수트", "롬퍼"), "우주복"),
        (("코트", "정장"), "코트"),
        (("가디건", "카디건", "조끼"), "가디건"),
        (("패딩", "다운", "자켓", "재킷", "점퍼", "바람막이", "집업"), "자켓"),
        (("바지", "팬츠", "슬랙스", "데님", "쇼츠", "레깅스"), "바지"),
        (("니트", "스웨터"), "니트"),
        (("티셔츠", "반팔", "긴팔", "맨투맨", "후드"), "티셔츠"),
        (("셔츠", "블라우스", "남방"), "셔츠"),
    )
    leaf = next((name for terms, name in rules if any(term in raw for term in terms)), "기타")
    if group == "베이비" and leaf in {"니트", "가디건", "셔츠", "티셔츠"}:
        leaf = "상의"
    return items.get(leaf, items["기타"])


def resolve_category_id(
    category: object,
    gender_target: object = "MEN",
) -> int:
    """Resolve any category description to a verified official leaf ID."""

    original = str(category or "").strip()
    raw = re.sub(r"\s+", "", original).casefold()
    target = _normalize_gender_target(gender_target)
    if re.fullmatch(r"\d{3,9}", original):
        numeric_id = int(original)
        if numeric_id in BUNJANG_LEAVES_BY_ID:
            return numeric_id
    path_id = BUNJANG_CATEGORY_PATH_INDEX.get(
        re.sub(r"[\s>/·_-]+", "", original).casefold()
    )
    if path_id in BUNJANG_LEAVES_BY_ID and (" > " in original or ">" in original):
        leaf = BUNJANG_LEAVES_BY_ID[path_id]
        # A gender-specific duplicate leaf follows the requested audience.
        duplicates = [item for item in BUNJANG_LEAVES_BY_ID.values() if item.name == leaf.name]
        if len(duplicates) > 1:
            preferred = [
                item
                for item in duplicates
                if ("여성" in item.top_name) == (target == "WOMEN")
            ]
            if preferred:
                return preferred[0].id
        return path_id
    if any(
        term in raw
        for term in (
            "여주니어",
            "남주니어",
            "주니어",
            "베이비",
            "여아",
            "남아",
            "키즈",
            "아동",
            "유아",
        )
    ):
        target = "KIDS"
    accessory = accessory_category(raw, target)
    if accessory is not None:
        return accessory
    if target == "KIDS":
        return kids_category(raw)
    if "여성" in raw or any(term in raw for term in ("원피스", "스커트", "치마")) or (
        "드레스" in raw and "셔츠" not in raw
    ):
        target = "WOMEN"
    if target == "WOMEN":
        if not raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 기타/미분류"]
        for name, category_id in WOMEN_CATEGORY_ID_MAP.items():
            if raw == re.sub(r"\s+", "", name).casefold():
                return category_id
        # Garment shape beats fabric/sleeve words: denim skirt, knit dress.
        shape_rules = WOMEN_CATEGORY_RULES[-6:]
        if "드레스" in raw and "셔츠" not in raw:
            raw = raw.replace("드레스", "원피스")
        if any(term in raw for term in ("면바지", "코튼", "치노", "카고")):
            return WOMEN_CATEGORY_ID_MAP["여성의류 면바지"]
        if "레깅스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 레깅스"]
        if "점프수트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 점프수트"]
        if "조끼" in raw or "베스트" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 조끼/베스트"]
        if "블라우스" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 블라우스"]
        for keywords, category_id in (*shape_rules, *WOMEN_CATEGORY_RULES):
            if any(keyword.casefold().replace(" ", "") in raw for keyword in keywords):
                return category_id
        if "민소매" in raw or "나시" in raw:
            return WOMEN_CATEGORY_ID_MAP["여성의류 민소매 티셔츠"]
        return WOMEN_CATEGORY_ID_MAP["여성의류 기타/미분류"]
    if not raw:
        return CATEGORY_ID_MAP["기타/미분류"]
    for name, category_id in CATEGORY_ID_MAP.items():
        if raw == re.sub(r"\s+", "", name).casefold():
            return category_id
    if any(term in raw for term in ("면바지", "코튼", "치노", "카고")):
        return CATEGORY_ID_MAP["남성의류 면바지"]
    for keywords, category_id in CATEGORY_RULES:
        if any(keyword.casefold() in raw for keyword in keywords):
            return category_id
    if "조끼" in raw or "베스트" in raw:
        return CATEGORY_ID_MAP["남성의류 조끼/베스트"]
    if "민소매" in raw or "나시" in raw:
        return CATEGORY_ID_MAP["남성의류 민소매 티셔츠"]
    if "점프수트" in raw:
        return CATEGORY_ID_MAP["남성의류 점프수트"]
    if "셋업" in raw or "정장" in raw or "수트" in raw:
        return CATEGORY_ID_MAP["남성의류 정장/셋업"]
    return CATEGORY_ID_MAP["기타/미분류"]


def template_size_options(sheet: Any) -> dict[int, tuple[set[int], set[str]]]:
    """Read actual template size options; never infer a size from sex."""

    result: dict[int, tuple[set[int], set[str]]] = {}
    seen_ids: set[int] = set()
    for column in (4, 5, 6, 7, 8):
        text = str(sheet.cell(3, column).value or "")
        if "[옵션]" not in text:
            continue
        categories, options = text.split("[옵션]", 1)
        ids = {int(code) for code in re.findall(r"\b\d{6,9}\b", categories)}
        if column == 6:
            # The official underwear guide repeats these IDs in F as well as D.
            ids.difference_update({310200100, 320160700})
        ids.difference_update(seen_ids)
        values = {
            item.strip()
            for item in options.strip().split("\n\n", 1)[0].replace("\n", "").split(",")
        }
        result[column] = (ids, values)
        seen_ids.update(ids)
    return result


__all__ = [
    "ACCESSORY_RULES",
    "BAG_IDS",
    "BUNJANG_CATEGORY_PATH_INDEX",
    "BUNJANG_LEAVES_BY_ID",
    "BunjangCategoryLeaf",
    "CATEGORY_ID_MAP",
    "CATEGORY_RULES",
    "KIDS_CATEGORY_ID_MAP",
    "KIDS_LEAVES",
    "WOMEN_CATEGORY_ID_MAP",
    "WOMEN_CATEGORY_RULES",
    "accessory_category",
    "is_size_exempt_category",
    "kids_category",
    "load_bunjang_categories",
    "resolve_category_id",
    "template_size_options",
]

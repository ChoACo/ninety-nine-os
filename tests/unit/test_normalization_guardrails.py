from __future__ import annotations

import unicodedata

import pytest

from nnos.domain.catalog_copy import format_ninety_nine_description
from nnos.domain.categories import (
    BUNJANG_CATEGORY_PATH_INDEX,
    BUNJANG_LEAVES_BY_ID,
    CATEGORY_ID_MAP,
    KIDS_CATEGORY_ID_MAP,
    WOMEN_CATEGORY_ID_MAP,
    BunjangCategoryLeaf,
    is_size_exempt_category,
    load_bunjang_categories,
    resolve_category_id,
)
from nnos.domain.normalization import (
    _waist_cm_to_inches,
    canonical_brand,
    enforce_audience_guardrail,
    enforce_size_measurement_evidence,
    fold_latin_diacritics,
    is_luxury_brand,
    normalize_product_title,
    normalize_size,
    preserve_printed_size,
)


def test_missing_size_and_measurement_evidence_fails_closed() -> None:
    guarded = enforce_size_measurement_evidence(
        {
            "size": "M",
            "size_source": "none",
            "measurements": {"chest_cm": 99, "length_cm": 88},
            "measurement_source": "none",
            "item_comment": "• Item comment\n• Measurements : chest 99cm\n• Notice",
        }
    )

    assert guarded["size"] == "확인 필요"
    assert guarded["measurements"] is None
    assert "Measurements" not in guarded["item_comment"]
    description = format_ninety_nine_description(
        brand="확인 필요",
        size=guarded["size"],
        condition="사용감 적음",
        measurements=guarded["measurements"],
    )
    assert "Measurements" not in description


def test_missing_provenance_is_treated_as_no_evidence() -> None:
    guarded = enforce_size_measurement_evidence(
        {"size": "100", "measurements": {"chest_cm": 100}}
    )

    assert guarded["size_source"] == "none"
    assert guarded["size"] == "확인 필요"
    assert guarded["measurement_source"] == "none"
    assert guarded["measurements"] is None


def test_product_title_removes_category_paths_duplicate_size_and_truncates_by_word() -> None:
    raw = (
        "[130] 나이키 130사이즈 빈티지 윈드브레이커 "
        "아동복 > 아우터 > 바람막이/방풍자켓"
    )
    normalized = normalize_product_title(raw)
    assert ">" not in normalized
    assert "아동복" not in normalized
    assert "130사이즈" not in normalized
    assert normalized.count("130") == 1
    assert normalize_product_title("[M] 럭키슈에뜨 반팔 티셔츠 M") == "[M] 럭키슈에뜨 반팔 티셔츠"
    assert normalize_product_title(
        "[M] 럭키슈에뜨 여성 반팔 티셔츠 M 상의"
    ) == "[M] 럭키슈에뜨 여성 반팔 티셔츠 상의"
    assert normalize_product_title(
        "[L] Boxfresh L 사이즈 필드 재킷"
    ) == "[L] Boxfresh 필드 재킷"
    assert normalize_product_title("[M] MCM M 필드 재킷 110") == "[M] MCM 필드 재킷 110"
    assert normalize_product_title("[100] 아동 재킷 110 1000 100") == "[100] 아동 재킷 110 1000"
    assert normalize_product_title("[11-12세] 키즈 점퍼 11-12세") == "[11-12세] 키즈 점퍼"
    assert normalize_product_title("[100] 아동 티셔츠 100사이즈") == "[100] 아동 티셔츠"

    long_title = normalize_product_title(
        "브랜드 빈티지 아웃도어 기능성 바람막이 상품 상세 설명",
        max_length=18,
    )
    assert len(long_title) <= 18
    assert not long_title.endswith(" ")


def test_latin_diacritic_folding_preserves_hangul_and_non_latin_characters() -> None:
    raw = "agnès b. 아가네스베 · Hermès · Chloé · Maison Kitsuné"
    folded = "agnes b. 아가네스베 · Hermes · Chloe · Maison Kitsune"

    assert fold_latin_diacritics(raw) == folded
    assert unicodedata.normalize("NFC", folded) == folded
    assert normalize_product_title("agnès b. 아가네스베") == "agnes b. 아가네스베"
    assert canonical_brand("agnès b.") == "agnes b."
    assert fold_latin_diacritics("e\u0301 한\u0301") == "e 한\u0301"
    assert fold_latin_diacritics("ø Ø ß æ Æ œ Œ ł Ł đ Đ") == (
        "o O ss ae AE oe OE l L d D"
    )


@pytest.mark.parametrize(
    ("target", "category", "brand", "size", "evidence", "measurements", "expected"),
    [
        ("KIDS", "남아 니트", "우영미 / WOOYOUNGMI", "48", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "WOOYOUNGMI", "EU 48~54", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "EU 48", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "48~54", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", ("EU 48~54",), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", ("EU 50",), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "100~115", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "100", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "105", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "48", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "M", (), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", ("MEN",), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", ("WOMEN",), None, ("WOMEN", "니트")),
        ("KIDS", "남아 니트", "", "", ("UNISEX",), None, ("UNISEX", "니트")),
        ("KIDS", "남아 니트", "", "", ("가슴 100~115",), None, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", (), {"chest_cm": 100}, ("MEN", "니트")),
        ("KIDS", "남아 니트", "", "", (), {"shoulder_cm": 45}, ("MEN", "니트")),
        (
            "KIDS",
            "남아 니트",
            "MAISON MARGIELA",
            "50",
            ("KID MOHAIR",),
            None,
            ("MEN", "니트"),
        ),
        ("KIDS", "여아 원피스", "", "55", (), None, ("WOMEN", "원피스")),
        ("KIDS", "니트", "우영미", "48", (), None, ("MEN", "니트")),
        ("KIDS", "남아", "", "48", (), None, ("MEN", "기타")),
    ],
)
def test_guardrail_blocks_adult_signals_on_kids_classifications(
    target: str,
    category: str,
    brand: str,
    size: str,
    evidence: tuple[str, ...],
    measurements: dict[str, float] | None,
    expected: tuple[str, str],
) -> None:
    assert (
        enforce_audience_guardrail(
            target,
            category,
            brand=brand,
            size=size,
            evidence=evidence,
            measurements=measurements,
        )
        == expected
    )


@pytest.mark.parametrize(
    ("target", "category", "brand", "size", "evidence", "expected"),
    [
        ("KIDS", "남아 니트", "", "", (), ("KIDS", "남아 니트")),
        ("KIDS", "여아 원피스", "", "130", (), ("KIDS", "여아 원피스")),
        ("KIDS", "키즈 셔츠", "", "120", (), ("KIDS", "키즈 셔츠")),
        ("KIDS", "주니어 패딩", "", "140cm", (), ("KIDS", "주니어 패딩")),
        ("KIDS", "베이비 우주복", "", "12M", (), ("KIDS", "베이비 우주복")),
        ("KIDS", "남아 니트", "", "", ("BOYS L(14-16)",), ("KIDS", "남아 니트")),
        ("MEN", "남아 니트", "", "", ("KIDS",), ("KIDS", "남아 니트")),
        ("WOMEN", "아동 셔츠", "", "110cm", (), ("KIDS", "아동 셔츠")),
        ("KIDS", "남아 니트", "", "", ("BABY ALPACA",), ("KIDS", "남아 니트")),
        ("KIDS", "남아 니트", "", "", ("KID MOHAIR",), ("KIDS", "남아 니트")),
    ],
)
def test_guardrail_preserves_genuine_kids_labels(
    target: str,
    category: str,
    brand: str,
    size: str,
    evidence: tuple[str, ...],
    expected: tuple[str, str],
) -> None:
    assert (
        enforce_audience_guardrail(target, category, brand=brand, size=size, evidence=evidence)
        == expected
    )


@pytest.mark.parametrize(
    ("size", "evidence"),
    [("13-15YRS", ()), ("", ("158-170CM 13-15YRS",)), ("", ("100호~160호",))],
)
def test_kids_size_evidence_overrides_unisex_llm_output(
    size: str, evidence: tuple[str, ...]
) -> None:
    assert enforce_audience_guardrail(
        "UNISEX", "니트", size=size, evidence=evidence
    ) == ("KIDS", "니트")


def test_manual_gender_lock_overrides_kids_evidence() -> None:
    assert enforce_audience_guardrail(
        "UNISEX",
        "니트",
        size="13-15YRS",
        manual_locked_fields={"gender_target"},
    ) == ("UNISEX", "니트")


def test_accessory_size_exemption_and_waist_centimeter_conversion() -> None:
    assert is_size_exempt_category("가방/백팩") is True
    assert _waist_cm_to_inches("82") == "32"
    assert normalize_size("허리 82cm", category="바지") == "32"


@pytest.mark.parametrize(
    ("target", "category", "evidence", "expected"),
    [
        ("MEN", "원피스", (), ("WOMEN", "원피스")),
        ("UNISEX", "스커트", (), ("WOMEN", "스커트")),
        ("MEN", "니트", ("WOMEN",), ("WOMEN", "니트")),
        ("WOMEN", "니트", ("MEN",), ("MEN", "니트")),
        ("MEN", "니트", ("UNISEX",), ("UNISEX", "니트")),
        ("BIZARRE", "니트", (), ("MEN", "니트")),
    ],
)
def test_guardrail_infers_adult_audience_from_evidence(
    target: str,
    category: str,
    evidence: tuple[str, ...],
    expected: tuple[str, str],
) -> None:
    assert enforce_audience_guardrail(target, category, evidence=evidence) == expected


@pytest.mark.parametrize(
    ("target", "brand", "evidence", "expected"),
    [
        ("MEN", "GIRLFRIEND", (), ("MEN", "남아 니트")),
        ("MEN", "", ("BABY CASHMERE",), ("MEN", "남아 니트")),
        ("MEN", "KID MOHAIR", (), ("MEN", "남아 니트")),
        ("MEN", "", ("KID LEATHER",), ("MEN", "남아 니트")),
        ("KIDS", "", ("GIRLFRIEND",), ("KIDS", "남아 니트")),
    ],
)
def test_guardrail_masks_material_names_before_kids_detection(
    target: str,
    brand: str,
    evidence: tuple[str, ...],
    expected: tuple[str, str],
) -> None:
    result = enforce_audience_guardrail(
        target, "남아 니트", brand=brand, evidence=evidence
    )
    assert result == expected


@pytest.mark.parametrize(
    ("raw", "category", "expected"),
    [
        ("55", "여성의류 슬랙스/팬츠", "55"),
        ("66", "여성의류 슬랙스/팬츠", "66"),
        ("90", "하의", "90"),
        ("100", "트레이닝/조거 팬츠", "100"),
        ("105", "바지", "105"),
        ("120", "남아 바지", "120"),
    ],
)
def test_bottom_numeric_labels_are_not_converted_as_waist_cm(
    raw: str, category: str, expected: str
) -> None:
    assert normalize_size(raw, category=category) == expected


@pytest.mark.parametrize(
    ("raw", "evidence", "expected"),
    [
        ("82cm", (), "32"),
        ("허리둘레 88cm", (), "35"),
        ("82", ("허리둘레 82cm",), "32"),
        ("82", ("허리 82",), "32"),
        ("82", ("SIZE 82 CM",), "32"),
        ("확인 필요", ("WAIST 82 CM",), "32"),
        ("32인치", (), "32"),
        ("SIZE 82 CM", (), "32"),
        ("허리 76cm", (), "30"),
    ],
)
def test_bottom_waist_cm_evidence_normalizes_to_inches(
    raw: str, evidence: tuple[str, ...], expected: str
) -> None:
    assert (
        normalize_size(raw, evidence=evidence, category="하의 > 데님/청바지") == expected
    )


@pytest.mark.parametrize(
    ("raw", "category", "expected"),
    [
        ("82cm", "재킷", "82cm"),
        ("허리둘레 82cm", "가방", "허리둘레 82cm"),
        ("82", "재킷", "82"),
    ],
)
def test_waist_conversion_requires_a_bottom_category(
    raw: str, category: str, expected: str
) -> None:
    assert normalize_size(raw, category=category) == expected


@pytest.mark.parametrize(
    ("raw", "evidence", "expected"),
    [
        ("87-94-167", (), "85"),
        ("103-90-175", (), "105"),
        ("확인 필요", ("87-94-167",), "85"),
        ("81-175 / 90", (), "90"),
        ("81-175", ("SIZE 66",), "66"),
        ("85-160", ("55",), "55"),
        ("90-82-175", ("SIZE M",), "M"),
        ("87-94-167", ("SIZE 90",), "90"),
        ("81-175", (), "확인 필요"),
    ],
)
def test_three_part_body_measurements_are_inferred_without_overriding_labels(
    raw: str, evidence: tuple[str, ...], expected: str
) -> None:
    assert normalize_size(raw, evidence=evidence) == expected


@pytest.mark.parametrize(
    ("raw", "category"),
    [
        ("[기타]", "가방"),
        ("기타", "백팩"),
        ("확인 필요", "모자"),
        ("미확인", "지갑"),
        ("", "악세사리"),
        ("[확인 필요]", "가방"),
    ],
)
def test_non_apparel_unknown_sizes_become_free(raw: str, category: str) -> None:
    assert normalize_size(raw, category=category) == "Free"


def test_unknown_size_on_a_garment_is_not_forced_to_free() -> None:
    assert normalize_size("기타", category="셔츠") == "기타"
    assert normalize_size("[기타]", category="셔츠") == "[기타]"


@pytest.mark.parametrize(
    ("raw", "current", "evidence", "expected"),
    [
        ("", "", (), "Free"),
        ("프리사이즈", "", (), "Free"),
        ("FREE SIZE", "", (), "Free"),
        ("2XL", "2XL", (), "2XL"),
        ("XXL", "2XL", (), "XXL"),
        ("XXL", "", (), "XXL"),
        ("L", "", (), "L"),
        ("34", "", (), "34"),
        ("2", "", ("I am I 2",), "Free"),
        ("34", "", ("LACOSTE SIZE 34",), "34"),
    ],
)
def test_general_size_normalization(
    raw: str, current: str, evidence: tuple[str, ...], expected: str
) -> None:
    assert normalize_size(raw, current=current, evidence=evidence) == expected


def test_verified_printed_size_is_preserved_and_missing_tag_size_is_unknown() -> None:
    assert preserve_printed_size("XXL", "neck_tag") == "XXL"
    assert preserve_printed_size("M", "care_tag") == "M"
    assert preserve_printed_size("XL", "none") == "확인 필요"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("DAKS", "닥스 / DAKS"),
        ("다크스", "닥스 / DAKS"),
        ("HAZZYS", "헤지스 / HAZZYS"),
        ("하찌스", "헤지스 / HAZZYS"),
        ("TOMMY HILFIGER", "타미 힐피거 / TOMMY HILFIGER"),
        ("톰미 힐피거", "타미 힐피거 / TOMMY HILFIGER"),
        ("LACOSTE", "라코스테 / LACOSTE"),
        ("NEW BALANCE", "뉴발란스 / NEW BALANCE"),
        ("JUSTFIT", "저스트핏 / JUSTFIT"),
    ],
)
def test_canonical_brand_aliases(raw: str, expected: str) -> None:
    assert canonical_brand(raw) == expected


def test_confirmed_brand_is_not_replaced_by_ocr_mentions() -> None:
    assert canonical_brand("DAKS", ["HAZZYS 코디"]) == "닥스 / DAKS"
    assert canonical_brand("UNKNOWN LABEL", ["DAKS"]) == "UNKNOWN LABEL"


@pytest.mark.parametrize(
    ("brand", "expected"),
    [
        ("구찌", True),
        ("GUCCI", True),
        ("구찌 가방", True),
        ("버버리", True),
        ("MIAMI", False),
        ("CHANEL", True),
        ("CHANEL BAG", True),
        ("샤넬", True),
        ("", False),
    ],
)
def test_luxury_brand_matches_tokens_not_arbitrary_substrings(
    brand: str, expected: bool
) -> None:
    assert is_luxury_brand(brand) is expected


def test_luxury_brand_honors_custom_brand_list() -> None:
    assert is_luxury_brand("꼼데가르송", ["꼼데가르송"]) is True
    assert is_luxury_brand("UNKNOWN", ["꼼데가르송"]) is False


def test_catalog_contains_all_668_official_leaf_ids() -> None:
    assert len(BUNJANG_LEAVES_BY_ID) == 668
    assert len(BUNJANG_CATEGORY_PATH_INDEX) >= 668
    assert load_bunjang_categories.cache_info().maxsize == 1


def test_every_official_leaf_id_round_trips() -> None:
    mismatches = [
        (leaf_id, resolve_category_id(str(leaf_id)))
        for leaf_id in sorted(BUNJANG_LEAVES_BY_ID)
        if resolve_category_id(str(leaf_id)) != leaf_id
    ]
    assert mismatches == []


def _audience_for(leaf: BunjangCategoryLeaf) -> str:
    if "여성" in leaf.top_name:
        return "WOMEN"
    if any(term in leaf.top_name for term in ("유아", "아동", "키즈", "베이비", "주니어")):
        return "KIDS"
    return "MEN"


def test_every_official_leaf_path_resolves_to_a_leaf_with_the_same_name() -> None:
    mismatches: list[tuple[str, int]] = []
    checked = 0
    for leaf in BUNJANG_LEAVES_BY_ID.values():
        if " > " not in leaf.path:
            continue
        checked += 1
        resolved = resolve_category_id(leaf.path, _audience_for(leaf))
        if resolved not in BUNJANG_LEAVES_BY_ID:
            mismatches.append((leaf.path, resolved))
        elif BUNJANG_LEAVES_BY_ID[resolved].name != leaf.name:
            mismatches.append((leaf.path, resolved))
    assert checked == 667
    assert mismatches == []


@pytest.mark.parametrize(
    ("category", "target", "expected"),
    [
        ("430500", "MEN", 430500),
        ("가방/지갑 > 남성지갑", "MEN", 430500),
        ("여성의류 > 상의 > 블라우스", "WOMEN", 310260500),
        ("벨트 원피스", "WOMEN", WOMEN_CATEGORY_ID_MAP["여성의류 미디 원피스"]),
        ("스카프 블라우스", "WOMEN", WOMEN_CATEGORY_ID_MAP["여성의류 블라우스"]),
        ("후드 모자 점퍼", "MEN", CATEGORY_ID_MAP["남성의류 점퍼/바람막이"]),
        ("데님 가방", "WOMEN", 430100999),
        ("데님 모자", "MEN", 400070999),
        ("니트 비니", "MEN", 400070500),
        ("니트 롱 원피스", "WOMEN", 310120030),
        ("데님 미니 스커트", "WOMEN", 310130040),
        ("롱 드레스", "WOMEN", 310120030),
        ("목도리", "WOMEN", 400120100),
        ("여성 크로스백", "WOMEN", 430100200),
        ("백팩", "MEN", 430200400),
        ("아동 백팩", "KIDS", 500116002),
        ("비니", "KIDS", 500116003),
        ("남주니어 반바지", "KIDS", 500115002),
        ("여아 셔츠 원피스", "KIDS", 500111003),
        ("키즈 셔츠", "KIDS", KIDS_CATEGORY_ID_MAP["남아 셔츠"]),
        ("주니어패딩", "KIDS", KIDS_CATEGORY_ID_MAP["남주니어 자켓"]),
        ("패딩/다운", "KIDS", KIDS_CATEGORY_ID_MAP["남아 자켓"]),
        ("남주니어 상하복", "KIDS", 500115008),
        ("베이비 싸개/배냇저고리", "KIDS", 500110010),
        ("여아 속옷/잠옷", "KIDS", 500111011),
        ("", "MEN", CATEGORY_ID_MAP["기타/미분류"]),
        ("", "WOMEN", WOMEN_CATEGORY_ID_MAP["여성의류 기타/미분류"]),
    ],
)
def test_resolve_category_id_selects_official_leaves(
    category: str, target: str, expected: int
) -> None:
    assert resolve_category_id(category, target) == expected


@pytest.mark.parametrize(
    ("category", "expected"),
    [
        ("가방", True),
        ("백팩", True),
        ("모자", True),
        ("시계", True),
        ("패션잡화", True),
        ("후드티", False),
        ("후드집업", False),
        ("데님 팬츠", False),
        ("원피스", False),
        ("운동화", False),
        ("슬리퍼", False),
        ("데님 가방", True),
        ("후드 가방", True),
        ("데님", False),
        ("후드", False),
    ],
)
def test_size_exempt_category_uses_garment_core_nouns(
    category: str, expected: bool
) -> None:
    assert is_size_exempt_category(category) is expected


def test_size_exempt_category_ids_take_precedence() -> None:
    assert is_size_exempt_category("원피스", category_id=430100999) is True
    assert is_size_exempt_category("가방", category_id=310260500) is True
    assert is_size_exempt_category("원피스", category_id=310260500) is False

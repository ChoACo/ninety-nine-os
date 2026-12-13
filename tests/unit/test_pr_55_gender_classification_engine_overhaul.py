"""PR-55 regression tests for the 5-layer gender classification engine overhaul."""

from __future__ import annotations

import pytest

from nnos.domain.enums import GenderTarget
from nnos.domain.gender_taxonomy import (
    classify_brand_gender,
    heal_corrupted_category,
    is_kids_only_garment,
    is_unambiguous_kids_size,
)
from nnos.domain.metadata_repair import infer_sku_metadata
from nnos.domain.normalization import enforce_audience_guardrail
from nnos.gpu.label_ocr import extract_label_facts


@pytest.mark.parametrize(
    ("brand", "context", "expected"),
    [
        ("BEBE DE PINO", "", "KIDS"),
        ("베베드피노", "", "KIDS"),
        ("블루독베이비", "", "KIDS"),
        ("밍크뮤", "", "KIDS"),
        ("BONPOINT", "", "KIDS"),
        ("BOBO CHOSES", "", "KIDS"),
        ("DAKS KIDS", "", "KIDS"),
        ("닥스키즈", "", "KIDS"),
        ("STONE ISLAND JUNIOR", "", "KIDS"),
        ("MONCLER ENFANT", "", "KIDS"),
        ("미쏘", "", "WOMEN"),
        ("ab.f.z", "", "WOMEN"),
        ("럭키슈에뜨", "", "WOMEN"),
        ("스튜디오톰보이", "", "WOMEN"),
        ("써스데이아일랜드", "", "WOMEN"),
        ("시스템", "", "WOMEN"),
        ("시스템옴므", "", "MEN"),
        ("SYSTEM HOMME", "", "MEN"),
        ("타임옴므", "", "MEN"),
        ("우영미", "", "MEN"),
        ("솔리드옴므", "", "MEN"),
        ("지오지아", "", "MEN"),
        ("나이키", "", None),
        ("노스페이스", "", None),
        ("노스페이스", "BABY CASHMERE", None),
        ("마르지엘라", "KID MOHAIR", None),
    ],
)
def test_classify_brand_gender_handles_kids_women_men_and_false_positives(
    brand: str,
    context: str,
    expected: str | None,
) -> None:
    assert classify_brand_gender(brand, context) == expected


@pytest.mark.parametrize(
    ("target", "category", "brand", "size", "evidence", "expected_gender", "expected_cat"),
    [
        # Exact rows from the BEBE DE PINO screenshot
        (
            "KIDS",
            "의류 상의 티셔츠",
            "BEBE DE PINO",
            "100",
            ("[100] BEBE DE PINO 베베드피노 100호",),
            "KIDS",
            "아동의류 상의 티셔츠",
        ),
        (
            "MEN",
            "복 상의 집업 후드",
            "BEBE DE PINO",
            "100",
            ("[100] BEBE DE PINO 아동복 베베드피노",),
            "KIDS",
            "아동의류 상의 집업 후드",
        ),
        (
            "MEN",
            "복/상의/바디수트",
            "BEBE DE PINO",
            "85",
            ("[85] BEBE DE PINO 베베드피노 애플 자수",),
            "KIDS",
            "아동의류 > 상의/바디수트",
        ),
        (
            "MEN",
            "동복 상하의 세트",
            "BEBE DE PINO",
            "85",
            (),
            "KIDS",
            "아동의류 상하의 세트",
        ),
        (
            "WOMEN",
            "원피스",
            "BEBE DE PINO",
            "110",
            (),
            "KIDS",
            "원피스",
        ),
        (
            "WOMEN",
            "의류>원피스",
            "BEBE DE PINO",
            "110",
            (),
            "KIDS",
            "아동의류 > 원피스",
        ),
        # Baby-only garments without brand must still resolve to KIDS
        ("MEN", "바디수트", "", "85", (), "KIDS", "바디수트"),
        ("MEN", "우주복", "", "90", (), "KIDS", "우주복"),
        # Baby-only numeric size 60~80 without brand
        ("MEN", "티셔츠", "", "80", (), "KIDS", "티셔츠"),
        ("MEN", "티셔츠", "", "85호", (), "KIDS", "티셔츠"),
        # Women-only brand never defaults to MEN
        ("MEN", "니트", "미쏘", "M", (), "WOMEN", "니트"),
        ("UNISEX", "자켓", "스튜디오톰보이", "Free", (), "WOMEN", "자켓"),
        # Men-only sub-line beats women base brand
        ("UNISEX", "코트", "시스템옴므", "100", (), "MEN", "코트"),
        # Demoted adult category never gets sliced mid-word ("아동의류" -> "상의 티셔츠")
        ("KIDS", "아동의류 상의 티셔츠", "우영미", "100", (), "MEN", "상의 티셔츠"),
        ("KIDS", "아동복 상하의 세트", "우영미", "100", (), "MEN", "상하의 세트"),
        ("KIDS", "유아동복 니트", "우영미", "48", (), "MEN", "니트"),
    ],
)
def test_enforce_audience_guardrail_precision_and_category_healing(
    target: str,
    category: str,
    brand: str,
    size: str,
    evidence: tuple[str, ...],
    expected_gender: str,
    expected_cat: str,
) -> None:
    gender, cat = enforce_audience_guardrail(
        target,
        category,
        brand=brand,
        size=size,
        evidence=evidence,
    )
    assert (gender, cat) == (expected_gender, expected_cat)


def test_infer_sku_metadata_overrides_stale_adult_category_id_for_kids_brand() -> None:
    repaired = infer_sku_metadata(
        title="[110] BEBE DE PINO 베베 드 피노 리본 원피스",
        current_brand="BEBE DE PINO",
        current_category="의류>원피스",
        current_gender=GenderTarget.WOMEN,
        current_size="110",
        bunjang_category_id="310100010",  # Stale women's category ID
    )
    assert repaired.gender_target == GenderTarget.KIDS
    assert repaired.category == "아동의류 > 원피스"


def test_label_ocr_uses_brand_gender_and_defaults_to_unisex() -> None:
    kids_facts = extract_label_facts(["BEBE DE PINO", "SIZE 100"])
    assert kids_facts.gender_target == GenderTarget.KIDS

    unisex_facts = extract_label_facts(["NIKE", "SIZE L", "COTTON 100%"])
    assert unisex_facts.gender_target == GenderTarget.UNISEX


def test_helpers_cover_baby_sizes_garments_and_corrupted_categories() -> None:
    assert is_kids_only_garment("애플 자수 바디수트") is True
    assert is_kids_only_garment("베이비 알파카 니트") is False
    assert is_unambiguous_kids_size("80") is True
    assert is_unambiguous_kids_size("90호") is True
    assert is_unambiguous_kids_size("18M") is True
    assert is_unambiguous_kids_size("100") is False
    assert heal_corrupted_category("복 상의 집업 후드", "KIDS") == "아동의류 상의 집업 후드"
    assert heal_corrupted_category("동복 상하의 세트", "MEN") == "상하의 세트"

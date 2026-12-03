"""Pure FruitsFamily mapper tests."""

from __future__ import annotations

import pytest

from nnos.channels.fruits.mapper import map_sku_to_fruits
from nnos.domain.entities import Sku
from nnos.domain.enums import GenderTarget, SkuState


def _sku(
    *,
    size: str = "M",
    category: str = "상의",
    gender: GenderTarget = GenderTarget.MEN,
    brand: str = "Acme",
    title: str = "Blue sweatshirt",
    color: str = "",
) -> Sku:
    return Sku(
        sku_id="sku-fruits",
        sku_code="NN-FRUITS-001",
        content_uid="a" * 64,
        state=SkuState.ANALYZED,
        title=title,
        seo_title="",
        brand=brand,
        size=size,
        category=category,
        gender_target=gender,
        color=color,
        condition_grade="사용감 적음",
        description="상태 좋은 상품",
        base_list_price_krw=25_000,
    )


@pytest.mark.parametrize(
    ("size", "category", "gender", "expected"),
    [
        ("EU 44", "상의", GenderTarget.MEN, "XS"),
        ("EU 56", "아우터", GenderTarget.MEN, "3XL"),
        ("95", "상의", GenderTarget.MEN, "M"),
        ("115", "상의", GenderTarget.MEN, "3XL"),
        ('32"', "하의", GenderTarget.MEN, "L"),
        ("26 inch", "하의", GenderTarget.WOMEN, "S"),
        ("Free", "가방", GenderTarget.UNISEX, "OS"),
    ],
)
def test_size_mapping(
    size: str,
    category: str,
    gender: GenderTarget,
    expected: str,
) -> None:
    result = map_sku_to_fruits(
        _sku(size=size, category=category, gender=gender),
        photos=("front.jpg",),
    )
    assert result["size"] == expected


def test_women_korean_numeric_size_range() -> None:
    mapped = [
        map_sku_to_fruits(
            _sku(size=size, gender=GenderTarget.WOMEN),
            photos=("front.jpg",),
        )["size"]
        for size in ("44", "55", "66", "77", "88")
    ]
    assert mapped == ["XS", "S", "M", "L", "XL"]


def test_brand_name_masks_black_color_and_other_sources_are_checked() -> None:
    masked = map_sku_to_fruits(
        _sku(brand="블랙야크", title="블랙야크 등산 재킷", color=""),
        photos=("front.jpg",),
    )
    assert masked["color_id"] is None

    inferred = map_sku_to_fruits(
        _sku(brand="Acme", title="Acme jacket", color=""),
        photos=("front.jpg",),
        attributes={"color": "네이비"},
    )
    assert inferred["color_id"] == 10


def test_color_is_metadata_only_and_missing_required_fields_are_named() -> None:
    mapped = map_sku_to_fruits(
        _sku(title="Navy Acme sweatshirt", color="Navy"),
        photos=("front.jpg",),
    )
    assert mapped["title"] == "Acme sweatshirt"
    assert mapped["color_id"] == 10

    missing = map_sku_to_fruits(
        _sku(title="Acme sweatshirt", color="", brand=""),
        photos=("front.jpg",),
    )
    assert "색상" in missing["missing_fields"]
    assert "브랜드" in missing["missing_fields"]


def test_bilingual_brand_candidates_and_upload_photo_order_are_preserved() -> None:
    result = map_sku_to_fruits(
        _sku(brand="나이키 / NIKE"),
        photos=("front-studio.jpg", "back.jpg", "tag.jpg"),
    )

    assert result["brand_search_query"] == "NIKE"
    assert result["brand_candidates"][:2] == ["NIKE", "나이키"]
    assert result["photos"] == ["front-studio.jpg", "back.jpg", "tag.jpg"]


def test_measurement_aliases_are_normalized_for_form_payload() -> None:
    sku = _sku()
    from dataclasses import replace

    sku = replace(sku, measurements={"shoulder_cm": 42, "가슴단면": 51, "waist_cm": None})
    result = map_sku_to_fruits(sku, photos=("front-studio.jpg",))
    assert result["measurements"] == {"shoulder": 42, "chest": 51}


def test_jersey_subcategory_preserves_catalog_trailing_space() -> None:
    result = map_sku_to_fruits(
        _sku(category="아우터", title="빈티지 져지"),
        photos=("front.jpg",),
    )
    assert result["category"] == "아우터"
    assert result["subcategory"] == "져지 "


def test_kids_are_blocked_for_manual_review() -> None:
    result = map_sku_to_fruits(
        _sku(gender=GenderTarget.KIDS),
        photos=("front.jpg",),
    )
    assert result["gender"] == ""
    assert result["review_required"] is True
    assert any("아동" in reason for reason in result["review_reasons"])

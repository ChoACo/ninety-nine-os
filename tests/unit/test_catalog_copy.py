from __future__ import annotations

from nnos.domain.catalog_copy import format_ninety_nine_description, protect_vintage_price
from nnos.domain.normalization import remove_title_color_words
from nnos.intelligence.openrouter_client import ensure_korean_catalog_copy
from nnos.orchestrator.intake_pipeline import _catalog_title


def test_title_color_words_are_removed_while_brand_names_are_preserved() -> None:
    assert (
        remove_title_color_words("[L] 블랙야크 블랙 바람막이", "블랙야크")
        == "[L] 블랙야크 바람막이"
    )
    assert remove_title_color_words("[M] BLUE DOG Navy knit", "BLUE DOG") == "[M] BLUE DOG knit"
    title, _ = _catalog_title(
        {"title": "블랙 데님 자켓", "seo_title": "블랙 데님 자켓"},
        brand="블랙야크",
        category="자켓",
        size="L",
        color="블랙",
    )
    assert title == "[L] 블랙야크 데님 자켓"


def test_description_omits_unverified_material_and_measurements() -> None:
    description = format_ninety_nine_description(
        brand="브랜드",
        size="M",
        condition="사용감 적음",
        item_comment=(
            "짧은 기장과 정돈된 어깨선이 돋보입니다. "
            "전면 자수 로고가 빈티지한 무드를 더합니다."
        ),
    )
    assert "Material :" not in description
    assert "Measurements :" not in description
    assert "면 소재" not in description
    assert "울 소재" not in description
    assert "합배송 가능" not in description
    assert "검수 완료" not in description


def test_description_prints_only_confirmed_material_measurements_and_detected_check() -> None:
    description = format_ninety_nine_description(
        brand="브랜드",
        size="M",
        condition="사용감 많음",
        material="면 100%",
        measurements={"length_cm": 68, "chest_cm": 53, "confidence": "low"},
        check="왼쪽 소매에 작은 얼룩이 확인됩니다.",
        item_comment=(
            "드롭 숄더 실루엣과 촘촘한 스티치가 돋보입니다. "
            "전면 로고 배치가 균형을 잡아줍니다."
        ),
    )
    assert "• Material : 면 100%" in description
    assert "• Measurements : 가슴단면 53cm / 총장 68cm" in description
    assert "• Check : 왼쪽 소매에 작은 얼룩이 확인됩니다." in description
    assert "합배송 가능" not in description
    assert "검수 완료" not in description


def test_ai_measurements_are_discarded_and_only_explicit_manual_values_print() -> None:
    ai_data = ensure_korean_catalog_copy(
        {
            "measurements": {"chest_cm": 99, "length_cm": 88},
            "measurement_source": "tape_measure",
        }
    )
    assert ai_data["measurements"] is None
    assert ai_data["measurement_source"] == "none"
    description = format_ninety_nine_description(
        brand="브랜드",
        size="M",
        condition="사용감 적음",
        measurements=ai_data["measurements"],
        item_comment=(
            "사진에서 확인되는 카라와 단추 디테일이 돋보입니다. "
            "정돈된 실루엣이 인상적입니다."
        ),
    )
    assert "Measurements" not in description
    manual = format_ninety_nine_description(
        brand="브랜드",
        size="M",
        condition="사용감 적음",
        measurements={"chest_cm": 51},
        item_comment=(
            "사진에서 확인되는 카라와 단추 디테일이 돋보입니다. "
            "정돈된 실루엣이 인상적입니다."
        ),
    )
    assert "• Measurements : 가슴단면 51cm" in manual


def test_forbidden_model_and_notice_copy_is_filtered_and_styling_is_added() -> None:
    description = format_ninety_nine_description(
        brand="럭키슈에뜨",
        size="M",
        condition="사용감 적음",
        item_comment=(
            "사진 속 모델은 옷을 착용하고 있습니다. "
            "둥근 카라와 프릴 디테일이 사진에서 확인됩니다. "
            "2010년대 제품으로 보입니다."
        ),
        styling_comment="데님 팬츠와 로퍼를 매치해 단정하게 연출할 수 있습니다.",
    )
    item_comment = description.split("[ ITEM COMMENT ]", 1)[1].split("[ STYLING ]", 1)[0]
    assert "사진 속 모델은" not in item_comment
    assert "2010년대" not in item_comment
    assert "[ STYLING ]\n데님 팬츠와 로퍼" in description
    assert "사진상으로 확인되는 부분은 없으나" not in description
    assert "중고 의류 특성상 사용감이 있을 수 있습니다" not in description


def test_description_wrapping_is_idempotent_and_vintage_signal_is_editorialized() -> None:
    values = {
        "brand": "브랜드",
        "size": "L",
        "condition": "사용감 적음",
        "item_comment": "아카이브 라벨과 절개 디테일이 돋보입니다. 차분한 실루엣이 인상적입니다.",
        "vintage_tier": "semi_vintage",
        "vintage_signals": ["Made in Japan", "구형 목택"],
    }
    once = format_ninety_nine_description(**values)
    twice = format_ninety_nine_description(**{**values, "item_comment": once})
    assert twice == once
    assert once.count("[ NINETY-NINE VINTAGE ]") == 1
    assert once.count("[ NOTICE ]") == 1
    assert "Made in Japan" in once


def test_semi_vintage_and_archive_prices_have_code_level_floors() -> None:
    assert protect_vintage_price(12_000, "semi_vintage") == 30_000
    assert protect_vintage_price(12_000, "archive") == 50_000
    assert protect_vintage_price(45_000, "semi_vintage") == 45_000
    assert protect_vintage_price(12_000, "standard") == 12_000

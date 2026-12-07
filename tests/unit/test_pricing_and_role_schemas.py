from __future__ import annotations

import json
from decimal import Decimal

import pytest

from nnos.budget import (
    DEGRADED_80_ROLE_MODELS,
    NORMAL_ROLE_MODELS,
    VALID_ROLES,
    compute_token_cost_micro_usd,
    get_model_pricing,
    resolve_role_model,
    usd_to_micro_usd,
)
from nnos.domain.enums import BudgetMode
from nnos.intelligence import role_schema, validate_against_schema
from nnos.intelligence.openrouter_client import (
    INTAKE_CATALOG_PROMPT,
    KOREAN_COPY_REQUIREMENT,
    _parse_strict_completion,
    ensure_korean_catalog_copy,
)


def test_all_curated_roles_step_down_to_strictly_cheaper_degraded_models() -> None:
    assert len(VALID_ROLES) == 7
    for role in VALID_ROLES:
        normal_model = resolve_role_model(role, BudgetMode.NORMAL)
        degraded_model = resolve_role_model(role, BudgetMode.DEGRADED_80)
        assert normal_model == NORMAL_ROLE_MODELS[role]
        assert degraded_model == DEGRADED_80_ROLE_MODELS[role]
        assert normal_model != degraded_model

        normal_pricing = get_model_pricing(normal_model)
        degraded_pricing = get_model_pricing(degraded_model)
        assert degraded_pricing.input_micro_usd_per_1m < normal_pricing.input_micro_usd_per_1m
        assert degraded_pricing.output_micro_usd_per_1m < normal_pricing.output_micro_usd_per_1m


def test_intake_writer_uses_gemini_lite_and_anchor_escalates_to_flash() -> None:
    assert resolve_role_model("writing", BudgetMode.NORMAL) == "google/gemini-2.5-flash-lite"
    assert resolve_role_model("anchor", BudgetMode.NORMAL) == "google/gemini-2.5-flash"
    assert "목택" in INTAKE_CATALOG_PROMPT
    assert "LG패션" in INTAKE_CATALOG_PROMPT
    assert "삼성물산" in INTAKE_CATALOG_PROMPT
    assert "668개 공식 번개장터" in INTAKE_CATALOG_PROMPT
    assert "중고 시세" in INTAKE_CATALOG_PROMPT
    assert "[사이즈] 브랜드 핵심 디테일/패턴 아이템" in INTAKE_CATALOG_PROMPT
    assert "외관으로 추정한 유명 브랜드" in INTAKE_CATALOG_PROMPT
    assert "gender_target은 반드시 KIDS" in INTAKE_CATALOG_PROMPT
    assert "판독할 수 없으면" in INTAKE_CATALOG_PROMPT
    assert "색상 단어는 절대" in KOREAN_COPY_REQUIREMENT


def test_writing_parser_enforces_youth_and_unreadable_label_guardrails() -> None:
    parsed, _ = _parse_strict_completion(
        {
            "choices": [
                {
                    "message": {
                        "content": json.dumps(
                            {
                                    "brand": "JILL STUART",
                                    "model_line": "",
                                    "style_code": "",
                                    "gender_target": "UNISEX",
                                "category": "코트",
                                "title": "체크 코트",
                                "size": "XL 13-15Y",
                                "size_source": "neck_tag",
                                "color": "",
                                "vintage_era": "",
                                "material": "",
                                "measurements": None,
                                "measurement_source": "none",
                                "item_comment": "체크 패턴이 보이는 코트입니다.",
                                "styling": "셔츠와 함께 입기 좋습니다.",
                                "vintage_tier": "standard",
                                "vintage_signals": [],
                                "condition": "사용감 적음",
                                "condition_notes": "목택이 훼손되어 브랜드 글자 판독 불가",
                                "visual_condition_grade": "A",
                                "condition_signals": [],
                                "garment_season": "ALL_SEASON",
                                "market_tier": "MAINSTREAM",
                                "features": [],
                                "seo_title": "체크 코트",
                                "description": "체크 패턴이 돋보이는 코트입니다.",
                                "hashtags": [],
                                "search_keywords": ["코트"],
                                "clean_search_query": "코트",
                                "ai_suggested_price": 30_000,
                                "design_appeal": "MEDIUM",
                            }
                        )
                    }
                }
            ]
        },
        role="writing",
    )

    assert parsed["gender_target"] == "KIDS"
    assert parsed["brand"] == "노브랜드"
    assert parsed["rarity_class"] == "CHEAP_NOBRAND"


def test_integer_micro_usd_cost_and_decimal_conversion() -> None:
    assert compute_token_cost_micro_usd(
        "openai/gpt-4o-mini",
        prompt_tokens=0,
        completion_tokens=0,
    ) == 0
    # 1 single input token must round up to 1 micro_usd, never 0
    assert compute_token_cost_micro_usd(
        "openai/gpt-4o-mini",
        prompt_tokens=1,
        completion_tokens=0,
    ) == 1
    # Snapshot-suffixed model IDs resolve to base pricing
    assert compute_token_cost_micro_usd(
        "openai/gpt-4o-mini-2024-07-18",
        prompt_tokens=1_000_000,
        completion_tokens=1_000_000,
    ) == 750_000

    assert usd_to_micro_usd("0.000125") == 125
    assert usd_to_micro_usd(Decimal("5.00")) == 5_000_000
    assert usd_to_micro_usd("0.0000001") == 1  # ceiling to 1 micro_usd
    assert usd_to_micro_usd(0) == 0

    with pytest.raises(ValueError):
        usd_to_micro_usd("-0.01")


def test_all_seven_role_schemas_are_strict_and_valid() -> None:
    for role in VALID_ROLES:
        schema = role_schema(role)
        assert schema["type"] == "object"
        assert schema["additionalProperties"] is False
        assert isinstance(schema["required"], list)
        assert len(schema["required"]) >= 1

    # Verify vision vs anchor distinction and band's size_evidence requirement
    vision_props = role_schema("vision")["properties"]
    anchor_props = role_schema("anchor")["properties"]
    band_props = role_schema("band")["properties"]
    writing_props = role_schema("writing")["properties"]

    assert "brand_candidate" in vision_props
    assert "needs_anchor" in vision_props
    assert "brand" in anchor_props
    assert "brand_evidence" in anchor_props
    assert set(band_props) == {"brand", "size", "size_evidence", "category"}
    assert {
        "model_line",
        "style_code",
        "material",
        "measurements",
        "item_comment",
        "styling",
        "vintage_tier",
        "vintage_signals",
        "rarity_class",
        "visual_condition_grade",
        "condition_signals",
        "garment_season",
        "market_tier",
    } <= set(writing_props)
    assert writing_props["visual_condition_grade"]["enum"] == ["S", "A+", "A", "B", "C"]
    assert writing_props["rarity_class"]["enum"] == [
        "CHEAP_NOBRAND",
        "STANDARD",
        "MANIAC_VINTAGE",
    ]
    assert writing_props["condition_signals"]["maxItems"] == 3
    assert {"size_source", "measurement_source"} <= set(writing_props)
    assert writing_props["size_source"]["enum"] == [
        "neck_tag",
        "care_tag",
        "garment_print",
        "none",
    ]
    assert writing_props["measurement_source"]["enum"] == [
        "tape_measure",
        "printed_size_chart",
        "none",
    ]
    assert writing_props["vintage_tier"]["enum"] == ["standard", "semi_vintage", "archive"]

    validate_against_schema(
        {
            "condition": "사용감 적음",
            "condition_notes": "소매 끝 미세 보풀 외 양호",
            "new_verified": False,
        },
        role_schema("condition"),
    )
    with pytest.raises(ValueError, match="unexpected properties"):
        validate_against_schema(
            {
                "condition": "사용감 적음",
                "condition_notes": "양호",
                "new_verified": False,
                "extra": 1,
            },
            role_schema("condition"),
        )


def test_english_catalog_copy_uses_safe_korean_fallbacks() -> None:
    data = ensure_korean_catalog_copy(
        {
            "brand": "Acme",
            "size": "XL",
            "title": "Vintage oversized cotton jacket for everyday wear",
            "seo_title": "Classic Acme jacket",
            "category": "Jacket",
            "condition_notes": "Looks good with light signs of wear",
            "description": "A versatile jacket made from premium cotton.",
        }
    )

    assert data["title"] == "Acme XL 중고 의류"
    assert data["seo_title"] == "Acme XL 중고 의류"
    assert data["category"] == "의류"
    assert "사진에서 확인되는" in data["condition_notes"]
    assert "중고 상품입니다" in data["description"]
    assert "영문 문장 출력은 절대 금지한다" in KOREAN_COPY_REQUIREMENT

"""Role JSON schemas, strict validation, and Korean catalog copy sanitization."""

from __future__ import annotations

import copy
import json
import re
from collections.abc import Mapping, Sequence
from decimal import Decimal
from typing import Any

from nnos.budget.pricing_table import validate_role
from nnos.domain.normalization import remove_title_color_words

MEASUREMENT_KEYS: tuple[str, ...] = (
    "shoulder_cm",
    "chest_cm",
    "sleeve_cm",
    "length_cm",
    "waist_cm",
)

STANDARD_SHOT_TYPES: tuple[str, ...] = (
    "FRONT",
    "BACK",
    "UPPER",
    "DETAIL",
    "DEFECT",
    "TAG",
    "CARE_LABEL",
    "ETC",
)

PRODUCT_ANALYSIS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "brand": {"type": "string"},
        "model_line": {"type": "string", "maxLength": 120},
        "style_code": {"type": "string", "maxLength": 80},
        "gender_target": {
            "type": "string",
            "enum": ["MEN", "WOMEN", "KIDS", "UNISEX"],
        },
        "category": {"type": "string"},
        "title": {"type": "string", "maxLength": 80},
        "size": {"type": "string"},
        "size_source": {
            "type": "string",
            "enum": ["neck_tag", "care_tag", "garment_print", "none"],
        },
        "color": {"type": "string", "maxLength": 40},
        "vintage_era": {"type": "string"},
        "material": {"type": "string"},
        "measurements": {
            "type": ["object", "null"],
            "additionalProperties": False,
            "properties": {
                **{key: {"type": ["number", "null"]} for key in MEASUREMENT_KEYS},
            },
            "required": list(MEASUREMENT_KEYS),
        },
        "measurement_source": {
            "type": "string",
            "enum": ["tape_measure", "printed_size_chart", "none"],
        },
        "item_comment": {"type": "string", "maxLength": 600},
        "styling": {"type": "string", "maxLength": 400},
        "vintage_tier": {"type": "string", "enum": ["standard", "semi_vintage", "archive"]},
        "vintage_signals": {"type": "array", "items": {"type": "string"}, "maxItems": 8},
        "rarity_class": {
            "type": "string",
            "enum": ["CHEAP_NOBRAND", "STANDARD", "MANIAC_VINTAGE"],
        },
        "condition": {
            "type": "string",
            "enum": ["새상품", "사용감 없음", "사용감 적음", "사용감 많음", "확인 필요"],
        },
        "condition_notes": {"type": "string"},
        "visual_condition_grade": {
            "type": "string",
            "enum": ["S", "A+", "A", "B", "C"],
        },
        "condition_signals": {
            "type": "array",
            "items": {"type": "string", "maxLength": 80},
            "maxItems": 3,
        },
        "garment_season": {
            "type": "string",
            "enum": ["SPRING_FALL", "SUMMER", "WINTER", "ALL_SEASON"],
        },
        "market_tier": {
            "type": "string",
            "enum": ["NON_MAINSTREAM", "MAINSTREAM", "HIGH_END"],
        },
        "features": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 8,
        },
        "seo_title": {"type": "string", "maxLength": 40},
        "description": {"type": "string", "minLength": 10, "maxLength": 2000},
        "hashtags": {
            "type": "array",
            "items": {"type": "string"},
        },
        "search_keywords": {
            "type": "array",
            "items": {"type": "string"},
            "minItems": 1,
            "maxItems": 5,
        },
        "clean_search_query": {"type": "string"},
        "ai_suggested_price": {
            "type": "integer",
            "minimum": 0,
            "maximum": 100_000_000,
        },
        "design_appeal": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    },
    "required": [
        "brand",
        "model_line",
        "style_code",
        "gender_target",
        "category",
        "title",
        "size",
        "size_source",
        "color",
        "vintage_era",
        "material",
        "measurements",
        "measurement_source",
        "item_comment",
        "styling",
        "vintage_tier",
        "vintage_signals",
        "rarity_class",
        "condition",
        "condition_notes",
        "visual_condition_grade",
        "condition_signals",
        "garment_season",
        "market_tier",
        "features",
        "seo_title",
        "description",
        "hashtags",
        "search_keywords",
        "clean_search_query",
        "ai_suggested_price",
        "design_appeal",
    ],
}

WEB_MARKET_ANCHOR_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "retail_price_krw": {"type": ["integer", "null"], "minimum": 0},
        "resale_new_krw": {"type": ["integer", "null"], "minimum": 0},
        "used_low_krw": {"type": ["integer", "null"], "minimum": 0},
        "used_mid_krw": {"type": ["integer", "null"], "minimum": 0},
        "used_high_krw": {"type": ["integer", "null"], "minimum": 0},
        "matched_model_name": {"type": "string", "maxLength": 180},
        "sources": {
            "type": "array",
            "maxItems": 5,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "title": {"type": "string", "maxLength": 160},
                    "url": {"type": "string", "maxLength": 2_000},
                },
                "required": ["title", "url"],
            },
        },
        "confidence": {"type": "string", "enum": ["HIGH", "MEDIUM", "LOW"]},
    },
    "required": [
        "retail_price_krw",
        "resale_new_krw",
        "used_low_krw",
        "used_mid_krw",
        "used_high_krw",
        "matched_model_name",
        "sources",
        "confidence",
    ],
}


def role_schema(role: str) -> dict[str, Any]:
    """Return the strict JSON Schema for a curated role (ported from ``ai_routing.py``)."""
    validated = validate_role(role)

    if validated == "band":
        properties: dict[str, Any] = {
            name: {"type": "string"}
            for name in ("brand", "size", "size_evidence", "category")
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties),
        }

    if validated == "writing":
        return copy.deepcopy(PRODUCT_ANALYSIS_SCHEMA)

    if validated == "condition":
        properties = {
            "condition": {
                "type": "string",
                "enum": ["새상품", "사용감 없음", "사용감 적음", "사용감 많음"],
            },
            "condition_notes": {"type": "string"},
            "new_verified": {"type": "boolean"},
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties),
        }

    if validated == "research":
        properties = {
            "listings": {
                "type": "array",
                "maxItems": 8,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "title": {"type": "string"},
                        "price": {"type": "integer"},
                        "url": {"type": "string"},
                    },
                    "required": ["title", "price", "url"],
                },
            }
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": properties,
            "required": list(properties),
        }

    if validated == "grouping":
        item_properties: dict[str, Any] = {
            "index": {"type": "integer", "minimum": 0},
            "shot_type": {"type": "string", "enum": list(STANDARD_SHOT_TYPES)},
            "confidence": {"type": "number", "minimum": 0, "maximum": 1},
            "defect_kind": {
                "type": "string",
                "enum": ["NONE", "HOLE", "TEAR", "STAIN", "BROKEN_PART"],
            },
            "defect_evidence": {"type": "string", "maxLength": 120},
            "rotation_degrees": {"type": "integer", "enum": [0, 90, 180, 270]},
            "rotation_confidence": {"type": "number", "minimum": 0, "maximum": 1},
        }
        return {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": item_properties,
                        "required": list(item_properties),
                    },
                }
            },
            "required": ["results"],
        }

    # "vision" or "anchor"
    names = ["size", "size_evidence", "category", "material", "condition_notes", "color"]
    names += ["brand_candidate"] if validated == "vision" else ["brand", "brand_evidence"]
    properties = {name: {"type": "string"} for name in names}
    properties.update(
        {
            "gender_target": {
                "type": "string",
                "enum": ["MEN", "WOMEN", "KIDS", "UNISEX"],
            },
            "condition": {
                "type": "string",
                "enum": ["새상품", "사용감 없음", "사용감 적음", "사용감 많음", "확인 필요"],
            },
            "features": {
                "type": "array",
                "items": {"type": "string"},
                "maxItems": 8,
            },
        }
    )
    if validated == "vision":
        properties.update(
            {
                "brand_confidence": {
                    "type": "string",
                    "enum": ["high", "medium", "low"],
                },
                "needs_anchor": {"type": "boolean"},
                "needs_details": {"type": "boolean"},
            }
        )
    return {
        "type": "object",
        "additionalProperties": False,
        "properties": properties,
        "required": list(properties),
    }


def _matches_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "null":
        return value is None
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return isinstance(value, int | float) and not isinstance(value, bool)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "object":
        return isinstance(value, dict)
    return False


def validate_against_schema(value: Any, schema: Mapping[str, Any], path: str = "$") -> None:
    """Strictly validate ``value`` against the subset of JSON Schema used by role schemas."""
    raw_type = schema.get("type")
    if isinstance(raw_type, str):
        allowed_types = [raw_type]
    elif isinstance(raw_type, list):
        allowed_types = [str(t) for t in raw_type]
    else:
        allowed_types = []

    if allowed_types and not any(_matches_json_type(value, t) for t in allowed_types):
        raise ValueError(f"{path}: expected type {allowed_types}, got {type(value).__name__}")

    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path}: value {value!r} not in enum {schema['enum']}")

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise ValueError(f"{path}: string shorter than minLength={schema['minLength']}")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise ValueError(f"{path}: string longer than maxLength={schema['maxLength']}")

    if isinstance(value, int | float) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ValueError(f"{path}: value {value} < minimum={schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise ValueError(f"{path}: value {value} > maximum={schema['maximum']}")

    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise ValueError(f"{path}: array shorter than minItems={schema['minItems']}")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise ValueError(f"{path}: array longer than maxItems={schema['maxItems']}")
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for idx, elem in enumerate(value):
                validate_against_schema(elem, item_schema, f"{path}[{idx}]")

    if isinstance(value, dict):
        required = schema.get("required", [])
        for req_key in required:
            if req_key not in value:
                raise ValueError(f"{path}: missing required key {req_key!r}")
        properties = schema.get("properties", {})
        if schema.get("additionalProperties") is False and isinstance(properties, Mapping):
            unknown = set(value) - set(properties)
            if unknown:
                raise ValueError(f"{path}: unexpected properties {sorted(unknown)}")
        if isinstance(properties, Mapping):
            for prop_key, prop_val in value.items():
                prop_schema = properties.get(prop_key)
                if isinstance(prop_schema, Mapping):
                    validate_against_schema(prop_val, prop_schema, f"{path}.{prop_key}")


def _extract_usage(
    response: Mapping[str, Any],
) -> tuple[int, int, str | int | Decimal | float | None]:
    """Extract ``(prompt_tokens, completion_tokens, provider_cost_usd)`` from response."""
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        return 0, 0, None
    prompt_tokens = max(0, int(usage.get("prompt_tokens") or 0))
    completion_tokens = max(0, int(usage.get("completion_tokens") or 0))
    raw_cost = usage.get("cost") if usage.get("cost") is not None else usage.get("total_cost")
    if isinstance(raw_cost, str | int | Decimal | float) and not isinstance(raw_cost, bool):
        return prompt_tokens, completion_tokens, raw_cost
    return prompt_tokens, completion_tokens, None


def _normalize_visual_condition_fields(data: Mapping[str, Any]) -> dict[str, Any]:
    """Bound structured condition, season, and tier output to known values."""
    normalized = dict(data)
    condition_to_grade = {
        "새상품": "S",
        "사용감 없음": "A+",
        "사용감 적음": "A",
        "사용감 많음": "B",
    }
    valid_grades = {"S", "A+", "A", "B", "C"}
    raw_grade = str(normalized.get("visual_condition_grade") or "").strip().upper()
    condition = str(normalized.get("condition") or "").strip()
    grade = (
        raw_grade
        if raw_grade in valid_grades
        else condition_to_grade.get(condition, "A")
    )
    normalized["visual_condition_grade"] = grade
    if condition not in {"새상품", "사용감 없음", "사용감 적음", "사용감 많음"}:
        normalized["condition"] = {
            "S": "사용감 없음",
            "A+": "사용감 없음",
            "A": "사용감 적음",
            "B": "사용감 많음",
            "C": "사용감 많음",
        }[grade]

    raw_signals = normalized.get("condition_signals")
    signals: list[str] = []
    if isinstance(raw_signals, list):
        for signal in raw_signals:
            text = re.sub(r"\s+", " ", str(signal or "")).strip()[:80]
            if text and _is_korean_dominant(text):
                signals.append(text)
            if len(signals) == 3:
                break
    normalized["condition_signals"] = signals

    season = str(normalized.get("garment_season") or "").strip().upper()
    normalized["garment_season"] = (
        season
        if season in {"SPRING_FALL", "SUMMER", "WINTER", "ALL_SEASON"}
        else "ALL_SEASON"
    )
    market_tier = str(normalized.get("market_tier") or "").strip().upper()
    normalized["market_tier"] = (
        market_tier
        if market_tier in {"NON_MAINSTREAM", "MAINSTREAM", "HIGH_END"}
        else "MAINSTREAM"
    )
    return normalized


def _parse_strict_completion(
    response: Mapping[str, Any],
    *,
    role: str,
    response_schema: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], tuple[dict[str, Any], ...]]:
    """Parse and schema-validate the OpenRouter completion payload."""
    choices = response.get("choices")
    if not isinstance(choices, Sequence) or not choices:
        raise ValueError("missing choices in OpenRouter response")
    choice = choices[0]
    if not isinstance(choice, Mapping):
        raise ValueError("choice[0] is not a JSON object")
    if choice.get("finish_reason") == "length":
        raise ValueError("output token limit reached")

    message = choice.get("message")
    if not isinstance(message, Mapping):
        raise ValueError("choice[0].message is not a JSON object")

    raw_content = message.get("content")
    if isinstance(raw_content, Sequence) and not isinstance(raw_content, str):
        content_text = "".join(
            str(part.get("text", "")) for part in raw_content if isinstance(part, Mapping)
        )
    else:
        content_text = str(raw_content or "")

    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content_text.strip())
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict) or not parsed:
        raise ValueError("nonempty JSON object required")

    if validate_role(role) == "writing":
        # Older cached/provider responses without provenance are treated as having
        # no evidence. Never infer provenance from the generated values themselves.
        parsed.setdefault("size_source", "none")
        parsed.setdefault("measurement_source", "none")
        parsed.setdefault("styling", "")
        parsed.setdefault("visual_condition_grade", "A")
        parsed.setdefault("condition_signals", [])
        parsed.setdefault("garment_season", "ALL_SEASON")
        parsed.setdefault("market_tier", "MAINSTREAM")
        parsed.setdefault("vintage_signals", [])
        parsed.setdefault("rarity_class", "STANDARD")
        from nnos.domain.gender_taxonomy import (
            classify_brand_gender,
            is_kids_only_garment,
            is_unambiguous_kids_size,
        )

        size_evidence = " ".join(
            str(parsed.get(key) or "")
            for key in ("size", "title", "clean_search_query", "category")
        )
        brand_gender = classify_brand_gender(parsed.get("brand"), size_evidence)
        youth_marker = re.search(
            r"(?<![A-Z0-9])(?:YRS?|\d{1,2}\s*-\s*\d{1,2}\s*Y|"
            r"\d{3}\s*-\s*\d{3}\s*CM|"
            r"(?:60|65|70|75|80|85|90|95|100|110|120|130|140|150|160|170)\s*호|"
            r"BOYS|GIRLS|YOUTH|JUNIOR|KIDS)"
            r"(?![A-Z0-9])",
            size_evidence.upper(),
        )
        if (
            youth_marker is not None
            or brand_gender == "KIDS"
            or is_kids_only_garment(size_evidence)
            or is_unambiguous_kids_size(parsed.get("size"), size_evidence)
        ):
            parsed["gender_target"] = "KIDS"
        elif brand_gender in {"WOMEN", "MEN"} and str(
            parsed.get("gender_target") or ""
        ).upper() not in {"KIDS", "WOMEN", "MEN"}:
            parsed["gender_target"] = brand_gender
        label_condition_evidence = " ".join(
            str(parsed.get(key) or "")
            for key in ("condition_notes", "item_comment", "description")
        )
        if re.search(
            r"(?:목|브랜드)?택.{0,12}(?:찢어|찢김|훼손).{0,12}"
            r"(?:판독\s*불가|읽을\s*수\s*없|글자.{0,5}(?:안\s*보|확인\s*불가))",
            label_condition_evidence,
            flags=re.IGNORECASE,
        ):
            parsed["brand"] = "노브랜드"
        brand_key = re.sub(r"[^0-9A-Z가-힣]", "", str(parsed.get("brand") or "").upper())
        generic_brand_keys = {
            re.sub(r"[^0-9A-Z가-힣]", "", value.upper())
            for value in ("", "노브랜드", "보세", "빈티지", "기타")
        }
        signals = parsed.get("vintage_signals")
        has_physical_signals = isinstance(signals, list) and any(
            isinstance(signal, str) and signal.strip() for signal in signals
        )
        rarity = str(parsed.get("rarity_class") or "STANDARD").strip().upper()
        if brand_key in generic_brand_keys and not has_physical_signals:
            parsed["rarity_class"] = "CHEAP_NOBRAND"
        elif rarity in {"CHEAP_NOBRAND", "STANDARD", "MANIAC_VINTAGE"}:
            parsed["rarity_class"] = rarity
        else:
            parsed["rarity_class"] = "STANDARD"
        parsed = _normalize_visual_condition_fields(parsed)

    validate_against_schema(parsed, response_schema or role_schema(role))
    if role in {"vision", "anchor", "writing"}:
        parsed = ensure_korean_catalog_copy(parsed)

    raw_annotations = message.get("annotations")
    annotations: tuple[dict[str, Any], ...] = ()
    if isinstance(raw_annotations, Sequence) and not isinstance(raw_annotations, str):
        annotations = tuple(dict(item) for item in raw_annotations if isinstance(item, Mapping))
    return parsed, annotations


def _is_korean_dominant(value: str) -> bool:
    """Reject English prose while tolerating brand and size tokens."""
    hangul_count = sum("\uac00" <= char <= "\ud7a3" for char in value)
    latin_count = sum(("a" <= char.casefold() <= "z") for char in value)
    letter_count = hangul_count + latin_count
    return hangul_count >= 2 and letter_count > 0 and hangul_count / letter_count >= 0.25


def _remove_forbidden_copy(value: object) -> str:
    text = re.sub(r"\s+", " ", str(value or "")).strip()
    prohibited = (
        r"모델|사진상으로\s*확인되는\s*부분은\s*없으나|"
        r"중고\s*의류\s*특성상\s*사용감이\s*있을\s*수\s*있습니다|(?:19|20)\d{2}\s*년대"
    )
    return re.sub(
        rf"[^.!?。]*?(?:{prohibited})[^.!?。]*[.!?。]?", " ", text, flags=re.IGNORECASE
    ).strip()


_PROMPT_ECHO_PHRASE_RE = re.compile(
    r"(?:핵심\s*디테일\s*/\s*패턴\s*아이템"
    r"|핵심\s*디테일\s*아이템"
    r"|핵심\s*디테일\s*/\s*패턴"
    r"|핵심\s*디테일"
    r"|디테일\s*/\s*패턴\s*아이템"
    r"|디테일\s*아이템"
    r"|패턴\s*아이템)",
    flags=re.IGNORECASE,
)
_EMPTY_MODEL_LINE_TOKENS: frozenset[str] = frozenset(
    {"", "-", "n/a", "na", "none", "null", "없음", "미상", "미확인", "확인 필요", "확인필요"}
)


def _strip_prompt_echo_phrases(value: object) -> str:
    cleaned = _PROMPT_ECHO_PHRASE_RE.sub(" ", str(value or ""))
    return re.sub(r"\s+", " ", cleaned).strip(" /-,")


def _sanitize_model_line(value: object) -> str:
    cleaned = _strip_prompt_echo_phrases(value)
    if cleaned.casefold() in _EMPTY_MODEL_LINE_TOKENS:
        return ""
    return cleaned


def _is_thinking_vision_model(model_id: str) -> bool:
    base = model_id.strip().split(":", 1)[0].casefold()
    return base.startswith("google/gemini-2.5-flash") and "flash-lite" not in base


def ensure_korean_catalog_copy(data: Mapping[str, Any]) -> dict[str, Any]:
    """Replace English-dominant catalog copy with conservative Korean fallbacks."""
    normalized = dict(data)
    brand = str(normalized.get("brand") or "").strip()
    size = str(normalized.get("size") or "").strip()
    identity = " ".join(part for part in (brand, size) if part)
    safe_title = f"{identity} 중고 의류".strip()

    if "category" in normalized and not _is_korean_dominant(str(normalized["category"])):
        normalized["category"] = "의류"
    if "condition_notes" in normalized and not _is_korean_dominant(
        str(normalized["condition_notes"])
    ):
        normalized["condition_notes"] = (
            "사진에서 확인되는 범위의 상태입니다. 세부 상태는 등록된 사진을 참고해 주세요."
        )
    if "model_line" in normalized:
        normalized["model_line"] = _sanitize_model_line(normalized.get("model_line"))
    for key in ("title", "seo_title"):
        if key in normalized:
            cleaned_title = _strip_prompt_echo_phrases(normalized[key])
            normalized[key] = cleaned_title if cleaned_title else safe_title
        if key in normalized and not _is_korean_dominant(str(normalized[key])):
            normalized[key] = safe_title
        if key in normalized:
            normalized[key] = remove_title_color_words(normalized[key], brand)
    if "description" in normalized and not _is_korean_dominant(
        str(normalized["description"])
    ):
        normalized["description"] = (
            f"{normalized.get('category') or '의류'} 중고 상품입니다. "
            "사진에서 확인되는 디자인과 색감을 참고해 주세요. "
            "실측 및 세부 상태는 등록된 사진과 정보를 확인해 주세요."
        )
    if "item_comment" in normalized and not _is_korean_dominant(
        str(normalized["item_comment"])
    ):
        normalized["item_comment"] = (
            "사진에서 확인되는 실루엣과 봉제 디테일을 중심으로 구성했습니다. "
            "실제 디테일은 등록 사진에서 확인해 주세요."
        )
    if "item_comment" in normalized:
        normalized["item_comment"] = _remove_forbidden_copy(normalized["item_comment"])
        if not normalized["item_comment"]:
            normalized["item_comment"] = (
                "사진에서 실제로 보이는 실루엣과 패턴이 돋보입니다. "
                "카라와 봉제 디테일이 아이템의 인상을 정돈합니다."
            )
    if "styling" in normalized and not _is_korean_dominant(str(normalized["styling"])):
        normalized["styling"] = "데님 팬츠와 심플한 이너를 매치하면 디테일이 자연스럽게 살아납니다."
    if "styling" in normalized:
        normalized["styling"] = _remove_forbidden_copy(normalized["styling"])
        if not normalized["styling"]:
            normalized["styling"] = (
                "데님 팬츠와 심플한 이너를 매치해 균형 있는 코디를 완성해 보세요."
            )
    # Writing analysis has no physical measurement tool. Ignore even schema-valid
    # AI values here; only explicit studio edits may be used downstream.
    if "measurements" in normalized:
        normalized["measurements"] = None
        normalized["measurement_source"] = "none"
    if "visual_condition_grade" in normalized or "condition_signals" in normalized:
        normalized = _normalize_visual_condition_fields(normalized)
    return normalized


def _estimate_prompt_tokens(prompt: str, reference_count: int = 0) -> int:
    """Rough conservative token estimate for pre-flight reservation."""
    # Korean/JSON text averages ~1 token per 2-3 chars; keep a safe floor of 128 tokens.
    char_estimate = max(128, (len(prompt) + 2) // 2)
    return char_estimate + (reference_count * 320)

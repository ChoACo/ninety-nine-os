"""Role-to-model routing and integer ``micro_usd`` pricing table (Layer 1).

All monetary rates and cost calculations use integer ``micro_usd`` exclusively
(``$1.00 = 1_000_000 micro_usd``) with zero binary floating-point arithmetic.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Literal

from nnos.domain.enums import BudgetBucket, BudgetMode

AiRole = Literal[
    "grouping",
    "vision",
    "anchor",
    "condition",
    "writing",
    "band",
    "research",
]

VALID_ROLES: tuple[AiRole, ...] = (
    "grouping",
    "vision",
    "anchor",
    "condition",
    "writing",
    "band",
    "research",
)

MICRO_USD_PER_USD: int = 1_000_000
TOKENS_PER_MILLION: int = 1_000_000

WEEKLY_BUCKET_LIMIT_MICRO_USD: int = 5_000_000  # $5.00 per bucket ($10.00 total)
DEGRADED_80_THRESHOLD_MICRO_USD: int = 4_000_000  # 80% of $5.00 = $4.00

TOKENS_PER_IMAGE_ESTIMATE: int = 280
WEB_PLUGIN_SURCHARGE_MICRO_USD: int = 20_000  # $0.02 conservative surcharge for web plugin

NORMAL_FAILOVER_MODEL: str = "openai/gpt-4.1-nano"
DEGRADED_80_FAILOVER_MODEL: str = "openai/gpt-4.1-nano"

_DATE_SUFFIX_RE = re.compile(r"-\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True, slots=True)
class ModelPricing:
    """Per-1M-token input/output rates in integer ``micro_usd``."""

    model_id: str
    input_micro_usd_per_1m: int
    output_micro_usd_per_1m: int

    def __post_init__(self) -> None:
        if self.input_micro_usd_per_1m < 0 or self.output_micro_usd_per_1m < 0:
            raise ValueError("ModelPricing rates must be non-negative micro_usd integers")


# Curated standard role models (NORMAL mode < 80% bucket utilization)
NORMAL_ROLE_MODELS: Mapping[str, str] = {
    "grouping": "google/gemini-2.5-flash-lite",
    "vision": "google/gemini-2.5-flash-lite",
    "anchor": "google/gemini-2.5-flash",
    "condition": "google/gemini-2.5-flash-lite",
    "writing": "google/gemini-2.5-flash-lite",
    "band": "google/gemini-2.5-flash-lite",
    "research": "google/gemini-2.5-flash",
}

# Curated ultra-low-cost role models forced at >= 80% bucket utilization (DEGRADED_80)
DEGRADED_80_ROLE_MODELS: Mapping[str, str] = {
    "grouping": "google/gemini-2.0-flash-lite-001",
    "vision": "google/gemini-2.0-flash-lite-001",
    "anchor": "google/gemini-2.5-flash-lite",
    "condition": "google/gemini-2.0-flash-lite-001",
    "writing": "google/gemini-2.0-flash-lite-001",
    "band": "google/gemini-2.0-flash-lite-001",
    "research": "google/gemini-2.5-flash-lite",
}

# Default weekly bucket assignment per role (callers may override explicitly)
ROLE_DEFAULT_BUCKETS: Mapping[str, BudgetBucket] = {
    "grouping": BudgetBucket.INTAKE,
    "vision": BudgetBucket.INTAKE,
    "anchor": BudgetBucket.INTAKE,
    "condition": BudgetBucket.INTAKE,
    "writing": BudgetBucket.INTAKE,
    "band": BudgetBucket.INTAKE,
    "research": BudgetBucket.OPS,
}

# Integer micro_usd per 1,000,000 tokens ($1.00 = 1_000_000 micro_usd)
MODEL_PRICING_TABLE: Mapping[str, ModelPricing] = {
    "google/gemini-2.0-flash-lite-001": ModelPricing(
        model_id="google/gemini-2.0-flash-lite-001",
        input_micro_usd_per_1m=75_000,  # $0.075 / 1M input tokens
        output_micro_usd_per_1m=300_000,  # $0.300 / 1M output tokens
    ),
    "google/gemini-2.5-flash-lite": ModelPricing(
        model_id="google/gemini-2.5-flash-lite",
        input_micro_usd_per_1m=100_000,  # $0.10 / 1M input tokens
        output_micro_usd_per_1m=400_000,  # $0.40 / 1M output tokens
    ),
    "openai/gpt-4.1-nano": ModelPricing(
        model_id="openai/gpt-4.1-nano",
        input_micro_usd_per_1m=100_000,  # $0.10 / 1M input tokens
        output_micro_usd_per_1m=400_000,  # $0.40 / 1M output tokens
    ),
    "openai/gpt-4o-mini": ModelPricing(
        model_id="openai/gpt-4o-mini",
        input_micro_usd_per_1m=150_000,  # $0.15 / 1M input tokens
        output_micro_usd_per_1m=600_000,  # $0.60 / 1M output tokens
    ),
    "google/gemini-2.5-flash": ModelPricing(
        model_id="google/gemini-2.5-flash",
        input_micro_usd_per_1m=300_000,  # $0.30 / 1M input tokens
        output_micro_usd_per_1m=2_500_000,  # $2.50 / 1M output tokens
    ),
    "openai/gpt-4.1-mini": ModelPricing(
        model_id="openai/gpt-4.1-mini",
        input_micro_usd_per_1m=400_000,  # $0.40 / 1M input tokens
        output_micro_usd_per_1m=1_600_000,  # $1.60 / 1M output tokens
    ),
}

CONSERVATIVE_FALLBACK_PRICING = ModelPricing(
    model_id="fallback/conservative",
    input_micro_usd_per_1m=500_000,
    output_micro_usd_per_1m=2_500_000,
)


def validate_role(role: str) -> str:
    """Validate that ``role`` belongs to the curated 7-role table."""
    normalized = role.strip()
    if normalized not in NORMAL_ROLE_MODELS:
        raise ValueError(
            f"Unsupported AI role {role!r}; expected one of { VALID_ROLES }"
        )
    return normalized


def resolve_default_bucket(role: str) -> BudgetBucket:
    """Return the default ``BudgetBucket`` for a curated role."""
    normalized = validate_role(role)
    return ROLE_DEFAULT_BUCKETS[normalized]


def resolve_role_model(role: str, mode: BudgetMode) -> str:
    """Return the curated OpenRouter model ID for ``role`` under ``mode``."""
    normalized = validate_role(role)
    if mode == BudgetMode.DEGRADED_80:
        return DEGRADED_80_ROLE_MODELS[normalized]
    return NORMAL_ROLE_MODELS[normalized]


def resolve_fallback_model(mode: BudgetMode) -> str:
    """Return endpoint-unavailable failover model while respecting ``DEGRADED_80``."""
    if mode == BudgetMode.DEGRADED_80:
        return DEGRADED_80_FAILOVER_MODEL
    return NORMAL_FAILOVER_MODEL


def get_model_pricing(model_id: str) -> ModelPricing:
    """Look up ``ModelPricing`` by OpenRouter model ID (handling snapshot suffixes)."""
    cleaned = model_id.strip()
    if cleaned.endswith(":free"):
        return ModelPricing(
            model_id=cleaned,
            input_micro_usd_per_1m=0,
            output_micro_usd_per_1m=0,
        )
    base_id = cleaned.split(":", 1)[0]
    if base_id in MODEL_PRICING_TABLE:
        return MODEL_PRICING_TABLE[base_id]
    undated = _DATE_SUFFIX_RE.sub("", base_id)
    if undated in MODEL_PRICING_TABLE:
        return MODEL_PRICING_TABLE[undated]
    return CONSERVATIVE_FALLBACK_PRICING


def compute_token_cost_micro_usd(
    model_id: str,
    *,
    prompt_tokens: int,
    completion_tokens: int,
) -> int:
    """Compute ceiling integer ``micro_usd`` cost from prompt/completion tokens."""
    if isinstance(prompt_tokens, bool) or isinstance(completion_tokens, bool):
        raise TypeError("Token counts must be integers, not booleans")
    if prompt_tokens < 0 or completion_tokens < 0:
        raise ValueError("Token counts must be non-negative integers")

    pricing = get_model_pricing(model_id)
    numerator = (
        prompt_tokens * pricing.input_micro_usd_per_1m
        + completion_tokens * pricing.output_micro_usd_per_1m
    )
    if numerator == 0:
        return 0
    return (numerator + TOKENS_PER_MILLION - 1) // TOKENS_PER_MILLION


def estimate_call_cost_micro_usd(
    model_id: str,
    *,
    estimated_prompt_tokens: int,
    max_completion_tokens: int,
    image_count: int = 0,
    allow_web_plugin: bool = False,
) -> int:
    """Compute conservative pre-flight reservation in integer ``micro_usd``."""
    if estimated_prompt_tokens < 0 or max_completion_tokens < 0 or image_count < 0:
        raise ValueError("Token and image estimates must be non-negative integers")

    total_prompt_tokens = estimated_prompt_tokens + (image_count * TOKENS_PER_IMAGE_ESTIMATE)
    token_cost = compute_token_cost_micro_usd(
        model_id,
        prompt_tokens=total_prompt_tokens,
        completion_tokens=max_completion_tokens,
    )
    surcharge = WEB_PLUGIN_SURCHARGE_MICRO_USD if allow_web_plugin else 0
    return max(1, token_cost + surcharge)


def usd_to_micro_usd(cost_usd: str | int | Decimal | float) -> int:
    """Convert provider-reported USD value to ceiling integer ``micro_usd`` via ``Decimal``."""
    if isinstance(cost_usd, bool):
        raise TypeError("cost_usd cannot be a boolean")
    try:
        dec_usd = cost_usd if isinstance(cost_usd, Decimal) else Decimal(str(cost_usd).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"Invalid USD cost value: {cost_usd!r}") from exc

    if dec_usd < 0:
        raise ValueError(f"Provider-reported cost cannot be negative: {cost_usd!r}")
    if dec_usd == 0:
        return 0
    scaled = (dec_usd * Decimal(MICRO_USD_PER_USD)).to_integral_value(rounding=ROUND_CEILING)
    return int(scaled)

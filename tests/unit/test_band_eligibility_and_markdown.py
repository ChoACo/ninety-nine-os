from __future__ import annotations

from datetime import datetime, timedelta

from nnos.domain.band_eligibility import evaluate_band_transfer_eligibility
from nnos.domain.entities import KST, Sku
from nnos.domain.enums import GenderTarget, SkuState
from nnos.orchestrator.catchup_scheduler import DEFAULT_MARKDOWN_RULES

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=KST)


def _sku(
    *,
    title: str = "기본 셔츠",
    brand: str = "일반 브랜드",
    price: int = 30_000,
    first_listed_at: str | None = "2026-11-30T10:00:00+09:00",
    attributes: dict[str, object] | None = None,
) -> Sku:
    return Sku(
        sku_id="sku-test",
        sku_code="NN-TEST",
        content_uid="a" * 64,
        state=SkuState.ROTATING,
        title=title,
        brand=brand,
        category="의류",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=price,
        band_list_price_krw=price,
        first_listed_at=first_listed_at,
        attributes=attributes or {},
    )


def _markdown_at_age(age_days: int, base_price: int) -> int:
    applicable = [rule for rule in DEFAULT_MARKDOWN_RULES if age_days >= rule.after_days]
    if not applicable:
        return base_price
    return applicable[-1].price_after_markdown(base_price)


def test_fixed_step_markdown_and_minimum_price_floor() -> None:
    assert _markdown_at_age(2, 30_000) == 30_000
    assert _markdown_at_age(3, 30_000) == 28_000
    assert _markdown_at_age(5, 30_000) == 28_000
    assert _markdown_at_age(6, 30_000) == 25_000
    assert _markdown_at_age(3, 11_500) == 10_000
    assert DEFAULT_MARKDOWN_RULES[0].price_after_markdown(
        20_000, cost_floor_krw=18_000
    ) == 18_000


def test_band_transfer_protects_current_and_next_season_high_price_items() -> None:
    winter_puffer = evaluate_band_transfer_eligibility(
        _sku(title="겨울 패딩", price=120_000),
        now_kst=NOW,
    )
    spring_trench = evaluate_band_transfer_eligibility(
        _sku(title="봄 트렌치코트", price=80_000),
        now_kst=NOW,
    )
    assert not winter_puffer.eligible
    assert winter_puffer.reason == "current_or_next_season"
    assert not spring_trench.eligible
    assert spring_trench.reason == "current_or_next_season"


def test_band_transfer_allows_low_price_and_stale_inventory() -> None:
    low_price = evaluate_band_transfer_eligibility(
        _sku(title="겨울 패딩", price=30_000),
        now_kst=NOW,
    )
    stale = evaluate_band_transfer_eligibility(
        _sku(
            title="겨울 패딩",
            price=120_000,
            first_listed_at=(NOW - timedelta(days=21)).isoformat(),
        ),
        now_kst=NOW,
    )
    assert low_price.eligible and low_price.reason == "low_price"
    assert stale.eligible and stale.reason == "stale_inventory"


def test_user_protection_and_high_value_luxury_guardrail() -> None:
    user_protected = evaluate_band_transfer_eligibility(
        _sku(price=10_000, attributes={"band_protected": True}),
        now_kst=NOW,
    )
    luxury = evaluate_band_transfer_eligibility(
        _sku(brand="구찌", price=50_000),
        now_kst=NOW,
    )
    assert user_protected.protected and not user_protected.eligible
    assert luxury.protected and not luxury.eligible

from __future__ import annotations

from pathlib import Path

import pytest

from nnos.intelligence.sales_learner import SalesPricingLearner
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _seed_outcomes(
    db: LedgerDatabase,
    *,
    prefix: str,
    brand: str,
    category: str,
    market_tier: str = "MAINSTREAM",
    count: int,
    initial_price_krw: int = 100_000,
    final_price_krw: int = 100_000,
    days_to_sell: int = 10,
) -> None:
    uow = LedgerUnitOfWork(db)
    repository = SaleOutcomeRepository(db)
    for index in range(count):
        sku = uow.register_sku(
            sku_code=f"NN-LEARN-{prefix}-{index}",
            content_uid=f"learn-content-{prefix}-{index}",
            title=f"학습 표본 {prefix} {index}",
            brand=brand,
            category=category,
        )
        repository.upsert_sale_outcome(
            sku_id=sku.sku_id,
            channel_code="BUNJANG",
            brand=brand,
            category=category,
            market_tier=market_tier,
            initial_list_price_krw=initial_price_krw,
            final_sold_price_krw=final_price_krw,
            days_to_sell=days_to_sell,
            sold_at=f"2026-11-{index + 1:02d}T10:00:00+09:00",
            source="MANUAL_CONFIRM",
        )


def test_two_or_fewer_samples_never_adjust_the_price(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "learner-small.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="SMALL",
            brand="Small Brand",
            category="재킷",
            count=2,
            final_price_krw=200_000,
            days_to_sell=1,
        )

        result = SalesPricingLearner(db).learn(
            brand="Small Brand",
            category="재킷",
            market_tier="MAINSTREAM",
        )

        assert result.sample_count == 2
        assert result.learned_multiplier == 1.0
        assert result.applied is False
        assert result.learned_basis == "brand_category_tier"


def test_fast_turnover_and_high_realization_lift_the_multiplier(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "learner-fast.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="FAST",
            brand="Fast Brand",
            category="재킷",
            count=4,
            final_price_krw=100_000,
            days_to_sell=5,
        )

        result = SalesPricingLearner(db).learn(
            brand="Fast Brand",
            category="재킷",
            market_tier="MAINSTREAM",
        )

        assert result.applied is True
        assert result.sample_count == 4
        assert result.realization_ratio == 1.0
        assert result.speed_adjustment == 0.08
        assert 1.0 < result.learned_multiplier <= 1.15


def test_slow_turnover_and_low_realization_lower_the_multiplier(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "learner-slow.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="SLOW",
            brand="Slow Brand",
            category="코트",
            count=4,
            final_price_krw=80_000,
            days_to_sell=50,
        )

        result = SalesPricingLearner(db).learn(
            brand="Slow Brand",
            category="코트",
            market_tier="MAINSTREAM",
        )

        assert result.applied is True
        assert result.realization_ratio == pytest.approx(0.8)
        assert result.speed_adjustment == -0.08
        assert 0.85 <= result.learned_multiplier < 1.0


def test_learning_multiplier_is_safely_clamped_to_fifteen_percent(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "learner-clamp.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="HIGH",
            brand="Clamp High Brand",
            category="가방",
            count=4,
            final_price_krw=200_000,
            days_to_sell=1,
        )
        _seed_outcomes(
            db,
            prefix="LOW",
            brand="Clamp Low Brand",
            category="신발",
            count=4,
            final_price_krw=10_000,
            days_to_sell=90,
        )
        learner = SalesPricingLearner(db)

        high = learner.learn(
            brand="Clamp High Brand",
            category="가방",
            market_tier="MAINSTREAM",
        )
        low = learner.learn(
            brand="Clamp Low Brand",
            category="신발",
            market_tier="MAINSTREAM",
        )

        assert high.learned_multiplier == 1.15
        assert low.learned_multiplier == 0.85


def test_hierarchical_fallback_prefers_brand_tier_before_category_tier(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "learner-fallback.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="EXACT",
            brand="Fallback Brand",
            category="코트",
            count=1,
            final_price_krw=120_000,
            days_to_sell=2,
        )
        _seed_outcomes(
            db,
            prefix="BRAND",
            brand="Fallback Brand",
            category="자켓",
            count=3,
            final_price_krw=110_000,
            days_to_sell=8,
        )
        _seed_outcomes(
            db,
            prefix="CATEGORY",
            brand="Other Brand",
            category="코트",
            count=5,
            final_price_krw=70_000,
            days_to_sell=30,
        )

        result = SalesPricingLearner(db).learn(
            brand="Fallback Brand",
            category="코트",
            market_tier="MAINSTREAM",
        )

        assert result.learned_basis == "brand_tier"
        assert result.sample_count == 4
        assert result.applied is True


def test_summary_metrics_aggregate_learning_ledger(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "learner-summary.sqlite3") as db:
        _seed_outcomes(
            db,
            prefix="SUMMARY-A",
            brand="Summary A",
            category="재킷",
            count=1,
            initial_price_krw=100_000,
            final_price_krw=90_000,
            days_to_sell=10,
        )
        _seed_outcomes(
            db,
            prefix="SUMMARY-B",
            brand="Summary B",
            category="코트",
            count=1,
            initial_price_krw=100_000,
            final_price_krw=80_000,
            days_to_sell=20,
        )

        metrics = SaleOutcomeRepository(db).summary_metrics()

        assert metrics["total_count"] == 2
        assert metrics["average_days_to_sell"] == 15.0
        assert metrics["average_realization_ratio"] == pytest.approx(0.85)

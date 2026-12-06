"""Zero-cost Bayesian calibration from this ledger's own realized sale outcomes."""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sale_outcome_repo import SaleOutcome, SaleOutcomeRepository

_TARGET_DAYS = {
    "NON_MAINSTREAM": 14.0,
    "MAINSTREAM": 21.0,
    "HIGH_END": 35.0,
}
_LEARNED_MULTIPLIER_MIN = 0.85
_LEARNED_MULTIPLIER_MAX = 1.15


@dataclass(frozen=True, slots=True)
class SalesLearningResult:
    learned_multiplier: float
    sample_count: int
    learned_avg_days_to_sell: float | None
    realization_ratio: float | None
    speed_adjustment: float
    applied: bool
    learned_basis: str


class SalesPricingLearner:
    """Match sold SKUs hierarchically and shrink small resale samples to neutral."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._outcomes = SaleOutcomeRepository(db)

    def learn(
        self,
        *,
        brand: str,
        category: str,
        market_tier: str,
    ) -> SalesLearningResult:
        tier = str(market_tier or "MAINSTREAM").strip().upper()
        target_days = _TARGET_DAYS.get(tier, _TARGET_DAYS["MAINSTREAM"])
        normalized_brand = brand.strip().casefold()
        normalized_category = category.strip().casefold()
        all_outcomes = self._outcomes.list_sale_outcomes()

        candidates: list[tuple[str, list[SaleOutcome]]] = []
        if normalized_brand and normalized_category:
            candidates.append(
                (
                    "brand_category_tier",
                    [
                        outcome
                        for outcome in all_outcomes
                        if outcome.brand.strip().casefold() == normalized_brand
                        and outcome.category.strip().casefold() == normalized_category
                        and outcome.market_tier.strip().upper() == tier
                    ],
                )
            )
        if normalized_brand:
            candidates.append(
                (
                    "brand_tier",
                    [
                        outcome
                        for outcome in all_outcomes
                        if outcome.brand.strip().casefold() == normalized_brand
                        and outcome.market_tier.strip().upper() == tier
                    ],
                )
            )
        if normalized_category:
            candidates.append(
                (
                    "category_tier",
                    [
                        outcome
                        for outcome in all_outcomes
                        if outcome.category.strip().casefold() == normalized_category
                        and outcome.market_tier.strip().upper() == tier
                    ],
                )
            )

        chosen_basis = "none"
        chosen: list[SaleOutcome] = []
        # Prefer the narrowest bucket that clears the minimum sample size.
        for basis, bucket in candidates:
            if len(bucket) >= 3:
                chosen_basis, chosen = basis, bucket
                break
        else:
            # Below the threshold we still report the closest bucket's sample
            # count so the HUD can explain why no correction was applied.
            for basis, bucket in candidates:
                if bucket:
                    chosen_basis, chosen = basis, bucket
                    break

        sample_count = len(chosen)
        ratios = [
            outcome.final_sold_price_krw / outcome.initial_list_price_krw
            for outcome in chosen
            if outcome.initial_list_price_krw > 0
            and outcome.final_sold_price_krw > 0
        ]
        realization_ratio = statistics.median(ratios) if ratios else None
        sale_days = [
            outcome.days_to_sell
            for outcome in chosen
            if outcome.days_to_sell is not None and outcome.days_to_sell >= 0
        ]
        average_days = statistics.fmean(sale_days) if sale_days else None
        if sample_count < 3 or realization_ratio is None:
            return SalesLearningResult(
                learned_multiplier=1.0,
                sample_count=sample_count,
                learned_avg_days_to_sell=average_days,
                realization_ratio=realization_ratio,
                speed_adjustment=0.0,
                applied=False,
                learned_basis=chosen_basis,
            )

        speed_adjustment = 0.0
        if average_days is not None:
            speed_ratio = average_days / target_days
            if speed_ratio <= 0.25:
                speed_adjustment = 0.08
            elif speed_ratio <= 0.50:
                speed_adjustment = 0.04
            elif speed_ratio >= 2.0:
                speed_adjustment = -0.08
            elif speed_ratio >= 1.50:
                speed_adjustment = -0.04

        shrinkage = sample_count / (sample_count + 5.0)
        raw_multiplier = realization_ratio + speed_adjustment
        learned = 1.0 + (raw_multiplier - 1.0) * shrinkage
        learned = min(_LEARNED_MULTIPLIER_MAX, max(_LEARNED_MULTIPLIER_MIN, learned))
        return SalesLearningResult(
            learned_multiplier=learned,
            sample_count=sample_count,
            learned_avg_days_to_sell=average_days,
            realization_ratio=realization_ratio,
            speed_adjustment=speed_adjustment,
            applied=True,
            learned_basis=chosen_basis,
        )

    def learn_for_product(
        self, *, brand: str, category: str, market_tier: str
    ) -> SalesLearningResult:
        """Descriptive alias for callers that prefer explicit product semantics."""
        return self.learn(
            brand=brand,
            category=category,
            market_tier=market_tier,
        )


__all__ = ["SalesLearningResult", "SalesPricingLearner"]

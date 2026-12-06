"""Zero-cost Bayesian calibration from realized and seeded historical sales."""

from __future__ import annotations

import statistics
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from nnos.domain.entities import KST
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import (
    HistoricalSaleRecord,
    HistoricalSaleRepository,
)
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
    historical_median_krw: int | None = None
    os_sample_count: int = 0
    historical_sample_count: int = 0


@dataclass(frozen=True, slots=True)
class StoreSalesBenchmark:
    """Realized shop-sale statistics for a qualified product/tier bucket."""

    median_sold_price_krw: int
    avg_days_to_sell: float | None
    avg_views_at_sale: float | None
    sample_count: int
    basis: str


def _parse_sold_month(record: HistoricalSaleRecord) -> tuple[int, int] | None:
    try:
        sold = datetime.fromisoformat(record.sold_at.replace("Z", "+00:00"))
    except ValueError:
        return None
    return sold.year, sold.month


def _recency_weight(record: HistoricalSaleRecord, *, current_month: int) -> float:
    sold_month = _parse_sold_month(record)
    if sold_month is None:
        month_delta = (current_month - record.sold_month) % 12
    else:
        now = datetime.now(KST)
        current_year = now.year
        month_delta = (current_year - sold_month[0]) * 12 + current_month - sold_month[1]
        if month_delta < 0:
            month_delta = (current_month - sold_month[1]) % 12
    if month_delta <= 6:
        return 1.2
    if month_delta <= 12:
        return 1.0
    return 0.8


def _weighted_median(records: list[HistoricalSaleRecord], weights: list[float]) -> int:
    ordered = sorted(zip(records, weights, strict=True), key=lambda pair: pair[0].sold_price_krw)
    midpoint = sum(weight for _, weight in ordered) / 2
    cumulative = 0.0
    for record, weight in ordered:
        cumulative += weight
        if cumulative >= midpoint:
            return record.sold_price_krw
    return ordered[-1][0].sold_price_krw


class SalesPricingLearner:
    """Use OS outcomes first, then progressively broader imported sale buckets."""

    def __init__(self, db: LedgerDatabase) -> None:
        self._outcomes = SaleOutcomeRepository(db)
        self._historical = HistoricalSaleRepository(db)

    def learn(
        self,
        *,
        brand: str,
        category: str,
        market_tier: str,
        market_price_krw: int = 0,
        current_month: int | None = None,
    ) -> SalesLearningResult:
        tier = str(market_tier or "MAINSTREAM").strip().upper()
        target_days = _TARGET_DAYS.get(tier, _TARGET_DAYS["MAINSTREAM"])
        normalized_brand = brand.strip().casefold()
        normalized_category = category.strip().casefold()
        all_outcomes = self._outcomes.list_sale_outcomes()

        outcome_candidates: list[tuple[str, list[SaleOutcome]]] = []
        if normalized_brand and normalized_category:
            outcome_candidates.append(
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
            outcome_candidates.append(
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
            outcome_candidates.append(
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

        chosen_outcome_basis = "none"
        chosen_outcomes: list[SaleOutcome] = []
        for outcome_basis, outcome_bucket in outcome_candidates:
            if len(outcome_bucket) >= 3:
                chosen_outcome_basis, chosen_outcomes = outcome_basis, outcome_bucket
                break
        else:
            for outcome_basis, outcome_bucket in outcome_candidates:
                if outcome_bucket:
                    chosen_outcome_basis, chosen_outcomes = (
                        outcome_basis,
                        outcome_bucket,
                    )
                    break

        # Three or more OS outcomes always outrank the historical seed.
        if len(chosen_outcomes) >= 3:
            return self._learn_from_outcomes(chosen_outcomes, chosen_outcome_basis, target_days)

        historical_candidates: list[tuple[str, list[HistoricalSaleRecord]]] = []
        if normalized_brand and normalized_category:
            historical_candidates.append(
                (
                    "historical_brand_category",
                    self._historical.list_records(brand=brand, category=category),
                )
            )
        if normalized_brand:
            historical_candidates.append(
                (
                    "historical_brand",
                    self._historical.list_records(brand=brand),
                )
            )
        if normalized_category:
            historical_candidates.append(
                (
                    "historical_category_tier",
                    self._historical.list_records(category=category, market_tier=tier),
                )
            )

        chosen_historical_basis = "none"
        chosen_records: list[HistoricalSaleRecord] = []
        for historical_basis, historical_bucket in historical_candidates:
            if len(historical_bucket) >= 3:
                chosen_historical_basis, chosen_records = (
                    historical_basis,
                    historical_bucket,
                )
                break

        # A qualified imported bucket is the cold-start fallback.
        if chosen_records:
            month = current_month or datetime.now(KST).month
            if not 1 <= month <= 12:
                raise ValueError("current_month must be between 1 and 12")
            weights = [_recency_weight(record, current_month=month) for record in chosen_records]
            median_price = _weighted_median(chosen_records, weights)
            sale_days = [
                (record.days_to_sell, weight)
                for record, weight in zip(chosen_records, weights, strict=True)
                if record.days_to_sell is not None and record.days_to_sell >= 0
            ]
            average_days = (
                sum(days * weight for days, weight in sale_days)
                / sum(weight for _, weight in sale_days)
                if sale_days
                else None
            )
            reference_price = max(0, int(market_price_krw))
            ratio = median_price / reference_price if reference_price > 0 else None
            if ratio is None:
                return SalesLearningResult(
                    learned_multiplier=1.0,
                    sample_count=len(chosen_records),
                    learned_avg_days_to_sell=average_days,
                    realization_ratio=None,
                    speed_adjustment=0.0,
                    applied=False,
                    learned_basis=chosen_historical_basis,
                    historical_median_krw=median_price,
                    os_sample_count=len(chosen_outcomes),
                    historical_sample_count=len(chosen_records),
                )
            shrinkage = len(chosen_records) / (len(chosen_records) + 5.0)
            learned = 1.0 + (ratio - 1.0) * shrinkage
            learned = min(
                _LEARNED_MULTIPLIER_MAX,
                max(_LEARNED_MULTIPLIER_MIN, learned),
            )
            return SalesLearningResult(
                learned_multiplier=learned,
                sample_count=len(chosen_records),
                learned_avg_days_to_sell=average_days,
                realization_ratio=ratio,
                speed_adjustment=0.0,
                applied=True,
                learned_basis=chosen_historical_basis,
                historical_median_krw=median_price,
                os_sample_count=len(chosen_outcomes),
                historical_sample_count=len(chosen_records),
            )

        # Keep the prior below-threshold OS diagnostic behavior when no seeded
        # bucket qualifies; small samples never affect a price.
        if chosen_outcomes:
            result = self._learn_from_outcomes(chosen_outcomes, chosen_outcome_basis, target_days)
            return SalesLearningResult(
                learned_multiplier=result.learned_multiplier,
                sample_count=result.sample_count,
                learned_avg_days_to_sell=result.learned_avg_days_to_sell,
                realization_ratio=result.realization_ratio,
                speed_adjustment=result.speed_adjustment,
                applied=result.applied,
                learned_basis=result.learned_basis,
                os_sample_count=result.sample_count,
            )
        return SalesLearningResult(
            learned_multiplier=1.0,
            sample_count=0,
            learned_avg_days_to_sell=None,
            realization_ratio=None,
            speed_adjustment=0.0,
            applied=False,
            learned_basis="none",
        )

    @staticmethod
    def _learn_from_outcomes(
        chosen: list[SaleOutcome], basis: str, target_days: float
    ) -> SalesLearningResult:
        ratios = [
            outcome.final_sold_price_krw / outcome.initial_list_price_krw
            for outcome in chosen
            if outcome.initial_list_price_krw > 0 and outcome.final_sold_price_krw > 0
        ]
        realization_ratio = statistics.median(ratios) if ratios else None
        sale_days = [
            outcome.days_to_sell
            for outcome in chosen
            if outcome.days_to_sell is not None and outcome.days_to_sell >= 0
        ]
        average_days = statistics.fmean(sale_days) if sale_days else None
        if len(chosen) < 3 or realization_ratio is None:
            return SalesLearningResult(
                learned_multiplier=1.0,
                sample_count=len(chosen),
                learned_avg_days_to_sell=average_days,
                realization_ratio=realization_ratio,
                speed_adjustment=0.0,
                applied=False,
                learned_basis=basis,
                os_sample_count=len(chosen),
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

        shrinkage = len(chosen) / (len(chosen) + 5.0)
        raw_multiplier = realization_ratio + speed_adjustment
        learned = 1.0 + (raw_multiplier - 1.0) * shrinkage
        learned = min(_LEARNED_MULTIPLIER_MAX, max(_LEARNED_MULTIPLIER_MIN, learned))
        return SalesLearningResult(
            learned_multiplier=learned,
            sample_count=len(chosen),
            learned_avg_days_to_sell=average_days,
            realization_ratio=realization_ratio,
            speed_adjustment=speed_adjustment,
            applied=True,
            learned_basis=basis,
            os_sample_count=len(chosen),
        )

    def learn_for_product(
        self,
        *,
        brand: str,
        category: str,
        market_tier: str,
        market_price_krw: int = 0,
        current_month: int | None = None,
    ) -> SalesLearningResult:
        """Descriptive alias for callers that prefer explicit product semantics."""
        return self.learn(
            brand=brand,
            category=category,
            market_tier=market_tier,
            market_price_krw=market_price_krw,
            current_month=current_month,
        )

    def store_benchmark(
        self, brand: str, category: str, market_tier: str
    ) -> StoreSalesBenchmark | None:
        """Return the narrowest >=3-sale bucket from OS and imported history."""
        tier = str(market_tier or "MAINSTREAM").strip().upper()
        normalized_brand = brand.strip().casefold()
        normalized_category = category.strip().casefold()
        outcomes = self._outcomes.list_sale_outcomes(market_tier=tier)
        history = self._historical.list_records(market_tier=tier)

        def matches_exact(
            record: SaleOutcome | HistoricalSaleRecord,
        ) -> bool:
            return bool(
                normalized_brand
                and record.brand.strip().casefold() == normalized_brand
                and normalized_category
                and record.category.strip().casefold() == normalized_category
            )

        def matches_brand(record: SaleOutcome | HistoricalSaleRecord) -> bool:
            return bool(normalized_brand and record.brand.strip().casefold() == normalized_brand)

        def matches_category(record: SaleOutcome | HistoricalSaleRecord) -> bool:
            return bool(
                normalized_category and record.category.strip().casefold() == normalized_category
            )

        candidates: tuple[tuple[str, Callable[[SaleOutcome | HistoricalSaleRecord], bool]], ...] = (
            (
                "brand_category_tier",
                matches_exact,
            ),
            ("brand_tier", matches_brand),
            (
                "category_tier",
                matches_category,
            ),
        )
        for basis, matches in candidates:
            matched_outcomes = [record for record in outcomes if matches(record)]
            matched_history = [record for record in history if matches(record)]
            count = len(matched_outcomes) + len(matched_history)
            if count < 3:
                continue
            prices = [record.final_sold_price_krw for record in matched_outcomes] + [
                record.sold_price_krw for record in matched_history
            ]
            days = [
                record.days_to_sell
                for record in matched_outcomes
                if record.days_to_sell is not None
            ] + [
                record.days_to_sell for record in matched_history if record.days_to_sell is not None
            ]
            views = [
                record.views_at_sale
                for record in matched_outcomes
                if record.views_at_sale is not None
            ] + [
                record.views_at_sale
                for record in matched_history
                if record.views_at_sale is not None
            ]
            source_basis = basis
            if matched_outcomes and matched_history:
                source_basis += " (OS + historical)"
            elif matched_outcomes:
                source_basis += " (OS)"
            else:
                source_basis += " (historical)"
            return StoreSalesBenchmark(
                median_sold_price_krw=round(statistics.median(prices)),
                avg_days_to_sell=statistics.fmean(days) if days else None,
                avg_views_at_sale=statistics.fmean(views) if views else None,
                sample_count=count,
                basis=source_basis,
            )
        return None


__all__ = ["SalesLearningResult", "SalesPricingLearner", "StoreSalesBenchmark"]

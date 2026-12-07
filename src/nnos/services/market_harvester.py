"""Low-load targeted collection of public secondhand marketplace quotes."""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass

from nnos.domain.enums import GenderTarget, SkuState
from nnos.intelligence.bunjang_market_pricing import BunjangMarketPriceClient, _core_category
from nnos.intelligence.deterministic_query import DeterministicQueryBuilder
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository, normalize_bucket_key
from nnos.ledger.sku_repo import SkuRepository

logger = logging.getLogger(__name__)
ProgressCallback = Callable[[int, int, str], None]


@dataclass(frozen=True, slots=True)
class MarketBucket:
    brand: str
    category: str
    gender_target: str
    is_kids: bool
    priority: int


class MarketWarehouseHarvester:
    """Harvest only buckets already represented by current or sold shop stock.

    The injected HTTP client is deliberately stdlib-only and does not import,
    initialize, or reserve any GPU resources.  Its request interval should be
    configured at 1.5 seconds or higher.
    """

    def __init__(
        self,
        db: LedgerDatabase,
        client: BunjangMarketPriceClient,
        repository: MarketWarehouseRepository | None = None,
        *,
        max_buckets: int = 40,
    ) -> None:
        self.db = db
        self.client = client
        self.repository = repository or MarketWarehouseRepository(db)
        self.max_buckets = max(1, int(max_buckets))

    @staticmethod
    def _core_category(category: str) -> str:
        return _core_category(category) or "기타"

    def target_buckets(self) -> tuple[MarketBucket, ...]:
        """Rank buckets from active inventory and accumulated sale history."""
        frequencies: Counter[tuple[str, str, str, bool]] = Counter()
        names: dict[tuple[str, str, str, bool], tuple[str, str]] = {}
        sku_repository = SkuRepository(self.db)
        active_skus = [
            *sku_repository.list_by_state(SkuState.LISTED),
            *sku_repository.list_by_state(SkuState.ROTATING),
        ]
        for sku in active_skus:
            brand = sku.brand.strip()
            category = self._core_category(sku.category)
            target = sku.gender_target.value
            kids = sku.gender_target == GenderTarget.KIDS
            if not brand or category == "기타":
                continue
            key = (normalize_bucket_key(brand), normalize_bucket_key(category), target, kids)
            frequencies[key] += 3
            names[key] = (brand, category)

        for sale in HistoricalSaleRepository(self.db).list_records(limit=370):
            brand = sale.brand.strip()
            category = self._core_category(sale.category)
            if not brand or category == "기타":
                continue
            target = "KIDS" if any(
                term in sale.raw_title.casefold() for term in ("키즈", "아동", "주니어", "kids")
            ) else "UNISEX"
            kids = target == "KIDS"
            key = (normalize_bucket_key(brand), normalize_bucket_key(category), target, kids)
            frequencies[key] += 1
            names.setdefault(key, (brand, category))

        ordered = sorted(
            frequencies,
            key=lambda key: (-frequencies[key], key[0], key[1], key[2]),
        )[: self.max_buckets]
        return tuple(
            MarketBucket(
                brand=names[key][0],
                category=names[key][1],
                gender_target=key[2],
                is_kids=key[3],
                priority=frequencies[key],
            )
            for key in ordered
        )

    def harvest(
        self,
        progress_callback: ProgressCallback | None = None,
    ) -> dict[str, int]:
        """Collect sequentially with rate limiting and the client's breakers."""
        buckets = self.target_buckets()
        total = len(buckets)
        stored = 0
        completed = 0
        for bucket in buckets:
            query = DeterministicQueryBuilder.build(
                bucket.brand,
                bucket.category,
                bucket.gender_target,
            ).primary_korean_query
            try:
                listings = self.client.harvest_bucket(
                    brand=bucket.brand,
                    category=bucket.category,
                    gender_target=bucket.gender_target,
                )
                stored += self.repository.upsert_listings(
                    [
                        {
                            "platform": listing.platform,
                            "title": listing.title,
                            "price_krw": listing.price,
                            "status": listing.status.value,
                            "listing_url": listing.url,
                            "posted_at_ts": listing.updated_at_ts,
                        }
                        for listing in listings
                    ],
                    brand_key=bucket.brand,
                    category_key=bucket.category,
                    gender_target=bucket.gender_target,
                    is_kids=bucket.is_kids,
                )
            except Exception:
                logger.exception("Market warehouse bucket harvest failed: %s", query)
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, total, f"시세 수집 {bucket.brand} {bucket.category}")
        self.repository.prune_stale_records()
        summary = self.repository.summary()
        return {
            "bucket_count": total,
            "completed_bucket_count": completed,
            "observed_count": stored,
            "warehouse_count": summary["total"],
            "sold_count": summary["sold"],
        }


__all__ = ["MarketBucket", "MarketWarehouseHarvester"]

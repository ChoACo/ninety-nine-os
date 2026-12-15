"""Statistical aggregation, outlier removal, and recency weighting for marketplace pricing."""

from __future__ import annotations

import math
import re
import statistics
import time
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime

from nnos.intelligence.bunjang_pricing_models import (
    MAX_VALID_PRICE_KRW,
    MIN_VALID_PRICE_KRW,
    RECOMMENDATION_RATIO,
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    PriceSource,
    _compact_text,
    _contains_title_term,
)


def clean_prices(prices: Iterable[int | float]) -> list[int]:
    """Keep finite market prices above the bait/free threshold."""

    return sorted(
        round(float(price))
        for price in prices
        if isinstance(price, (int, float))
        and not isinstance(price, bool)
        and math.isfinite(float(price))
        and MIN_VALID_PRICE_KRW <= float(price) <= MAX_VALID_PRICE_KRW
    )


def _quantile(sorted_values: Sequence[int], ratio: float) -> float:
    if not sorted_values:
        return 0.0
    position = (len(sorted_values) - 1) * ratio
    lower, upper = math.floor(position), math.ceil(position)
    if lower == upper:
        return float(sorted_values[lower])
    fraction = position - lower
    return sorted_values[lower] + (sorted_values[upper] - sorted_values[lower]) * fraction


def _weighted_quantile(samples: Sequence[tuple[int, float]], ratio: float) -> float:
    """Return an inverse-CDF quantile from positive-weight price samples."""
    ordered = sorted(
        (int(price), float(weight))
        for price, weight in samples
        if math.isfinite(float(weight)) and weight > 0
    )
    if not ordered:
        return 0.0
    total_weight = sum(weight for _price, weight in ordered)
    target = min(1.0, max(0.0, ratio)) * total_weight
    cumulative = 0.0
    for price, weight in ordered:
        cumulative += weight
        if cumulative >= target:
            return float(price)
    return float(ordered[-1][0])


def remove_iqr_outliers(prices: Sequence[int]) -> list[int]:
    """Remove only statistical extremes; never impose an apparel price floor."""

    values = sorted(int(price) for price in prices)
    if len(values) < 4:
        return values
    q1 = _quantile(values, 0.25)
    q3 = _quantile(values, 0.75)
    iqr = q3 - q1
    if iqr <= 0:
        return values
    lower = q1 - 1.5 * iqr
    upper = q3 + 1.5 * iqr
    return [price for price in values if lower <= price <= upper]


def _density_peak_cluster(
    samples: Sequence[tuple[int, float, bool]],
) -> list[tuple[int, float, bool]]:
    """Return the most populated adaptive price neighbourhood."""

    if not samples:
        return []
    ordered = sorted(samples, key=lambda item: item[0])
    prices = [price for price, _weight, _sold in ordered]
    if len(prices) <= 2:
        return ordered

    gaps = [right - left for left, right in zip(prices, prices[1:], strict=False) if right > left]
    median_gap = float(statistics.median(gaps)) if gaps else 0.0
    q1, q3 = _quantile(prices, 0.25), _quantile(prices, 0.75)
    iqr = q3 - q1
    radius = max(5_000.0, median_gap * 1.5)
    if iqr > 0:
        radius = min(radius, max(5_000.0, iqr * 0.75))

    overall_median = float(statistics.median(prices))
    weight_prefix = [0.0]
    price_weight_prefix = [0.0]
    for price, weight, _sold in ordered:
        weight_prefix.append(weight_prefix[-1] + weight)
        price_weight_prefix.append(price_weight_prefix[-1] + price * weight)
    best_bounds = (0, len(ordered))
    best_key: tuple[float, int, float, float, float] | None = None
    for center in sorted(set(prices)):
        left = bisect_left(prices, center - radius)
        right = bisect_right(prices, center + radius)
        total_weight = weight_prefix[right] - weight_prefix[left]
        weighted_mean = (price_weight_prefix[right] - price_weight_prefix[left]) / (
            total_weight or 1.0
        )
        spread = prices[right - 1] - prices[left]
        key = (
            total_weight,
            right - left,
            -spread,
            -abs(weighted_mean - overall_median),
            weighted_mean,
        )
        if best_key is None or key > best_key:
            best_key = key
            best_bounds = (left, right)
    return ordered[best_bounds[0] : best_bounds[1]]


def recency_weight_for_age_days(age_days: float | None) -> float:
    """Return deterministic six-band listing freshness weight."""
    if age_days is None:
        return 0.75
    if age_days <= 7:
        return 1.50
    if age_days <= 30:
        return 1.25
    if age_days <= 90:
        return 1.00
    if age_days <= 180:
        return 0.65
    if age_days <= 365:
        return 0.35
    return 0.10


def _listing_relevance_weight(
    listing: MarketListing,
    *,
    style_code: str = "",
    features: Sequence[str] = (),
) -> float:
    """Weight exact model-code and multiple core-feature matches."""
    title = _compact_text(listing.title)
    weight = 1.0
    code = _compact_text(style_code)
    if code and _contains_title_term(title, code):
        weight *= 1.8
    if listing.is_similar_product:
        weight *= 1.75
    feature_hits = {
        _compact_text(feature).casefold()
        for feature in features
        if _compact_text(feature) and _contains_title_term(title, _compact_text(feature))
    }
    if len(feature_hits) >= 2:
        weight *= 1.25
    return weight


def _prefer_model_line_samples(
    listings: Sequence[MarketListing], *, model_line: str, style_code: str = ""
) -> list[MarketListing]:
    """Use only matching model/subline evidence once at least two hits exist."""
    line = _compact_text(model_line)
    if not line:
        return list(listings)
    line_key = re.sub(r"[^0-9A-Za-z가-힣]", "", line).casefold()
    tokens = [
        re.sub(r"[^0-9A-Za-z가-힣]", "", token).casefold()
        for token in re.findall(r"[0-9A-Za-z가-힣]+", line)
        if len(token) > 1 or token.isdigit()
    ]
    code = _compact_text(style_code)
    matches: list[MarketListing] = []
    for item in listings:
        title_key = re.sub(r"[^0-9A-Za-z가-힣]", "", item.title).casefold()
        title_tokens = {
            re.sub(r"[^0-9A-Za-z가-힣]", "", token).casefold()
            for token in re.findall(r"[0-9A-Za-z가-힣]+", item.title)
        }
        line_match = bool(line_key and line_key in title_key) or (
            bool(tokens) and all(token in title_tokens for token in tokens)
        )
        if line_match or (code and _contains_title_term(item.title, code)):
            matches.append(item)
    return matches if len(matches) >= 2 else list(listings)


def _calculate_statistics(
    listings: Sequence[MarketListing],
    *,
    query: str,
    source: PriceSource,
    platforms_used: tuple[str, ...],
    style_code: str = "",
    features: Sequence[str] = (),
) -> BunjangPriceEstimate:
    now = time.time()

    def listing_weight(item: MarketListing) -> float:
        state_weight = 1.5 if item.status == ListingStatus.SOLD else 1.0
        age_days = (
            max(0.0, now - item.updated_at_ts) / 86_400 if item.updated_at_ts is not None else None
        )
        recency_weight = recency_weight_for_age_days(age_days)
        if item.status == ListingStatus.AVAILABLE and _listing_age_days(item, now) >= 60:
            state_weight *= 0.50
        visual_weight = 1.0
        if item.visual_similarity is not None:
            if item.visual_similarity >= 0.80:
                visual_weight = 2.0
            elif item.visual_similarity >= 0.70:
                visual_weight = 1.5
            elif item.visual_similarity >= 0.60:
                visual_weight = 1.15
            else:
                visual_weight = 0.75
        semantic_weight = 1.0
        if item.semantic_score is not None:
            if item.semantic_score >= 0.80:
                semantic_weight = 2.2
            elif item.semantic_score >= 0.65:
                semantic_weight = 1.5
            elif item.semantic_score < 0.50:
                semantic_weight = 0.6
        return (
            state_weight
            * recency_weight
            * _listing_relevance_weight(item, style_code=style_code, features=features)
            * visual_weight
            * semantic_weight
        )

    raw_samples = [
        (
            item.price,
            item.status == ListingStatus.SOLD,
            listing_weight(item),
        )
        for item in listings
    ]
    cleaned_prices = clean_prices(price for price, _is_sold, _weight in raw_samples)
    valid_prices = remove_iqr_outliers(cleaned_prices)
    if not valid_prices:
        return BunjangPriceEstimate(
            query=query,
            source=source,
            platforms_used=platforms_used,
            raw_count=len(raw_samples),
            sold_count=sum(is_sold for _price, is_sold, _weight in raw_samples),
            recent_sold_count=sum(
                item.status == ListingStatus.SOLD
                and item.updated_at_ts is not None
                and max(0.0, now - item.updated_at_ts) <= 90 * 86_400
                for item in listings
            ),
            warehouse_sample_count=sum(item.is_warehouse for item in listings),
            warehouse_sold_count=sum(
                item.is_warehouse and item.status == ListingStatus.SOLD for item in listings
            ),
        )

    remaining = Counter(valid_prices)
    valid_listing_samples: list[tuple[MarketListing, int, bool, float]] = []
    for item in listings:
        normalized = round(float(item.price))
        if remaining[normalized] > 0:
            valid_listing_samples.append(
                (item, normalized, item.status == ListingStatus.SOLD, listing_weight(item))
            )
            remaining[normalized] -= 1
    valid_samples = [
        (price, is_sold, weight) for _item, price, is_sold, weight in valid_listing_samples
    ]

    full_total_weight = sum(weight for _price, _is_sold, weight in valid_samples)
    use_cluster: list[tuple[int, float, bool]] | None = None
    if len(valid_samples) >= 8:
        candidate_cluster = _density_peak_cluster(
            [(price, weight, is_sold) for price, is_sold, weight in valid_samples]
        )
        cluster_weight = sum(weight for _price, weight, _sold in candidate_cluster)
        if full_total_weight > 0 and cluster_weight >= full_total_weight * 0.60:
            use_cluster = candidate_cluster
    if use_cluster is None:
        effective_prices = sorted(price for price, _is_sold, _weight in valid_samples)
        effective_weighted_samples = [(price, weight) for price, _is_sold, weight in valid_samples]
        clean_average = round(
            sum(price * weight for price, _is_sold, weight in valid_samples)
            / (full_total_weight or 1.0)
        )
    else:
        effective_prices = sorted(price for price, _weight, _is_sold in use_cluster)
        effective_weighted_samples = [(price, weight) for price, weight, _sold in use_cluster]
        cluster_total_weight = sum(weight for _price, weight, _sold in use_cluster)
        clean_average = round(
            sum(price * weight for price, weight, _sold in use_cluster)
            / (cluster_total_weight or 1.0)
        )

    effective_counter = Counter(effective_prices)
    sold_count = 0
    for price, is_sold, _weight in valid_samples:
        if effective_counter.get(price, 0) > 0:
            sold_count += bool(is_sold)
            effective_counter[price] -= 1
    valid_sold_prices = [
        price for item, price, is_sold, _weight in valid_listing_samples if is_sold
    ]
    valid_available_prices = [
        price for item, price, is_sold, _weight in valid_listing_samples if not is_sold
    ]
    ask_to_sold_ratio: float | None = None
    recommendation_average = float(clean_average)
    if len(valid_sold_prices) >= 3 and len(valid_available_prices) >= 3:
        raw_ratio = statistics.median(valid_sold_prices) / statistics.median(valid_available_prices)
        ask_to_sold_ratio = min(1.0, max(0.65, raw_ratio))
        sold_share = len(valid_sold_prices) / (len(valid_sold_prices) + len(valid_available_prices))
        if sold_share < 0.5:
            recommendation_average *= ask_to_sold_ratio
    recommended = int(round((recommendation_average * RECOMMENDATION_RATIO) / 1_000) * 1_000)
    selected_listings = [item for item, _price, _is_sold, _weight in valid_listing_samples]
    valid_median = statistics.median(effective_prices)
    selected_listings.sort(
        key=lambda item: (
            item.visual_similarity is None,
            -(item.visual_similarity or 0.0),
            item.status != ListingStatus.SOLD,
            abs(item.price - valid_median),
            item.title.casefold(),
        )
    )
    comparable_listings: list[MarketListing] = []
    represented_platforms: set[str] = set()
    for item in selected_listings:
        if item.platform not in represented_platforms:
            comparable_listings.append(item)
            represented_platforms.add(item.platform)
    comparable_listings.extend(
        item for item in selected_listings if item not in comparable_listings
    )
    sample_listing_records: list[dict[str, object]] = []
    for item in comparable_listings[:12]:
        sample_listing_records.append(
            {
                "platform": item.platform,
                "status": item.status.value,
                "price_krw": int(item.price),
                "title": item.title,
                "url": item.url,
                "updated_at_ts": item.updated_at_ts,
                "is_warehouse": item.is_warehouse,
                "thumbnail_url": item.thumbnail_url,
                "visual_similarity": item.visual_similarity,
                "semantic_score": item.semantic_score,
            }
        )
    sample_listings = tuple(sample_listing_records)
    p25 = min(
        effective_prices[-1],
        max(effective_prices[0], round(_weighted_quantile(effective_weighted_samples, 0.25))),
    )
    p50 = min(
        effective_prices[-1],
        max(p25, round(_weighted_quantile(effective_weighted_samples, 0.50))),
    )
    p75 = min(
        effective_prices[-1],
        max(p50, round(_weighted_quantile(effective_weighted_samples, 0.75))),
    )
    return BunjangPriceEstimate(
        recommended_krw=max(0, recommended),
        min_krw=effective_prices[0],
        median_krw=p50,
        max_krw=effective_prices[-1],
        sample_count=len(valid_prices),
        query=query,
        source=source,
        platforms_used=platforms_used,
        raw_count=len(raw_samples),
        sold_count=sold_count,
        outlier_count=len(cleaned_prices) - len(valid_prices),
        p25_krw=p25,
        p50_krw=p50,
        p75_krw=p75,
        recent_sold_count=sum(
            item.status == ListingStatus.SOLD
            and item.updated_at_ts is not None
            and max(0.0, now - item.updated_at_ts) <= 90 * 86_400
            for item in listings
            if item.price in valid_prices
        ),
        sample_listings=sample_listings,
        ask_to_sold_ratio=ask_to_sold_ratio,
        warehouse_sample_count=sum(
            item.is_warehouse for item, _price, _sold, _weight in valid_listing_samples
        ),
        warehouse_sold_count=sum(
            item.is_warehouse and sold for item, _price, sold, _weight in valid_listing_samples
        ),
        avg_semantic_similarity=(
            sum(item.semantic_score for item in listings if item.semantic_score is not None)
            / sum(item.semantic_score is not None for item in listings)
            if any(item.semantic_score is not None for item in listings)
            else None
        ),
    )


def _listing_age_days(item: MarketListing, now_ts: float) -> float:
    """Age using the source post timestamp or, for warehouse rows, first sighting."""
    timestamp = item.updated_at_ts
    if timestamp is None and item.first_seen_at:
        try:
            parsed = datetime.fromisoformat(item.first_seen_at.replace("Z", "+00:00"))
        except ValueError:
            return 0.0
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        timestamp = parsed.timestamp()
    return max(0.0, now_ts - timestamp) / 86_400 if timestamp is not None else 0.0

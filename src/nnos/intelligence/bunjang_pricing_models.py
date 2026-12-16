"""Core data models and shared text helpers for marketplace pricing."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from html import unescape
from typing import Literal

MIN_VALID_PRICE_KRW = 501
MAX_VALID_PRICE_KRW = 100_000_000
MIN_APPAREL_PRICE_KRW = 8_000
RECOMMENDATION_RATIO = 0.90

PriceSource = Literal[
    "bunjang_live",
    "karrot_live",
    "joongna_live",
    "fruitsfamily_live",
    "multi_kr_live",
    "global_ai_fallback",
]


class ListingStatus(StrEnum):
    """Public listing lifecycle as exposed by Bunjang's search payload."""

    AVAILABLE = "available"
    SOLD = "sold"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class MarketListing:
    """One normalized comparable listing from a public marketplace search."""

    title: str
    price: int
    status: ListingStatus = ListingStatus.UNKNOWN
    url: str = ""
    query: str = ""
    platform: str = "bunjang"
    updated_at_ts: float | None = None
    attributes: tuple[str, ...] = ()
    first_seen_at: str = ""
    is_warehouse: bool = False
    thumbnail_url: str = ""
    visual_similarity: float | None = None
    semantic_score: float | None = None
    is_similar_product: bool = False


@dataclass(frozen=True, slots=True)
class BunjangPriceEstimate:
    """Price evidence derived from live Bunjang listings.

    ``sample_count`` is the number of usable prices after advertisement,
    relevance, floor, and IQR-outlier filtering.  ``recommended_krw`` follows the
    shell's proven rule: 90% of the densest weighted cluster average, rounded to
    the nearest 1,000 won.
    """

    recommended_krw: int = 0
    min_krw: int = 0
    median_krw: int = 0
    max_krw: int = 0
    sample_count: int = 0
    query: str = ""
    source: PriceSource = "global_ai_fallback"
    platforms_used: tuple[str, ...] = ()
    raw_count: int = 0
    sold_count: int = 0
    outlier_count: int = 0
    used_wide_query: bool = False
    p25_krw: int = 0
    p50_krw: int = 0
    p75_krw: int = 0
    recent_sold_count: int = 0
    sample_listings: tuple[dict[str, object], ...] = ()
    ask_to_sold_ratio: float | None = None
    warehouse_sample_count: int = 0
    warehouse_sold_count: int = 0
    visual_reranked: bool = False
    visual_matched_count: int = 0
    avg_visual_similarity: float | None = None
    avg_semantic_similarity: float | None = None
    semantic_matched_count: int = 0
    semantic_reranked: bool = False
    judge_applied: bool = False
    judge_status: str = ""
    judge_candidate_count: int = 0
    judge_kept_count: int = 0
    judge_rejected_count: int = 0
    judge_rejections: tuple[dict[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class PriceDecision:
    """Final price selected after combining live evidence with the LLM fallback."""

    recommended_krw: int
    source: PriceSource
    estimate: BunjangPriceEstimate


def _compact_text(value: object) -> str:
    return re.sub(r"\s+", " ", unescape(str(value or ""))).strip()


def _contains_title_term(title: str, term: str) -> bool:
    normalized_term = _compact_text(term).casefold()
    compact_title = _compact_text(title).casefold()
    token = normalized_term.replace(" ", "")
    if re.fullmatch(r"[a-z0-9]{1,3}", token):
        return (
            re.search(
                rf"(?<![A-Za-z0-9]){re.escape(token)}(?![A-Za-z0-9])",
                compact_title,
                flags=re.IGNORECASE,
            )
            is not None
        )
    return normalized_term in compact_title or token in compact_title.replace(" ", "")

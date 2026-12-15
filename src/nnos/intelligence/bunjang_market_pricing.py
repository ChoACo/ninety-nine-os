"""Live cascading marketplace pricing ported from Ninety-Nine Shell.

The module is deliberately stdlib-only. ``BunjangMarketPriceClient`` uses
Bunjang's current public search API, then the public Karrot and Joongna search
pages if domestic samples remain insufficient. An injectable ``HttpTransport``
keeps tests deterministic, and every request failure degrades to the next tier.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from html.parser import HTMLParser
from typing import Any, Literal, Protocol, cast, runtime_checkable
from urllib.parse import quote, quote_plus, urlencode, urljoin
from urllib.request import Request, urlopen

from nnos.domain.catalog_copy import protect_vintage_price
from nnos.domain.enums import GenderTarget
from nnos.domain.normalization import is_luxury_brand
from nnos.gpu.semantic_reranker import LocalSemanticReranker
from nnos.intelligence.bunjang_pricing_filters import (  # noqa: F401
    _ACCESSORY_MISMATCH,
    _AD_WORD_RE,
    _BUNDLE_RE,
    _FEMALE_ONLY_TERMS,
    _KIDS_SIZE_RE,
    _KOREAN_BRAND_ALIASES,
    _MALE_ONLY_TERMS,
    _MIXED_MAN_RE,
    _PRICE_RE,
    _UNISEX_TERMS,
    AVAILABLE_WORDS,
    COMMON_NON_CLOTHING_TERMS,
    CORE_CATEGORY_RULES,
    GENDER_EXCLUSION_TERMS,
    KIDS_LISTING_TERMS,
    LOW_PRICE_CATEGORY_TERMS,
    NEW_RETAIL_TITLE_TERMS,
    QUERY_STOPWORD_KEYS,
    QUERY_STOPWORDS,
    SOLD_WORDS,
    UI_NOISE_KEYS,
    UI_NOISE_KEYWORDS,
    _absolute_thumbnail_url,
    _contains_audience_term,
    _core_category,
    _deduplicate_listings,
    _is_advertisement_title,
    _is_kids_listing,
    _is_other_gender_listing,
    _korean_brand_query_alias,
    _listing_attributes,
    _listing_rejection_reason,
    _minimum_price_for_query,
    _normalize_gender_target,
    _query_relevance_tokens,
    _registered_other_brand_conflict,
    _row_is_advertisement,
    _thumbnail_url,
    build_clean_query,
    build_search_query,
    build_wide_search_query,
    infer_status,
    market_brand_aliases,
    parse_price,
)
from nnos.intelligence.bunjang_pricing_models import (  # noqa: F401
    MAX_VALID_PRICE_KRW,
    MIN_APPAREL_PRICE_KRW,
    MIN_VALID_PRICE_KRW,
    RECOMMENDATION_RATIO,
    BunjangPriceEstimate,
    ListingStatus,
    MarketListing,
    PriceDecision,
    PriceSource,
    _compact_text,
    _contains_title_term,
)
from nnos.intelligence.bunjang_pricing_stats import (  # noqa: F401
    _calculate_statistics,
    _density_peak_cluster,
    _listing_age_days,
    _listing_relevance_weight,
    _prefer_model_line_samples,
    _quantile,
    _weighted_quantile,
    clean_prices,
    recency_weight_for_age_days,
    remove_iqr_outliers,
)
from nnos.intelligence.deterministic_query import DeterministicQueryBuilder
from nnos.intelligence.visual_reranker import VisualMarketReranker
from nnos.ledger.market_warehouse_repo import MarketWarehouseRepository
from nnos.ledger.visual_vector_repo import VisualVectorRepository

# Keep the historical constant name as a compatibility alias; find_v2 itself
# returned 404 during the direct live verification on 2026-12-04.
BUNJANG_SEARCH_URL = "https://api.bunjang.co.kr/api/search/v8/web/search"
BUNJANG_FIND_URL = BUNJANG_SEARCH_URL
def _bunjang_price_concurrency() -> int:
    try:
        return max(1, min(12, int(os.environ.get("NNOS_BUNJANG_PRICE_CONCURRENCY", "5"))))
    except ValueError:
        return 5


_BUNJANG_PRICE_SEMAPHORE = threading.BoundedSemaphore(_bunjang_price_concurrency())

BUNJANG_SIMILAR_PRODUCTS_URL = "https://api.bunjang.co.kr/api/rec/v3/products/product-detail"
KARROT_SEARCH_URL = "https://www.daangn.com/kr/buy-sell/"
JOONGNA_SEARCH_URL = "https://web.joongna.com/search/"
FRUITSFAMILY_SEARCH_URL = "https://fruitsfamily.com/search/"
DEFAULT_TIMEOUT_SECONDS = 5.0
DEFAULT_USER_AGENT = "NinetyNineOS/2.1 (local desktop app)"
MIN_MARKET_SAMPLE_COUNT = 3
MAX_RESPONSE_BYTES = 5_000_000
HTML_FALLBACK_TIMEOUT_SECONDS = 3.0
PLATFORM_CIRCUIT_BREAKER_FAILURES = 3
PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS = 120.0

logger = logging.getLogger(__name__)


@runtime_checkable
class HttpTransport(Protocol):
    """Injectable synchronous GET transport for live marketplace data."""

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        """Execute an HTTP GET and return a decoded JSON mapping."""
        ...

    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        """Execute a GET and return a bounded decoded HTML document."""
        ...


class UrllibHttpTransport:
    """Default stdlib ``urllib.request`` implementation of ``HttpTransport``."""

    def __init__(self, *, timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        self._timeout_seconds = float(timeout_seconds)

    @property
    def timeout_seconds(self) -> float:
        """Return the effective per-request read timeout in seconds."""
        return self._timeout_seconds

    def get_json(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> Mapping[str, Any]:
        request = Request(url, headers=dict(headers), method="GET")
        effective_timeout = max(0.1, float(timeout_sec))
        with urlopen(request, timeout=effective_timeout) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("번개장터 응답이 5MB 제한을 초과했습니다.")
        decoded: object = json.loads(raw.decode("utf-8", errors="replace"))
        if not isinstance(decoded, Mapping):
            raise ValueError("번개장터 응답이 JSON 객체가 아닙니다.")
        return cast(Mapping[str, Any], decoded)

    def get_text(
        self,
        url: str,
        *,
        headers: Mapping[str, str],
        timeout_sec: float,
    ) -> str:
        request = Request(url, headers=dict(headers), method="GET")
        with urlopen(request, timeout=max(0.1, float(timeout_sec))) as response:
            raw = response.read(MAX_RESPONSE_BYTES + 1)
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError("마켓 검색 응답이 5MB 제한을 초과했습니다.")
        return bytes(raw).decode("utf-8", errors="replace")


@runtime_checkable
class BunjangPriceProvider(Protocol):
    """Structural contract used by the analysis pipeline and test fakes."""

    def estimate(
        self,
        *,
        brand: str = "",
        category: str = "",
        search_keywords: Sequence[str] | str | None = None,
        style_code: str = "",
        features: Sequence[str] | None = None,
        gender_target: GenderTarget | str = GenderTarget.MEN,
        market_tier: str = "",
        reference_image_path: str | None = None,
        model_line: str = "",
        bunjang_pid: str | None = None,
        ocr_summary: str = "",
        size: str = "",
    ) -> BunjangPriceEstimate:
        """Return live price evidence, or an empty estimate on any failure."""
        ...


def _parse_listing_timestamp(value: object) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
    else:
        text = _compact_text(value)
        if not text:
            return None
        try:
            timestamp = float(text)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            timestamp = parsed.timestamp()
    if not math.isfinite(timestamp) or timestamp <= 0:
        return None
    # Bunjang responses have exposed both seconds and millisecond epochs.
    return timestamp / 1_000 if timestamp > 100_000_000_000 else timestamp


def _listing_timestamp_from_mapping(row: Mapping[str, Any]) -> float | None:
    value = next(
        (
            row.get(key)
            for key in (
                "update_time",
                "updatedAt",
                "updated_at",
                "createdAt",
                "created_at",
                "regDate",
            )
            if row.get(key) is not None
        ),
        None,
    )
    return _parse_listing_timestamp(value)


def _parse_rows(
    rows: Sequence[object],
    *,
    query: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    platform: str = "bunjang",
    gender_scope: Literal["strict", "broad"] = "strict",
    is_similar_product: bool = False,
) -> list[MarketListing]:
    listings: list[MarketListing] = []
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        if _row_is_advertisement(row):
            continue
        title = _compact_text(row.get("name") or row.get("title") or row.get("productName"))
        price = parse_price(row.get("price") or row.get("productPrice"))
        if not title or price is None:
            continue
        status_code = str(row.get("status") or "").strip()
        status = _platform_status(status_code)
        product_id = _compact_text(row.get("pid"))
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=status,
            url=(f"https://m.bunjang.co.kr/products/{product_id}" if product_id else ""),
            query=query,
            platform=platform,
            updated_at_ts=_listing_timestamp_from_mapping(row),
            attributes=_listing_attributes(row),
            thumbnail_url=_absolute_thumbnail_url(_thumbnail_url(row), platform),
            is_similar_product=is_similar_product,
        )
        if _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            continue
        listings.append(listing)
    return _deduplicate_listings(listings)


def _platform_status(value: object) -> ListingStatus:
    text = _compact_text(value).casefold()
    if text in {"", "0", "1", "selling", "available", "instock"}:
        return ListingStatus.AVAILABLE
    inferred = infer_status(text)
    if inferred != ListingStatus.UNKNOWN:
        return inferred
    if text in {"2", "sold", "soldout", "sold_out", "completed", "closed", "거래완료"}:
        return ListingStatus.SOLD
    return ListingStatus.UNKNOWN


class _HtmlNode:
    """Small stdlib-only HTML tree node used for public listing cards."""

    __slots__ = ("tag", "attrs", "parent", "children", "parts")

    def __init__(
        self,
        tag: str,
        attrs: Mapping[str, str | None] | None = None,
        parent: _HtmlNode | None = None,
    ) -> None:
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.parent = parent
        self.children: list[_HtmlNode] = []
        self.parts: list[str] = []

    def text(self) -> str:
        chunks = list(self.parts)
        for child in self.children:
            chunks.append(child.text())
        return _compact_text(" ".join(chunks))

    def descendants(self) -> Iterable[_HtmlNode]:
        yield self
        for child in self.children:
            yield from child.descendants()


class _ListingHtmlParser(HTMLParser):
    """Build only the small tree needed for JSON-LD and anchor card parsing."""

    _VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _HtmlNode("document")
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self._stack[-1]
        node = _HtmlNode(tag.casefold(), dict(attrs), parent)
        parent.children.append(node)
        if tag.casefold() not in self._VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        parent = self._stack[-1]
        parent.children.append(_HtmlNode(tag.casefold(), dict(attrs), parent))

    def handle_endtag(self, tag: str) -> None:
        target = tag.casefold()
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == target:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].parts.append(data)


def _walk_mappings(value: object) -> Iterable[Mapping[str, Any]]:
    if isinstance(value, Mapping):
        yield cast(Mapping[str, Any], value)
        for child in value.values():
            yield from _walk_mappings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _walk_mappings(child)


def _mapping_price(mapping: Mapping[str, Any]) -> int | None:
    raw = next(
        (
            mapping.get(key)
            for key in ("price", "salePrice", "productPrice", "amount", "sellPrice")
            if mapping.get(key) is not None
        ),
        None,
    )
    if raw is None and isinstance(mapping.get("offers"), Mapping):
        offer = cast(Mapping[str, Any], mapping["offers"])
        currency = str(offer.get("priceCurrency") or "KRW").upper()
        if currency != "KRW":
            return None
        raw = next(
            (
                offer.get(key)
                for key in ("price", "lowPrice", "amount")
                if offer.get(key) is not None
            ),
            None,
        )
    return parse_price(raw)


def _parse_json_market_listings(
    payload: object,
    *,
    query: str,
    platform: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    gender_scope: Literal["strict", "broad"] = "strict",
) -> list[MarketListing]:
    listings: list[MarketListing] = []
    for mapping in _walk_mappings(payload):
        candidate = mapping.get("item") if isinstance(mapping.get("item"), Mapping) else mapping
        if not isinstance(candidate, Mapping):
            continue
        title_value = next(
            (
                candidate.get(key)
                for key in ("title", "name", "productName", "subject")
                if candidate.get(key)
            ),
            None,
        )
        price = _mapping_price(candidate)
        if not title_value or price is None or _row_is_advertisement(candidate):
            continue
        title = _compact_text(title_value)
        status_value = next(
            (
                candidate.get(key)
                for key in ("status", "state", "saleStatus", "availability", "soldOut")
                if candidate.get(key) is not None
            ),
            None,
        )
        offer = candidate.get("offers")
        if status_value is None and isinstance(offer, Mapping):
            status_value = offer.get("availability")
        if isinstance(status_value, bool):
            status = ListingStatus.SOLD if status_value else ListingStatus.AVAILABLE
        else:
            status = _platform_status(status_value)
        url_value = next(
            (
                candidate.get(key)
                for key in ("url", "link", "productUrl", "path")
                if candidate.get(key)
            ),
            None,
        )
        if not url_value and platform == "bunjang" and candidate.get("pid"):
            url_value = f"https://m.bunjang.co.kr/products/{_compact_text(candidate.get('pid'))}"
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=status,
            url=str(url_value or ""),
            query=query,
            platform=platform,
            updated_at_ts=_listing_timestamp_from_mapping(candidate),
            attributes=_listing_attributes(candidate),
            thumbnail_url=_absolute_thumbnail_url(_thumbnail_url(candidate), platform),
        )
        if not _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            listings.append(listing)
    return _deduplicate_listings(listings)


def _parse_html_market_listings(
    html: str,
    *,
    base_url: str,
    query: str,
    platform: str,
    brand: str,
    category: str,
    gender_target: GenderTarget,
    gender_scope: Literal["strict", "broad"] = "strict",
) -> list[MarketListing]:
    parser = _ListingHtmlParser()
    parser.feed(html)
    listings: list[MarketListing] = []
    for script in parser.root.descendants():
        script_type = str(script.attrs.get("type") or "").casefold()
        script_id = str(script.attrs.get("id") or "").casefold()
        if script.tag != "script" or not (
            script_type == "application/ld+json" or script_id == "__next_data__"
        ):
            continue
        try:
            payload: object = json.loads(" ".join(script.parts).strip())
        except (TypeError, json.JSONDecodeError):
            continue
        parsed_json_listings = _parse_json_market_listings(
            payload,
            query=query,
            platform=platform,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        )
        listings.extend(
            replace(item, url=urljoin(base_url, item.url) if item.url else "")
            for item in parsed_json_listings
        )

    marker = "/kr/buy-sell/" if platform == "karrot" else "/product/"
    for anchor in parser.root.descendants():
        href = str(anchor.attrs.get("href") or "")
        absolute_url = urljoin(base_url, href)
        path = absolute_url.split("?", maxsplit=1)[0]
        if platform == "fruitsfamily":
            valid_path = re.search(r"/products?/[^/]+/?$", path) is not None
        else:
            valid_path = marker in path and (
                platform != "joongna" or re.search(r"/product/\d+/?$", path) is not None
            )
        if not valid_path:
            continue
        card = anchor
        price = parse_price(anchor.text())
        while (
            price is None
            and card.parent is not None
            and card.parent.tag not in {"body", "html", "document"}
        ):
            card = card.parent
            price = parse_price(card.text())
        if price is None:
            continue
        text = card.text()
        title = _compact_text(anchor.attrs.get("aria-label") or anchor.attrs.get("title"))
        if not title:
            image = next((node for node in anchor.descendants() if node.tag == "img"), None)
            if image is not None:
                title = _compact_text(image.attrs.get("alt"))
        if not title:
            match = _PRICE_RE.search(text)
            title = _compact_text(text[: match.start()] if match else text)
        title = re.sub(r"\s*(?:이미지|상품 이미지)$", "", title).strip()
        image_url = ""
        for node in card.descendants():
            if node.tag != "img":
                continue
            image_url = str(
                node.attrs.get("src")
                or node.attrs.get("data-src")
                or node.attrs.get("data-original")
                or node.attrs.get("data-lazy-src")
                or ""
            ).strip()
            if image_url:
                image_url = urljoin(base_url, image_url)
                break
        listing = MarketListing(
            title=title[:240],
            price=price,
            status=infer_status(text),
            url=absolute_url,
            query=query,
            platform=platform,
            thumbnail_url=image_url,
        )
        if title and not _listing_rejection_reason(
            listing,
            brand=brand,
            category=category,
            gender_target=gender_target,
            gender_scope=gender_scope,
        ):
            listings.append(listing)
    return _deduplicate_listings(listings)


def _platforms_in_order(listings: Sequence[MarketListing]) -> tuple[str, ...]:
    order = ("bunjang", "karrot", "joongna", "fruitsfamily")
    found = {listing.platform for listing in listings}
    return tuple(platform for platform in order if platform in found)


def _market_source(listings: Sequence[MarketListing]) -> PriceSource:
    platforms = _platforms_in_order(listings)
    if len(platforms) > 1:
        return "multi_kr_live"
    if platforms == ("bunjang",):
        return "bunjang_live"
    if platforms == ("karrot",):
        return "karrot_live"
    if platforms == ("joongna",):
        return "joongna_live"
    if platforms == ("fruitsfamily",):
        return "fruitsfamily_live"
    return "global_ai_fallback"


def _bunjang_search_rows(payload: Mapping[str, Any]) -> list[object] | None:
    """Select only primary grid results, excluding related/recommended blocks."""

    data = payload.get("data")
    if isinstance(data, Mapping):
        responses = data.get("responses")
        if isinstance(responses, Mapping):
            main_grid = responses.get("mainGrid")
            if isinstance(main_grid, Mapping):
                search_response = main_grid.get("searchResponse")
                if isinstance(search_response, Mapping):
                    rows = search_response.get("data")
                    if isinstance(rows, list):
                        return rows
    legacy_rows = payload.get("list")
    return legacy_rows if isinstance(legacy_rows, list) else None


class BunjangMarketPriceClient:
    """Cascade through public domestic searches, then use a global AI estimate."""

    def __init__(
        self,
        *,
        transport: HttpTransport | None = None,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        user_agent: str = DEFAULT_USER_AGENT,
        page_size: int = 60,
        min_samples: int = MIN_MARKET_SAMPLE_COUNT,
        warehouse_repository: MarketWarehouseRepository | None = None,
        visual_reranker: VisualMarketReranker | None = None,
        semantic_reranker: LocalSemanticReranker | None = None,
        request_interval_seconds: float = 0.0,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError(f"timeout_seconds must be > 0, got {timeout_seconds}")
        if page_size < 1:
            raise ValueError(f"page_size must be >= 1, got {page_size}")
        self._transport = transport or UrllibHttpTransport(timeout_seconds=timeout_seconds)
        self._timeout_seconds = float(timeout_seconds)
        self._page_size = int(page_size)
        self._min_samples = max(1, int(min_samples))
        if request_interval_seconds < 0:
            raise ValueError("request_interval_seconds must be non-negative")
        self._request_interval_seconds = float(request_interval_seconds)
        self._request_lock = threading.Lock()
        self._last_request_at = 0.0
        self.warehouse_repository = warehouse_repository
        self.visual_reranker = visual_reranker or (
            VisualMarketReranker(VisualVectorRepository(warehouse_repository.db))
            if warehouse_repository is not None
            else None
        )
        self.semantic_reranker = semantic_reranker or LocalSemanticReranker()
        self._headers: dict[str, str] = {
            "User-Agent": user_agent,
            "Accept": "application/json",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
            "Origin": "https://m.bunjang.co.kr",
            "Referer": "https://m.bunjang.co.kr/",
        }
        self._platform_error_counts = {"karrot": 0, "joongna": 0, "fruitsfamily": 0}
        self._platform_cooldown_until = {
            "karrot": 0.0,
            "joongna": 0.0,
            "fruitsfamily": 0.0,
        }
        self._platform_circuit_lock = threading.Lock()
        self._bunjang_error_count = 0
        self._bunjang_cooldown_until = 0.0

    @property
    def timeout_seconds(self) -> float:
        """Return the effective per-request timeout in seconds."""
        return self._timeout_seconds

    def fetch_similar_products(
        self,
        bunjang_pid: str,
        *,
        brand: str = "",
        category: str = "",
        gender_target: GenderTarget | str = GenderTarget.MEN,
        model_line: str = "",
    ) -> list[MarketListing]:
        """Fetch the product-detail recommendation block observed on Bunjang.

        The public web product-detail client calls
        ``/api/rec/v3/products/product-detail?pid=...`` and returns related rows
        under ``data.data``. Any API, authorization, or schema failure is a safe
        empty result so regular keyword search remains available.
        """
        pid = _compact_text(bunjang_pid)
        if not pid or not pid.isdigit():
            return []
        try:
            with _BUNJANG_PRICE_SEMAPHORE:
                self._pace_request()
                payload = self._transport.get_json(
                    f"{BUNJANG_SIMILAR_PRODUCTS_URL}?{urlencode({'pid': pid})}",
                    headers=self._headers,
                    timeout_sec=self._timeout_seconds,
                )
            data = payload.get("data")
            rows = data.get("data") if isinstance(data, Mapping) else None
            if not isinstance(rows, list):
                return []
            query = " ".join(part for part in (brand, _core_category(category)) if part)
            normalized_rows = [
                {
                    **dict(row),
                    "name": row.get("productName") or row.get("name") or row.get("title"),
                    "price": row.get("productPrice") or row.get("price"),
                    "isAd": row.get("isAd", row.get("ad", False)),
                }
                for row in rows
                if isinstance(row, Mapping)
            ]
            listings = _parse_rows(
                normalized_rows,
                query=query,
                brand=brand,
                category=category,
                gender_target=_normalize_gender_target(gender_target),
                platform="bunjang",
                is_similar_product=True,
            )
            preferred = _prefer_model_line_samples(listings, model_line=model_line)
            return preferred
        except Exception as exc:
            logger.info("Bunjang similar-product lookup failed safely (pid=%s): %s", pid, exc)
            return []

    def estimate(
        self,
        *,
        brand: str = "",
        category: str = "",
        search_keywords: Sequence[str] | str | None = None,
        style_code: str = "",
        features: Sequence[str] | None = None,
        gender_target: GenderTarget | str = GenderTarget.MEN,
        market_tier: str = "",
        reference_image_path: str | None = None,
        model_line: str = "",
        bunjang_pid: str | None = None,
        ocr_summary: str = "",
        size: str = "",
    ) -> BunjangPriceEstimate:
        """Return live evidence using Bunjang → Karrot → Joongna priority."""

        target = _normalize_gender_target(gender_target)
        high_end_request = str(market_tier or "").strip().upper() == "HIGH_END" or is_luxury_brand(
            brand
        )
        deterministic_queries = DeterministicQueryBuilder.build(
            canonical_brand=brand,
            core_category=_core_category(category),
            gender_target=target,
            style_code=style_code,
            model_line=model_line,
            size=size,
        )
        ordered_queries = deterministic_queries.queries
        narrow_query = (ordered_queries[0] if ordered_queries else "") or build_search_query(
            None,
            brand=brand,
            category=category,
            gender_target=target,
        )
        wide_query = next(
            (query for query in ordered_queries if query.casefold() != narrow_query.casefold()),
            "",
        ) or build_wide_search_query(
            brand=brand,
            category=category,
            gender_target=target,
        )
        effective_query = narrow_query
        # Search all four marketplaces and Bunjang's related-product endpoint as
        # one bounded fan-out; a healthy Bunjang result never suppresses peers.
        with ThreadPoolExecutor(max_workers=5) as executor:
            bunjang_future = (
                executor.submit(
                    self._fetch_bunjang,
                    narrow_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
                if narrow_query
                else None
            )
            similar_future = (
                executor.submit(
                    self.fetch_similar_products,
                    bunjang_pid,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    model_line=model_line,
                )
                if bunjang_pid
                else None
            )
            platforms_future = (
                executor.submit(
                    self._fetch_fallback_platforms,
                    ("karrot", "joongna", "fruitsfamily"),
                    narrow_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
                if narrow_query
                else None
            )
            listings = list(bunjang_future.result()) if bunjang_future is not None else []
            if similar_future is not None:
                listings.extend(similar_future.result())
            if platforms_future is not None:
                listings.extend(platforms_future.result())
        listings = _deduplicate_listings(listings)

        def calculate(
            selected: Sequence[MarketListing],
            *,
            query: str,
            source: PriceSource,
            platforms: tuple[str, ...],
        ) -> BunjangPriceEstimate:
            prioritized = _prefer_model_line_samples(
                selected, model_line=model_line, style_code=style_code
            )
            return _calculate_statistics(
                prioritized,
                query=query,
                source=source,
                platforms_used=platforms,
                style_code=style_code,
                features=features or (),
            )

        def finalize(
            selected: Sequence[MarketListing],
            *,
            query: str,
            source: PriceSource,
            used_wide: bool = False,
        ) -> BunjangPriceEstimate:
            merged = list(selected)
            repository = self.warehouse_repository
            if repository is not None:
                repository.upsert_listings(
                    [
                        {
                            "platform": item.platform,
                            "title": item.title,
                            "price_krw": item.price,
                            "status": item.status.value,
                            "listing_url": item.url,
                            "thumbnail_url": item.thumbnail_url,
                            "posted_at_ts": item.updated_at_ts,
                        }
                        for item in selected
                    ],
                    brand_key=brand,
                    category_key=_core_category(category),
                    gender_target=target.value,
                    is_kids=target == GenderTarget.KIDS,
                )
                local_rows = repository.list_bucket(
                    brand_key=brand,
                    category_key=_core_category(category),
                    is_kids=target == GenderTarget.KIDS,
                    since=datetime.now(UTC) - timedelta(days=180),
                    limit=80,
                )
                if local_rows:
                    from nnos.gpu.text_embedder import LocalDenseTextEmbedder

                    embedder = LocalDenseTextEmbedder()
                    repository.index_unembedded_texts(
                        embedder, model_id=embedder.model_id, limit=256
                    )
                    semantic_rows = repository.search_semantic_listings(
                        " ".join(part for part in (brand, model_line, style_code, query) if part),
                        embedder=embedder,
                        model_id=embedder.model_id,
                        threshold=0.72,
                        limit=80,
                        brand_key=brand,
                        category_key=_core_category(category),
                    )
                    known = {
                        (str(row.get("platform") or ""), str(row.get("remote_key") or ""))
                        for row in local_rows
                    }
                    for row in semantic_rows:
                        identity = (
                            str(row.get("platform") or ""),
                            str(row.get("remote_key") or ""),
                        )
                        if identity in known:
                            continue
                        local_rows.append(row)
                        known.add(identity)
                for row in local_rows:
                    title = str(row.get("title") or "")
                    posted = row.get("posted_at_ts")
                    posted_ts = float(posted) if isinstance(posted, int | float) else None
                    status = (
                        ListingStatus.SOLD
                        if str(row.get("status") or "").upper() == "SOLD"
                        else ListingStatus.AVAILABLE
                    )
                    warehouse_listing = MarketListing(
                        title=title,
                        price=int(row.get("price_krw") or 0),
                        status=status,
                        url=str(row.get("listing_url") or ""),
                        query=query,
                        platform=str(row.get("platform") or "bunjang"),
                        updated_at_ts=posted_ts,
                        first_seen_at=str(row.get("first_seen_at") or ""),
                        is_warehouse=True,
                        thumbnail_url=str(row.get("thumbnail_url") or ""),
                        semantic_score=(
                            float(row["semantic_similarity"])
                            if isinstance(row.get("semantic_similarity"), int | float)
                            else None
                        ),
                    )
                    if _listing_rejection_reason(
                        warehouse_listing,
                        brand=brand,
                        category=category,
                        gender_target=target,
                        gender_scope="strict",
                    ):
                        continue
                    merged.append(warehouse_listing)
            merged_listings = _deduplicate_listings(merged)
            visual_reranked = False
            visual_matched_count = 0
            avg_visual_similarity: float | None = None
            semantic_matched_count = 0
            if reference_image_path and self.visual_reranker is not None:
                merged_listings = merged_listings[:80]
                (
                    merged_listings,
                    visual_reranked,
                    visual_matched_count,
                    avg_visual_similarity,
                ) = self.visual_reranker.rerank(reference_image_path, merged_listings)
            semantic_context = " | ".join(
                part
                for part in (
                    brand,
                    model_line,
                    style_code,
                    size,
                    _core_category(category),
                    str(search_keywords or ""),
                    ocr_summary,
                )
                if part
            )
            if merged_listings:
                scores = self.semantic_reranker.score(
                    semantic_context,
                    [
                        f"[{item.platform}] {item.title} ({item.status.value})"
                        for item in merged_listings
                    ],
                )
                if len(scores) == len(merged_listings):
                    scored_count = len(scores)
                    merged_listings = [
                        replace(item, semantic_score=min(1.0, max(0.0, float(score))))
                        for item, score in zip(merged_listings, scores, strict=True)
                    ]
                    available_scores = [item.semantic_score for item in merged_listings]
                    matched = [score for score in available_scores if score is not None]
                    if scored_count >= 5 and sum(score >= 0.55 for score in matched) >= 3:
                        merged_listings = [
                            item
                            for item in merged_listings
                            if item.semantic_score is None or item.semantic_score >= 0.42
                        ]
                    semantic_matched_count = sum(
                        item.semantic_score is not None for item in merged_listings
                    )
            actual_source = _market_source(merged_listings) if merged_listings else source
            result = calculate(
                merged_listings,
                query=query,
                source=actual_source,
                platforms=_platforms_in_order(merged_listings),
            )
            if result.sample_count < self._min_samples:
                result = replace(result, source=source)
            return replace(
                result,
                used_wide_query=used_wide,
                visual_reranked=visual_reranked,
                visual_matched_count=visual_matched_count,
                avg_visual_similarity=avg_visual_similarity,
                avg_semantic_similarity=result.avg_semantic_similarity,
                semantic_matched_count=semantic_matched_count,
                semantic_reranked=semantic_matched_count > 0,
            )

        queried = {narrow_query.casefold()} if narrow_query else set()
        bunjang_listings = _deduplicate_listings(listings)
        bunjang_estimate = calculate(
            bunjang_listings,
            query=narrow_query,
            source="bunjang_live",
            platforms=("bunjang",) if bunjang_listings else (),
        )
        high_end_request = high_end_request or (
            bunjang_estimate.sample_count >= self._min_samples
            and (bunjang_estimate.p50_krw or bunjang_estimate.median_krw) >= 150_000
        )
        if bunjang_estimate.sample_count >= self._min_samples:
            if not high_end_request:
                return finalize(bunjang_listings, query=narrow_query, source="bunjang_live")

        allow_adult_fallback = target != GenderTarget.KIDS
        used_wide_query = False
        # Expand through code → model Korean/English → general Korean/English.
        # Similar-product samples remain in the pool and get extra evidence
        # weight; all candidates still pass the same ad/category/gender filters.
        for candidate_query in ordered_queries[1:]:
            normalized_candidate = candidate_query.casefold()
            if not candidate_query or normalized_candidate in queried:
                continue
            if bunjang_estimate.sample_count >= self._min_samples:
                break
            queried.add(normalized_candidate)
            candidate_rows = self._fetch_bunjang(
                candidate_query,
                brand=brand,
                category=category,
                gender_target=target,
            )
            listings.extend(candidate_rows)
            if candidate_rows:
                effective_query = candidate_query
                used_wide_query = True
            bunjang_listings = _deduplicate_listings(listings)
            bunjang_estimate = calculate(
                bunjang_listings,
                query=effective_query,
                source="bunjang_live",
                platforms=("bunjang",) if bunjang_listings else (),
            )
        if bunjang_estimate.sample_count >= self._min_samples and not high_end_request:
            return finalize(
                bunjang_listings,
                query=effective_query,
                source="bunjang_live",
                used_wide=used_wide_query,
            )

        if bunjang_estimate.sample_count < self._min_samples and (
            wide_query and (wide_query.casefold() not in queried or target == GenderTarget.KIDS)
        ):
            wide_listings = self._fetch_bunjang(
                wide_query,
                brand=brand,
                category=category,
                gender_target=target,
                gender_scope=("broad" if allow_adult_fallback else "strict"),
            )
            listings.extend(wide_listings)
            queried.add(wide_query.casefold())
            if wide_listings:
                used_wide_query = True
                effective_query = wide_query

        listings = _deduplicate_listings(listings)
        bunjang_estimate = calculate(
            listings,
            query=effective_query,
            source="bunjang_live",
            platforms=("bunjang",) if listings else (),
        )
        if bunjang_estimate.sample_count >= self._min_samples:
            if not high_end_request:
                return finalize(
                    listings,
                    query=effective_query,
                    source="bunjang_live",
                    used_wide=used_wide_query,
                )

        if target == GenderTarget.KIDS and bunjang_estimate.sample_count < self._min_samples:
            adult_fallback_query = build_clean_query(
                None,
                brand=brand,
                category=category,
                features=features,
                include_feature=False,
                gender_target=GenderTarget.UNISEX,
            )
            if adult_fallback_query:
                adult_listings = self._fetch_bunjang(
                    adult_fallback_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    gender_scope="broad",
                )
                listings.extend(adult_listings)
                if adult_listings:
                    effective_query = adult_fallback_query
                    allow_adult_fallback = True
                    listings = _deduplicate_listings(listings)
                    bunjang_estimate = calculate(
                        listings,
                        query=effective_query,
                        source="bunjang_live",
                        platforms=("bunjang",),
                    )
                    if bunjang_estimate.sample_count >= self._min_samples:
                        if not high_end_request:
                            return finalize(
                                listings,
                                query=effective_query,
                                source="bunjang_live",
                                used_wide=used_wide_query,
                            )

        korean_alias = _korean_brand_query_alias(brand)
        if korean_alias is not None and narrow_query and allow_adult_fallback:
            alias_query = build_clean_query(
                search_keywords,
                brand=korean_alias,
                category=category,
                features=features,
                include_feature=True,
                gender_target=target,
            )
            if alias_query and alias_query.casefold() not in {
                narrow_query.casefold(),
                wide_query.casefold(),
            }:
                alias_listings = self._fetch_bunjang(
                    alias_query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                    gender_scope=("broad" if allow_adult_fallback else "strict"),
                )
                listings.extend(alias_listings)
                if alias_listings:
                    effective_query = alias_query
                    listings = _deduplicate_listings(listings)
                    alias_estimate = calculate(
                        listings,
                        query=effective_query,
                        source="bunjang_live",
                        platforms=("bunjang",) if listings else (),
                    )
                    bunjang_estimate = alias_estimate
                    if alias_estimate.sample_count >= self._min_samples:
                        if not high_end_request:
                            return finalize(
                                listings,
                                query=effective_query,
                                source="bunjang_live",
                                used_wide=used_wide_query,
                            )

        fallback_query = wide_query or narrow_query
        listings = _deduplicate_listings(listings)
        estimate = calculate(
            listings,
            query=fallback_query,
            source=_market_source(listings),
            platforms=_platforms_in_order(listings),
        )
        if estimate.sample_count >= self._min_samples:
            return finalize(
                listings,
                query=fallback_query,
                source=estimate.source,
                used_wide=used_wide_query,
            )

        # Fewer than three domestic comparables are not a live-market quote.
        # The writing-stage LLM suggestion is treated as the global resale
        # fallback (KREAM/eBay/Grailed-style comparables), then vintage-guarded.
        return finalize(
            listings,
            query=fallback_query,
            source="global_ai_fallback",
            used_wide=used_wide_query,
        )

    def _build_bunjang_url(self, query: str) -> str:
        params = urlencode(
            {
                "q": query,
                "size": min(self._page_size, 60),
                "policyKey": "pw.product.keyword",
            }
        )
        return f"{BUNJANG_SEARCH_URL}?{params}"

    def _pace_request(self) -> None:
        """Apply optional serialized request spacing for background harvesting."""
        if self._request_interval_seconds <= 0:
            return
        with self._request_lock:
            elapsed = time.monotonic() - self._last_request_at
            if elapsed < self._request_interval_seconds:
                time.sleep(self._request_interval_seconds - elapsed)
            self._last_request_at = time.monotonic()

    def _fetch_bunjang(
        self,
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        with self._platform_circuit_lock:
            if self._bunjang_cooldown_until > time.monotonic():
                return []
        try:
            self._pace_request()
            payload = self._transport.get_json(
                self._build_bunjang_url(query),
                headers=self._headers,
                timeout_sec=self._timeout_seconds,
            )
            rows = _bunjang_search_rows(payload)
            if rows is not None:
                payload = {"list": rows}
            listings = _parse_json_market_listings(
                payload,
                query=query,
                platform="bunjang",
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )
            with self._platform_circuit_lock:
                self._bunjang_error_count = 0
                self._bunjang_cooldown_until = 0.0
            return listings
        except Exception as exc:
            with self._platform_circuit_lock:
                self._bunjang_error_count += 1
                if self._bunjang_error_count >= PLATFORM_CIRCUIT_BREAKER_FAILURES:
                    self._bunjang_cooldown_until = (
                        time.monotonic() + PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            logger.warning("Bunjang market search failed (query=%r): %s", query, exc)
            return []

    def _fetch_html_platform(
        self,
        platform: Literal["karrot", "joongna", "fruitsfamily"],
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        with self._platform_circuit_lock:
            if self._platform_cooldown_until[platform] > time.monotonic():
                logger.warning(
                    "Skipping %s market search during circuit-breaker cooldown",
                    platform,
                )
                return []
        if platform == "karrot":
            url = f"{KARROT_SEARCH_URL}?{urlencode({'search': query})}"
            origin = "https://www.daangn.com"
        elif platform == "joongna":
            url = f"{JOONGNA_SEARCH_URL}{quote(query, safe='')}"
            origin = "https://web.joongna.com"
        else:
            url = f"{FRUITSFAMILY_SEARCH_URL}{quote_plus(query)}"
            origin = "https://fruitsfamily.com"
        headers = {
            "User-Agent": self._headers["User-Agent"],
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "ko-KR,ko;q=0.9,en;q=0.5",
            "Referer": f"{origin}/",
        }
        try:
            self._pace_request()
            get_text = getattr(self._transport, "get_text", None)
            if not callable(get_text):
                raise TypeError("HTTP transport does not support public HTML GET")
            html = get_text(
                url,
                headers=headers,
                timeout_sec=min(HTML_FALLBACK_TIMEOUT_SECONDS, self._timeout_seconds),
            )
            with self._platform_circuit_lock:
                self._platform_error_counts[platform] = 0
                self._platform_cooldown_until[platform] = 0.0
            return _parse_html_market_listings(
                html,
                base_url=url,
                query=query,
                platform=platform,
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )
        except Exception as exc:
            with self._platform_circuit_lock:
                self._platform_error_counts[platform] += 1
                if self._platform_error_counts[platform] >= PLATFORM_CIRCUIT_BREAKER_FAILURES:
                    self._platform_cooldown_until[platform] = (
                        time.monotonic() + PLATFORM_CIRCUIT_BREAKER_COOLDOWN_SECONDS
                    )
            logger.warning(
                "%s market search failed (query=%r): %s",
                {
                    "karrot": "Karrot",
                    "joongna": "Joongna",
                    "fruitsfamily": "FruitsFamily",
                }[platform],
                query,
                exc,
            )
            return []

    def _fetch_fallback_platforms(
        self,
        platforms: Sequence[Literal["karrot", "joongna", "fruitsfamily"]],
        query: str,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget,
        gender_scope: Literal["strict", "broad"] = "strict",
    ) -> list[MarketListing]:
        """Query independent public fallback sites concurrently and isolate errors."""

        def fetch(platform: Literal["karrot", "joongna", "fruitsfamily"]) -> list[MarketListing]:
            return self._fetch_html_platform(
                platform,
                query,
                brand=brand,
                category=category,
                gender_target=gender_target,
                gender_scope=gender_scope,
            )

        with ThreadPoolExecutor(max_workers=3) as executor:
            results = executor.map(fetch, platforms)
        return [listing for platform_listings in results for listing in platform_listings]

    def harvest_bucket(
        self,
        *,
        brand: str,
        category: str,
        gender_target: GenderTarget | str = GenderTarget.UNISEX,
    ) -> list[MarketListing]:
        """Collect one target bucket sequentially from all supported local markets."""
        target = _normalize_gender_target(gender_target)
        query_set = DeterministicQueryBuilder.build(
            canonical_brand=brand,
            core_category=_core_category(category),
            gender_target=target,
        )
        query = query_set.primary_korean_query or build_wide_search_query(
            brand=brand, category=category, gender_target=target
        )
        if not query:
            return []
        results = self._fetch_bunjang(
            query,
            brand=brand,
            category=category,
            gender_target=target,
        )
        for platform in ("joongna", "fruitsfamily"):
            results.extend(
                self._fetch_html_platform(
                    platform,
                    query,
                    brand=brand,
                    category=category,
                    gender_target=target,
                )
            )
        return _deduplicate_listings(results)


def resolve_market_recommended_price(
    *,
    estimate: BunjangPriceEstimate,
    llm_price_krw: int,
    vintage_tier: object,
    min_samples: int = MIN_MARKET_SAMPLE_COUNT,
) -> PriceDecision:
    """Combine live evidence with the LLM fallback and vintage price guard."""

    if estimate.sample_count >= max(1, int(min_samples)) and estimate.recommended_krw > 0:
        base_price = estimate.recommended_krw
        source = estimate.source
    else:
        base_price = 0 if isinstance(llm_price_krw, bool) else max(0, int(llm_price_krw))
        source = "global_ai_fallback"
    guarded_price = protect_vintage_price(base_price, vintage_tier) if base_price > 0 else 0
    return PriceDecision(
        recommended_krw=guarded_price,
        source=source,
        estimate=estimate,
    )


__all__ = [
    "AVAILABLE_WORDS",
    "BUNJANG_FIND_URL",
    "BUNJANG_SEARCH_URL",
    "BunjangMarketPriceClient",
    "BunjangPriceEstimate",
    "BunjangPriceProvider",
    "CORE_CATEGORY_RULES",
    "DEFAULT_TIMEOUT_SECONDS",
    "DEFAULT_USER_AGENT",
    "GENDER_EXCLUSION_TERMS",
    "HttpTransport",
    "JOONGNA_SEARCH_URL",
    "KARROT_SEARCH_URL",
    "ListingStatus",
    "MarketListing",
    "MIN_APPAREL_PRICE_KRW",
    "MIN_MARKET_SAMPLE_COUNT",
    "MIN_VALID_PRICE_KRW",
    "NEW_RETAIL_TITLE_TERMS",
    "MAX_VALID_PRICE_KRW",
    "PriceDecision",
    "PriceSource",
    "SOLD_WORDS",
    "UrllibHttpTransport",
    "build_clean_query",
    "build_search_query",
    "build_wide_search_query",
    "clean_prices",
    "infer_status",
    "market_brand_aliases",
    "parse_price",
    "remove_iqr_outliers",
    "recency_weight_for_age_days",
    "resolve_market_recommended_price",
]

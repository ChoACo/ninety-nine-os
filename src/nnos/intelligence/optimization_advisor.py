"""Rule-based, zero-AI-cost diagnostics for active Bunjang listings."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from datetime import date, datetime
from statistics import median
from typing import Any

from nnos.domain.catalog_copy import build_bunjang_hashtags
from nnos.domain.entities import KST, ChannelListing, Sku
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.domain.normalization import remove_title_color_words
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.intelligence.sales_learner import SalesPricingLearner, StoreSalesBenchmark
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.market_warehouse_repo import (
    MarketWarehouseRepository,
    normalize_bucket_key,
)
from nnos.ledger.optimization_repo import (
    DiagnosisCode,
    OptimizationProposal,
    OptimizationProposalRepository,
    ProposalType,
)
from nnos.ledger.sku_repo import SkuRepository

MINIMUM_LIST_PRICE_KRW = 5_000
RECENT_MODIFICATION_DAYS = 3
RECENT_REJECTION_DAYS = 14
RECENT_APPLICATION_DAYS = 14
LOW_EXPOSURE_DAILY_VIEWS = 0.7
GOOD_EXPOSURE_DAILY_VIEWS = 2.0
LOW_CONVERSION_MINIMUM_VIEWS = 30
LONG_UNSOLD_DAYS = 21


def _integer(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _parse_market_date(value: object) -> date | None:
    text = str(value or "").strip()
    if not text:
        return None
    match = re.fullmatch(r"(\d{4})[./-](\d{2})[./-](\d{2})", text)
    if match:
        try:
            return date(*(int(part) for part in match.groups()))
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=KST)
    return parsed.astimezone(KST).date()


class OptimizationAdvisor:
    """Analyze observed listing response and save editable rule-based proposals."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        now: datetime | None = None,
    ) -> None:
        self.db = db
        self._listings = ListingRepository(db)
        self._skus = SkuRepository(db)
        self._proposals = OptimizationProposalRepository(db)
        self._sales = SalesPricingLearner(db)
        self._warehouse = MarketWarehouseRepository(db)
        self._now = (now or datetime.now(KST)).astimezone(KST)

    def diagnose(
        self,
        *,
        ignore_recent_modified: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[OptimizationProposal]:
        """Persist newly identified proposals without calling any AI or web service."""
        created: list[OptimizationProposal] = []
        targets = self._listings.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            statuses=frozenset({ListingStatus.ACTIVE}),
        )
        for index, listing in enumerate(targets, start=1):
            sku = self._skus.get_sku(listing.sku_id)
            if progress_callback is not None:
                display = (
                    (sku.title or sku.brand or "상품")[:24]
                    if sku is not None
                    else f"상품 {index}"
                )
                progress_callback(index, len(targets), display)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            proposal = self._proposal_for_listing(
                listing,
                sku,
                ignore_recent_modified=ignore_recent_modified,
            )
            if proposal is not None:
                created.append(proposal)
        return created

    def _query_warehouse_price_signal(self, sku: Sku) -> dict[str, Any] | None:
        """PR-82 Stage 1: Re-query live market_warehouse_listings for fresh comparable prices."""
        brand_key = normalize_bucket_key(sku.brand)
        if not brand_key:
            return None
        category_key = normalize_bucket_key(sku.category)
        is_kids = str(sku.gender_target or "").upper() == "KIDS"
        try:
            rows = (
                self._warehouse.list_bucket(
                    brand_key=brand_key,
                    category_key=category_key,
                    is_kids=is_kids,
                    limit=200,
                )
                if category_key
                else []
            )
            if len(rows) < 3:
                with self.db.read_connection() as conn:
                    db_rows = conn.execute(
                        """
                        SELECT price_krw, status FROM market_warehouse_listings
                        WHERE brand_key = ? AND is_kids = ? AND price_krw >= 3000
                        ORDER BY COALESCE(posted_at_ts, 0) DESC, last_seen_at DESC
                        LIMIT 200;
                        """,
                        (brand_key, int(is_kids)),
                    ).fetchall()
                rows = [dict(r) for r in db_rows]
        except Exception:
            return None

        sold_prices: list[int] = []
        avail_prices: list[int] = []
        low_bound = max(3_000, int(sku.base_list_price_krw * 0.25))
        high_bound = max(50_000, int(sku.base_list_price_krw * 3.0))
        for row in rows:
            price = _integer(row.get("price_krw"))
            if price is None or not (low_bound <= price <= high_bound):
                continue
            if str(row.get("status") or "").upper() == "SOLD":
                sold_prices.append(price)
            else:
                avail_prices.append(price)

        all_prices = sold_prices + avail_prices
        if len(all_prices) < 3 and len(sold_prices) < 2:
            return None
        sold_med = int(round(median(sold_prices))) if sold_prices else None
        avail_med = int(round(median(avail_prices))) if avail_prices else None
        if sold_med is not None and len(sold_prices) >= 2:
            market_med = sold_med
        elif sold_med is not None and avail_med is not None:
            market_med = int(round(sold_med * 0.65 + avail_med * 0.35))
        else:
            market_med = int(round(median(all_prices)))
        market_med = ((market_med + 500) // 1_000) * 1_000
        gap_pct = (
            round(((sku.base_list_price_krw - market_med) / market_med) * 100.0, 1)
            if market_med > 0
            else 0.0
        )
        return {
            "market_median_krw": market_med,
            "sold_median_krw": sold_med,
            "available_median_krw": avail_med,
            "sold_count": len(sold_prices),
            "sample_count": len(all_prices),
            "price_gap_pct": gap_pct,
        }

    def _proposal_for_listing(
        self,
        listing: ChannelListing,
        sku: Sku,
        *,
        ignore_recent_modified: bool = False,
    ) -> OptimizationProposal | None:
        attributes = sku.attributes
        payload = listing.channel_payload
        registered_at = _parse_market_date(
            payload.get("bunjang_registered_at")
            or attributes.get("bunjang_registered_at")
            or listing.published_at
            or sku.first_listed_at
        )
        if registered_at is None:
            return None
        age_days = max(0, (self._now.date() - registered_at).days)
        if age_days < 7:
            return None

        modified_at = _parse_market_date(
            payload.get("bunjang_modified_at") or attributes.get("bunjang_modified_at")
        )
        if modified_at is not None and not ignore_recent_modified:
            days_since_modified = (self._now.date() - modified_at).days
            if 0 <= days_since_modified <= RECENT_MODIFICATION_DAYS:
                return None

        views = _integer(attributes.get("bunjang_views"))
        if views is None:
            views = _integer(payload.get("bunjang_views"))
        likes = _integer(attributes.get("bunjang_likes"))
        if likes is None:
            likes = _integer(payload.get("bunjang_likes"))
        if views is None and likes is None:
            return None
        average_views = views / max(1, age_days) if views is not None else None
        tier = str(attributes.get("market_tier") or "NON_MAINSTREAM").upper()
        benchmark = self._sales.store_benchmark(sku.brand, sku.category, tier)
        learned_days = benchmark.avg_days_to_sell if benchmark is not None else None
        price_wait_days = max(7, round(learned_days * 1.3)) if learned_days is not None else None
        price_wait_elapsed = (
            age_days > price_wait_days if price_wait_days is not None else age_days >= 7
        )
        season = str(attributes.get("garment_season") or "ALL_SEASON").upper()
        season_status = season_status_for_month(season, self._now.month)
        defer_markdown = attributes.get("defer_markdown_until_season") is True
        high_end_off_season = tier == "HIGH_END" and season_status == "OFF_SEASON"

        diagnosis: DiagnosisCode | None = None
        benchmark_view_resistance = (
            benchmark is not None
            and benchmark.avg_views_at_sale is not None
            and views is not None
            and views >= benchmark.avg_views_at_sale * 1.2
            and price_wait_elapsed
        )
        if (
            defer_markdown
            and tier == "HIGH_END"
            and not high_end_off_season
            and (
                (average_views is not None and average_views >= GOOD_EXPOSURE_DAILY_VIEWS)
                or (likes or 0) >= 2
            )
        ):
            diagnosis = "SEASON_READY"
        elif benchmark_view_resistance:
            diagnosis = "PRICE_RESISTANCE"
        elif (
            (age_days > price_wait_days if price_wait_days is not None else age_days >= 10)
            and views is not None
            and views >= LOW_CONVERSION_MINIMUM_VIEWS
            and (
                likes == 0
                or age_days
                >= (price_wait_days + 1 if price_wait_days is not None else LONG_UNSOLD_DAYS)
            )
        ):
            diagnosis = "LOW_CONVERSION"
        elif price_wait_elapsed and (
            (average_views is not None and average_views >= GOOD_EXPOSURE_DAILY_VIEWS)
            or (likes or 0) >= 2
        ):
            diagnosis = "PRICE_RESISTANCE"
        elif (
            age_days >= 7 and average_views is not None and average_views < LOW_EXPOSURE_DAILY_VIEWS
        ):
            diagnosis = "LOW_EXPOSURE"
        if diagnosis is None:
            return None
        applied: OptimizationProposal | None = None
        if self._proposals.is_recently_applied(
            sku.sku_id,
            diagnosis,
            within_days=RECENT_APPLICATION_DAYS,
            now=self._now,
        ):
            applied = self._proposals.recently_applied_proposal(
                sku.sku_id,
                diagnosis,
                within_days=RECENT_APPLICATION_DAYS,
                now=self._now,
            )
        if self._proposals.is_recently_rejected(
            sku.sku_id, diagnosis, within_days=RECENT_REJECTION_DAYS
        ):
            return None
        if self._proposals.has_approved_proposal(sku.sku_id, diagnosis):
            return None

        warehouse_signal = self._query_warehouse_price_signal(sku)
        current_payload = self._current_payload(
            sku,
            registered_at=registered_at,
            age_days=age_days,
            views=views,
            likes=likes,
            average_views=average_views,
            season_status=season_status,
            warehouse_signal=warehouse_signal,
        )
        proposed_payload = dict(current_payload)
        # Metadata is shown in the comparison view but is never written to SKU fields.
        proposed_payload.pop("metrics", None)
        proposal_type: ProposalType
        if diagnosis in {"PRICE_RESISTANCE", "SEASON_READY"}:
            proposal_type = "PRICE"
            self._set_price_proposal(
                proposed_payload,
                sku,
                tier=tier,
                defer_price=high_end_off_season,
                benchmark=benchmark,
                age_days=age_days,
                warehouse_signal=warehouse_signal,
            )
        elif diagnosis == "LOW_EXPOSURE":
            proposal_type = self._set_search_proposal(proposed_payload, sku)
        else:
            proposal_type = "COMBINED"
            self._set_description_proposal(proposed_payload, sku)
            self._set_price_proposal(
                proposed_payload,
                sku,
                tier=tier,
                defer_price=high_end_off_season,
                benchmark=benchmark,
                age_days=age_days,
                warehouse_signal=warehouse_signal,
            )

        if not self._has_actionable_change(current_payload, proposed_payload):
            return None
        if applied is not None and not self._price_must_fall_further(
            proposed_payload, applied
        ):
            # The same diagnosis was already applied and the new target is not a
            # deeper markdown; forced re-diagnosis must not resurrect PENDING.
            return None
        reason = self._reason_text(
            diagnosis,
            age_days=age_days,
            views=views,
            likes=likes,
            average_views=average_views,
            season_status=season_status,
            price_deferred=high_end_off_season,
            benchmark=benchmark,
            warehouse_signal=warehouse_signal,
            current_price=sku.base_list_price_krw,
            proposed_price=int(
                proposed_payload.get("base_list_price_krw", sku.base_list_price_krw)
            ),
        )
        return self._proposals.upsert_pending_proposal(
            sku_id=sku.sku_id,
            proposal_type=proposal_type,
            diagnosis_code=diagnosis,
            reason_text=reason,
            current_payload=current_payload,
            proposed_payload=proposed_payload,
            now=self._now,
        )

    @staticmethod
    def _current_payload(
        sku: Sku,
        *,
        registered_at: date,
        age_days: int,
        views: int | None,
        likes: int | None,
        average_views: float | None,
        season_status: str,
        warehouse_signal: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        hashtags = sku.attributes.get("hashtags")
        tags = [str(item) for item in hashtags] if isinstance(hashtags, (list, tuple)) else []
        return {
            "title": sku.title,
            "description": sku.description,
            "hashtags": tags,
            "base_list_price_krw": sku.base_list_price_krw,
            "metrics": {
                "registered_at": registered_at.isoformat(),
                "age_days": age_days,
                "views": views,
                "likes": likes,
                "average_views_per_day": (
                    round(average_views, 2) if average_views is not None else None
                ),
                "market_tier": str(sku.attributes.get("market_tier") or "NON_MAINSTREAM"),
                "garment_season": str(sku.attributes.get("garment_season") or "ALL_SEASON"),
                "season_status": season_status,
                "like_rate_pct": (
                    round((likes / views) * 100.0, 1)
                    if views is not None and views > 0 and likes is not None
                    else None
                ),
                "warehouse_signal": dict(warehouse_signal) if warehouse_signal else None,
            },
        }

    @staticmethod
    def _price_must_fall_further(
        proposed_payload: Mapping[str, Any], applied: OptimizationProposal
    ) -> bool:
        """Allow a re-proposal only when it proposes a deeper markdown."""
        proposed_price = proposed_payload.get("base_list_price_krw")
        applied_target = applied.proposed_payload.get("base_list_price_krw")
        return (
            isinstance(proposed_price, int)
            and not isinstance(proposed_price, bool)
            and isinstance(applied_target, int)
            and not isinstance(applied_target, bool)
            and proposed_price < applied_target
        )

    @staticmethod
    def _minimum_price_for_sku(sku: Sku, tier: str) -> int:
        attributes = sku.attributes
        if (
            str(attributes.get("rarity_class") or "").upper() == "CHEAP_NOBRAND"
            or sku.base_list_price_krw < 15_000
        ):
            return MINIMUM_LIST_PRICE_KRW
        evidence = attributes.get("bunjang_price_evidence")
        if isinstance(evidence, Mapping):
            sample_count = _integer(evidence.get("sample_count")) or 0
            sold_count = _integer(evidence.get("sold_count")) or 0
            if sample_count >= 5 or (sold_count >= 2 and sample_count >= 3):
                return MINIMUM_LIST_PRICE_KRW
        return 10_000 if tier == "NON_MAINSTREAM" else 15_000

    @staticmethod
    def _set_price_proposal(
        proposed: dict[str, Any],
        sku: Sku,
        *,
        tier: str,
        defer_price: bool,
        benchmark: StoreSalesBenchmark | None = None,
        age_days: int = 14,
        warehouse_signal: Mapping[str, Any] | None = None,
    ) -> None:
        if defer_price:
            return
        current = sku.base_list_price_krw
        minimum_price = OptimizationAdvisor._minimum_price_for_sku(sku, tier)
        minimum_for_reduction_cap = ((current * 85 + 99_999) // 100_000) * 1_000
        if benchmark is not None and benchmark.median_sold_price_krw < current:
            midpoint = (current + benchmark.median_sold_price_krw) / 2
            rounded_midpoint = int((midpoint + 500) // 1_000) * 1_000
            target = max(
                minimum_price,
                minimum_for_reduction_cap,
                rounded_midpoint,
            )
            if target < current:
                proposed["base_list_price_krw"] = target
            return
        # PR-82 Stage 1: Prefer fresh live market_warehouse re-query median.
        if isinstance(warehouse_signal, Mapping):
            wh_median = _integer(warehouse_signal.get("market_median_krw"))
            if wh_median is not None and 0 < wh_median < current:
                midpoint = (current + wh_median) / 2
                rounded_midpoint = int((midpoint + 500) // 1_000) * 1_000
                target = max(minimum_price, minimum_for_reduction_cap, rounded_midpoint)
                if target < current:
                    proposed["base_list_price_krw"] = target
                return
        # Check Bunjang market evidence median before falling back to age-tiered markdown.
        evidence = sku.attributes.get("bunjang_price_evidence")
        if isinstance(evidence, Mapping):
            ev_median = _integer(
                evidence.get("median_price_krw") or evidence.get("median_krw")
            )
            if ev_median is not None and 0 < ev_median < current:
                midpoint = (current + ev_median) / 2
                rounded_midpoint = int((midpoint + 500) // 1_000) * 1_000
                target = max(minimum_price, minimum_for_reduction_cap, rounded_midpoint)
                if target < current:
                    proposed["base_list_price_krw"] = target
                return
        # Age-tiered rational percentage markdown (5% / 10% / 15%, min 2,000~3,000 KRW).
        rate = 0.15 if age_days >= 60 else (0.10 if age_days >= 30 else 0.05)
        base_floor = 3_000 if tier == "NON_MAINSTREAM" else 2_000
        pct_reduction = int(((current * rate) + 500) // 1_000) * 1_000
        reduction = max(base_floor, pct_reduction)
        target = max(
            minimum_price,
            minimum_for_reduction_cap,
            ((current - reduction + 500) // 1_000) * 1_000,
        )
        if target < current:
            proposed["base_list_price_krw"] = target

    @staticmethod
    def _set_search_proposal(proposed: dict[str, Any], sku: Sku) -> ProposalType:
        attributes = sku.attributes
        existing_tags = proposed.get("hashtags", [])
        raw_features = attributes.get("features", [])
        features = (
            [str(item) for item in raw_features] if isinstance(raw_features, (list, tuple)) else []
        )
        generated = build_bunjang_hashtags(
            brand=sku.brand,
            category=sku.category,
            title=sku.title,
            material=sku.material,
            features=features,
            gender_target=sku.gender_target,
        )
        current = [str(item) for item in existing_tags] if isinstance(existing_tags, list) else []
        if generated != current:
            proposed["hashtags"] = generated
            return "TAGS"

        key_terms = [
            term.strip() for term in (sku.size, sku.brand, sku.category, *features) if term.strip()
        ]
        title_key = sku.title.casefold()
        missing = [term for term in key_terms if term.casefold() not in title_key]
        if missing:
            candidate = remove_title_color_words(" ".join((*missing[:2], sku.title)), sku.brand)[
                :40
            ].rstrip()
            if candidate and candidate != sku.title:
                proposed["title"] = candidate
                return "TITLE"

        # Fall back to an explicit concise keyword set when existing tags already
        # match the standard generator's ordering.
        fallback = list(dict.fromkeys([*key_terms, *current]))[:5]
        proposed["hashtags"] = fallback
        return "TAGS"

    @staticmethod
    def _set_description_proposal(proposed: dict[str, Any], sku: Sku) -> None:
        attributes = sku.attributes
        points = [sku.brand, sku.category, sku.material, sku.size]
        condition_signals = attributes.get("condition_signals")
        if isinstance(condition_signals, list) and condition_signals:
            points.append(str(condition_signals[0]))
        point_text = " · ".join(dict.fromkeys(part.strip() for part in points if part.strip()))
        header = (
            f"[구매 포인트] {point_text}"
            if point_text
            else "[구매 포인트] 사진에서 확인되는 디테일과 상태를 확인해 주세요."
        )
        description = sku.description.strip()
        if header not in description:
            proposed["description"] = f"{header}\n\n{description}".strip()[:2_000]

    @staticmethod
    def _has_actionable_change(current: Mapping[str, Any], proposed: Mapping[str, Any]) -> bool:
        return any(current.get(key) != value for key, value in proposed.items() if key != "metrics")

    @staticmethod
    def _reason_text(
        diagnosis: DiagnosisCode,
        *,
        age_days: int,
        views: int | None,
        likes: int | None,
        average_views: float | None,
        season_status: str,
        price_deferred: bool,
        benchmark: StoreSalesBenchmark | None = None,
        warehouse_signal: Mapping[str, Any] | None = None,
        current_price: int = 0,
        proposed_price: int = 0,
    ) -> str:
        view_text = (
            f"조회 {views}회(일평균 {average_views:.2f}회)"
            if views is not None and average_views is not None
            else "조회 미제공"
        )
        metric_text = (
            f"등록 {age_days}일 · {view_text} · 찜 {likes if likes is not None else '미제공'}회"
        )
        reasons = {
            "PRICE_RESISTANCE": "유입은 충분하지만 미판매 상태여서 가격 저항 가능성이 있습니다.",
            "LOW_EXPOSURE": "일평균 조회가 낮아 가격보다 검색 키워드 보강이 우선입니다.",
            "LOW_CONVERSION": "조회는 충분하지만 구매 전환이 낮아 본문 포인트와 가격을 점검합니다.",
            "SEASON_READY": "고가 상품의 제철이 도래해 가격 관리를 시작할 수 있습니다.",
        }
        suffix = " 가격 인하는 역시즌 보류 정책으로 제외했습니다." if price_deferred else ""
        learning_text = ""
        if benchmark is not None:
            details = [
                f"우리 상점 과거 {benchmark.sample_count}건 중앙값 "
                f"{benchmark.median_sold_price_krw:,}원"
            ]
            if benchmark.avg_days_to_sell is not None:
                details.append(f"평균 {benchmark.avg_days_to_sell:.0f}일 판매 기준")
            if benchmark.avg_views_at_sale is not None:
                details.append(f"평균 판매 조회 {benchmark.avg_views_at_sale:.0f}회")
            learning_text = " " + " · ".join(details)
            if current_price > 0 and proposed_price < current_price:
                learning_text += (
                    f" / 현재 {age_days}일차 {current_price:,}원 → {proposed_price:,}원 조정 제안"
                )
        ctr_text = (
            f" · 찜전환율 {(likes / views) * 100:.1f}%"
            if views is not None and views > 0 and likes is not None
            else ""
        )
        wh_text = ""
        if isinstance(warehouse_signal, Mapping):
            wh_med = _integer(warehouse_signal.get("market_median_krw"))
            wh_cnt = _integer(warehouse_signal.get("sample_count")) or 0
            wh_sold = _integer(warehouse_signal.get("sold_count")) or 0
            gap = warehouse_signal.get("price_gap_pct")
            if wh_med is not None and wh_cnt > 0:
                gap_str = f" ({gap:+.0f}%)" if isinstance(gap, (int, float)) else ""
                wh_text = f" · 시세DB {wh_cnt}건(판매 {wh_sold}건) 중앙값 ₩{wh_med:,}{gap_str}"
        return (
            f"{reasons[diagnosis]} {metric_text}{ctr_text} · "
            f"{season_status}{wh_text}{learning_text}{suffix}"
        )


__all__ = ["OptimizationAdvisor"]

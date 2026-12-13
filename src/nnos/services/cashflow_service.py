"""Cashflow liquidation orchestration.

The deterministic policy and price helpers live in
:mod:`nnos.services.cashflow_models`; BAND-sale reconciliation lives in
:mod:`nnos.services.cashflow_reconcile`.  This module keeps the public
``CashflowService`` / ``CashflowServiceMixin`` facade and re-exports every
legacy symbol for backward compatibility.
"""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, time, timedelta
from typing import Any

from nnos.channels.band.post_content import band_post_body, clean_band_title
from nnos.domain.entities import KST, Sku, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, OutboxJobType, SkuState
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mappers import row_to_sku
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository

from . import RuntimeServiceMixin
from .cashflow_models import (
    _ACTIVE_CHANNEL_STATUSES,
    _BAND_CHANNELED_STATUSES,
    _BAND_DAILY_CHECKPOINT,
    _BAND_SALE_STATUSES,
    _BAND_UNKNOWN_DATE,
    _BOTTOM_TOKENS,
    _BUNJANG_TITLE_LIMIT,
    _CHANNEL_ORDER,
    _COAT_TOKENS,
    _HEAVY_OUTERWEAR_TOKENS,
    _LIGHT_OUTERWEAR_TOKENS,
    _LIGHT_TOP_TOKENS,
    _MID_TOP_TOKENS,
    _NON_TERMINAL_STATES,
    _PADDING_TOKENS,
    _TIER_LABELS,
    _WINTER_TOKENS,
    BAND_ALLOWED_PRICES,
    SAME_DAY_TAG,
    URGENT_SALE_NOTICE,
    CashflowCandidate,
    CashflowPolicy,
    _ai_price_anchor,
    _attribute_anchor_int,
    _attribute_float,
    _attribute_int,
    _band_eligibility,
    _band_post_title,
    _band_price_bounds,
    _band_row_date,
    _band_row_is_sale,
    _bunjang_title_with_same_day_tag,
    _candidate_reference_date,
    _ceil_1000,
    _compute_ai_optimal_price_krw,
    _compute_band_price_krw,
    _date_prefix,
    _earliest_band_schedule,
    _estimate_garment_weight_kg,
    _fee_basis_points,
    _is_band_padding,
    _is_band_padding_or_coat,
    _is_excluded_attribute,
    _normalize_tier,
    _resolve_band_gender,
    _round_1000,
    _round_ratio_krw,
    _safe_krw,
    _sku_reference_date,
    _snap_band_trade_price,
    _snap_interval_to_ten,
    _snap_minute_to_ten,
    emit_progress,
    pending_band_daily_sync_slot,
    summarize_band_sales_by_date,
)
from .cashflow_reconcile import (
    match_band_sold_signal,
    reconcile_band_sales_and_delete_bunjang,
    reconcile_band_sales_and_hide_bunjang,
    signal_identity,
    strict_brand_and_size_compatible,
)


def _band_post_url_owners(
    db: Any, skus: Sequence[Sku]
) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for sku in skus:
        reference = str(sku.sold_reference_url or "").strip()
        if reference:
            owners.setdefault(reference, set()).add(sku.sku_id)
    for listing in ListingRepository(db).list_sync_targets(
        channel_code=ChannelCode.BAND,
        statuses=frozenset(ListingStatus),
    ):
        reference = str(listing.remote_url or "").strip()
        if reference:
            owners.setdefault(reference, set()).add(listing.sku_id)
    try:
        with db.read_connection() as conn:
            for row in conn.execute(
                "SELECT sku_id, remote_url FROM cross_channel_links "
                "WHERE channel_code = 'band' "
                "AND match_status IN ('CONFIRMED', 'MANUAL', 'AUTO_HIGH') "
                "AND COALESCE(remote_url, '') != '' AND COALESCE(sku_id, '') != '';"
            ).fetchall():
                reference = str(row["remote_url"] or "").strip()
                if reference:
                    owners.setdefault(reference, set()).add(str(row["sku_id"]))
    except Exception:
        pass
    return owners


def _band_candidate_is_safe(
    candidate: Any,
    sku: Sku,
    *,
    direct_url_owners: Mapping[str, set[str]],
    post: Any | None = None,
) -> bool:
    post_url = str(getattr(candidate, "post_url", "") or "").strip()
    if post_url and direct_url_owners.get(post_url) == {sku.sku_id}:
        return True
    post_text = str(
        getattr(post, "body_text", None)
        or getattr(candidate, "post_text", "")
        or ""
    )
    post_title = next(
        (line.strip() for line in post_text.splitlines() if line.strip()), post_text
    )
    return strict_brand_and_size_compatible(
        getattr(post, "brand", ""),
        post_title,
        getattr(post, "size", ""),
        sku.brand,
        sku.title,
        sku.size,
    )


class CashflowService:
    """Deterministic liquidation calculations and ledger mutations."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self._clock = clock or kst_now
        self._band_learned_pricer: Any | None = None

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=KST)
        return now.astimezone(KST)

    def _get_band_learned_pricer(self) -> Any | None:
        if self._band_learned_pricer is None:
            try:
                from nnos.intelligence.band_market_learner import BandLearnedPricer

                self._band_learned_pricer = BandLearnedPricer(self.db, clock=self._clock)
            except Exception:
                return None
        return self._band_learned_pricer

    @staticmethod
    def _resolved_cutoff(policy: CashflowPolicy, now: datetime) -> str | None:
        if not policy.exclude_new_sourcing:
            return None
        return _date_prefix(policy.cutoff_date_kst) or now.date().isoformat()

    def _load_skus(self) -> list[Sku]:
        placeholders = ", ".join("?" for _ in _NON_TERMINAL_STATES)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM skus WHERE state IN ({placeholders}) ORDER BY sku_id;",
                tuple(state.value for state in _NON_TERMINAL_STATES),
            ).fetchall()
        return [row_to_sku(row) for row in rows]

    def _thumbnail_paths_for(self, sku_ids: Sequence[str]) -> dict[str, str]:
        """Load one best local media path per SKU in bounded batched queries."""
        paths: dict[str, str] = {}
        unique_ids = tuple(dict.fromkeys(str(sku_id) for sku_id in sku_ids if sku_id))
        with self.db.read_connection() as conn:
            for offset in range(0, len(unique_ids), 400):
                batch = unique_ids[offset : offset + 400]
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    WITH ranked_media AS (
                        SELECT m.sku_id,
                               COALESCE(NULLIF(m.studio_path, ''), NULLIF(m.original_path, ''))
                                   AS thumbnail_path,
                               ROW_NUMBER() OVER (
                                   PARTITION BY m.sku_id
                                   ORDER BY m.is_primary DESC, m.sort_order ASC, m.media_id ASC
                               ) AS row_number
                        FROM sku_media AS m
                        WHERE m.sku_id IN ({placeholders})
                    )
                    SELECT sku_id, thumbnail_path
                    FROM ranked_media
                    WHERE row_number = 1;
                    """,
                    batch,
                ).fetchall()
                paths.update(
                    {
                        str(row["sku_id"]): str(row["thumbnail_path"] or "")
                        for row in rows
                    }
                )
        return paths

    def _active_channels_for(
        self, sku_ids: Sequence[str]
    ) -> dict[str, tuple[str, ...]]:
        if not sku_ids:
            return {}
        statuses = tuple(status.value for status in _ACTIVE_CHANNEL_STATUSES)
        channel_placeholders = ", ".join("?" for _ in statuses)
        result: dict[str, set[str]] = {}
        batch_size = 400
        with self.db.read_connection() as conn:
            for offset in range(0, len(sku_ids), batch_size):
                batch = tuple(sku_ids[offset : offset + batch_size])
                placeholders = ", ".join("?" for _ in batch)
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT sku_id, channel_code
                    FROM channel_listings
                    WHERE sku_id IN ({placeholders})
                      AND listing_status IN ({channel_placeholders});
                    """,
                    (*batch, *statuses),
                ).fetchall()
                for row in rows:
                    result.setdefault(str(row["sku_id"]), set()).add(
                        str(row["channel_code"])
                    )
        return {
            sku_id: tuple(
                sorted(channels, key=lambda code: (_CHANNEL_ORDER.get(code, 99), code))
            )
            for sku_id, channels in result.items()
        }

    def _band_channeled_sku_ids(self, sku_ids: Sequence[str]) -> set[str]:
        if not sku_ids:
            return set()
        placeholders = ", ".join("?" for _ in sku_ids)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT sku_id FROM channel_listings
                WHERE sku_id IN ({placeholders})
                  AND channel_code = ?
                  AND (
                      listing_status = ?
                      OR (
                          listing_status = ?
                          AND remote_listing_id IS NOT NULL
                          AND TRIM(remote_listing_id) != ''
                      )
                  );
                """,
                (
                    *sku_ids,
                    ChannelCode.BAND.value,
                    ListingStatus.ACTIVE.value,
                    ListingStatus.RESERVED.value,
                ),
            ).fetchall()
        return {str(row["sku_id"]) for row in rows}

    def _reserved_slots_on(self, kst_date: str) -> int:
        """Count Band reservations already queued for one KST start date."""
        statuses = tuple(status.value for status in _BAND_CHANNELED_STATUSES)
        status_placeholders = ", ".join("?" for _ in statuses)
        with self.db.read_connection() as conn:
            rows = conn.execute(
                f"""
                SELECT channel_payload_json FROM channel_listings
                WHERE channel_code = ?
                  AND listing_status IN ({status_placeholders});
                """,
                (ChannelCode.BAND.value, *statuses),
            ).fetchall()
        count = 0
        for row in rows:
            payload = row["channel_payload_json"]
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except ValueError:
                    continue
            if not isinstance(payload, Mapping):
                continue
            scheduled = str(payload.get("scheduled_for_kst") or "")
            if scheduled[:10] == kst_date:
                count += 1
        return count

    @staticmethod
    def _is_winter_candidate(candidate: CashflowCandidate) -> bool:
        text = f"{candidate.category} {candidate.title}".casefold()
        return any(token in text for token in _WINTER_TOKENS) or (
            candidate.season_status == "PEAK"
        )

    @staticmethod
    def _preset_matches(candidate: CashflowCandidate, preset: str) -> bool:
        key = str(preset or "ALL_EXISTING").strip().upper()
        if key == "WINTER":
            return CashflowService._is_winter_candidate(candidate)
        if key == "HIGH_MAIN":
            return candidate.market_tier in {"HIGH_END", "MAINSTREAM"}
        if key == "LOW_BUNDLE":
            return (
                candidate.market_tier == "NON_MAINSTREAM"
                and 10_000 <= candidate.current_price_krw <= 28_000
            )
        return True

    def _build_candidate(
        self,
        sku: Sku,
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        learned_pricer: Any | None = None,
        active_channels: tuple[str, ...] = (),
        thumbnail_path: str = "",
    ) -> CashflowCandidate | None:
        attributes = sku.attributes
        state_value = attributes.get("cashflow_bunjang_state")
        urgent_state = state_value if isinstance(state_value, Mapping) else {}
        today_kst = now.date().isoformat()
        first_applied_date = _date_prefix(urgent_state.get("first_applied_date"))
        last_applied_date = _date_prefix(urgent_state.get("last_applied_date"))
        unsold_urgent_days = 0
        if first_applied_date:
            try:
                first_date = datetime.strptime(first_applied_date, "%Y-%m-%d").date()
                unsold_urgent_days = max(0, (now.date() - first_date).days)
            except ValueError:
                unsold_urgent_days = 0
        urgent_round = _attribute_int(urgent_state, "rounds")
        last_applied_price = _attribute_int(
            urgent_state, "last_applied_price_krw"
        ) or None
        if _is_excluded_attribute(attributes.get("cashflow_excluded")):
            return None
        reference_date = _sku_reference_date(sku)
        if cutoff and reference_date and reference_date > cutoff:
            return None

        cashflow_backup = attributes.get("cashflow_backup")
        backup_price = (
            cashflow_backup.get("base_list_price_krw")
            if isinstance(cashflow_backup, Mapping)
            else None
        )
        if (
            isinstance(backup_price, int)
            and not isinstance(backup_price, bool)
            and backup_price > 0
        ):
            current_price = backup_price
        else:
            current_price = (
                sku.base_list_price_krw
                if sku.base_list_price_krw > 0
                else max(0, sku.band_list_price_krw)
            )
        cost = max(0, int(sku.sourcing_cost_krw))
        cost_known = cost > 0
        min_margin = int(policy.min_margin_krw)

        registered_at = attributes.get("bunjang_registered_at")
        registered = (
            str(registered_at).strip()
            if isinstance(registered_at, (str, int, float))
            and str(registered_at).strip()
            else sku.first_listed_at
        )
        sourced_at = sku.sourced_at or ""
        age_dates = [
            value
            for value in (
                _date_prefix(sku.sourced_at),
                _date_prefix(sku.first_listed_at),
                _date_prefix(registered_at),
            )
            if value
        ]
        age_anchor = min(age_dates) if age_dates else None
        if age_anchor:
            try:
                anchor_date = datetime.strptime(age_anchor, "%Y-%m-%d").date()
                age_days = max(0, (now.date() - anchor_date).days)
            except ValueError:
                age_days = 0
        else:
            age_days = 0

        views = _attribute_int(attributes, "bunjang_views")
        likes = _attribute_int(attributes, "bunjang_likes")
        daily_views = _attribute_float(attributes, "bunjang_daily_views")
        if daily_views <= 0:
            daily_views = _attribute_float(attributes, "daily_views")
        if daily_views <= 0 and views > 0:
            daily_views = views / max(1, age_days)

        garment_season = attributes.get("garment_season")
        stored_season = str(attributes.get("season_status") or "").strip().upper()
        season_status = (
            stored_season
            if stored_season in {"PEAK", "SHOULDER", "OFF_SEASON"}
            else season_status_for_month(garment_season, now.month)
        )
        winter_text = f"{sku.category} {sku.title}".casefold()
        winter = any(token in winter_text for token in _WINTER_TOKENS)
        tier = _normalize_tier(attributes.get("market_tier"))

        estimated_weight = _estimate_garment_weight_kg(sku.category, sku.title)
        effective_cost = (
            cost
            if cost_known
            else int(round(estimated_weight * int(policy.cost_per_kg_krw)))
        )
        fee_bp = _fee_basis_points(policy.bunjang_fee_rate)
        fee_denominator = max(1, 10_000 - fee_bp)
        floor_gross = (effective_cost + min_margin) * 10_000
        bunjang_floor = max(
            8_000,
            _ceil_1000((floor_gross + fee_denominator - 1) // fee_denominator),
        )
        band_gender = _resolve_band_gender(sku)
        band_padding = _is_band_padding(sku)
        band_floor, _band_start, band_ceiling = _band_price_bounds(
            band_gender, band_padding
        )
        band_eligible, band_ineligible_reason = _band_eligibility(
            tier, current_price, age_days, band_padding
        )
        bunjang_listing = ChannelCode.BUNJANG.value in active_channels
        bunjang_pid = str(attributes.get("bunjang_pid") or "").strip()
        declared_target = str(
            attributes.get("cashflow_channel")
            or attributes.get("channel_target")
            or attributes.get("channel_mode")
            or ""
        ).strip().upper().replace("-", "_").replace(" ", "_")
        band_only = bool(
            attributes.get("band_only") is True
            or declared_target in {"BAND", "BAND_ONLY", "밴드", "밴드만"}
        )
        explicit_bunjang_eligible = attributes.get("bunjang_eligible")
        if bunjang_pid or bunjang_listing or not band_eligible:
            bunjang_eligible = True
        elif isinstance(explicit_bunjang_eligible, bool):
            bunjang_eligible = explicit_bunjang_eligible
        else:
            bunjang_eligible = not band_only

        if bunjang_eligible:
            recommended_bunjang, ai_price_rationale = _compute_ai_optimal_price_krw(
                attributes=attributes,
                current_price=current_price,
                tier=tier,
                age_days=age_days,
                views=views,
                likes=likes,
                season_status=season_status,
                bunjang_floor=bunjang_floor,
                effective_cost_krw=effective_cost,
                estimated_weight_kg=estimated_weight,
                policy=policy,
                unsold_urgent_days=unsold_urgent_days,
                today_kst=today_kst,
                last_applied_date=last_applied_date,
                last_applied_price_krw=last_applied_price,
            )
            bunjang_pct = (
                max(
                    0,
                    min(
                        100,
                        int(
                            round(
                                (current_price - recommended_bunjang)
                                * 100
                                / current_price
                            )
                        ),
                    ),
                )
                if current_price > 0
                else 0
            )
        else:
            recommended_bunjang = None
            bunjang_pct = 0
            ai_price_rationale = "밴드 전용 · 번개 대상 아님"

        if band_eligible:
            recommended_band = _compute_band_price_krw(
                sku,
                tier,
                current_price,
                band_floor,
                policy,
                age_days=age_days,
                views=views,
                likes=likes,
                learned_pricer=learned_pricer,
            )
            band_rationale = (
                "패딩·코트 고정가 · 10,000원"
                if _is_band_padding_or_coat(sku)
                else "일반 의류 고정가 · 5,000원"
            )
        else:
            recommended_band = None
            band_rationale = ""
        auction_bp = max(
            0, min(10_000, int(round(float(policy.band_auction_ratio) * 10_000)))
        )
        if recommended_band is not None:
            auction_raw = _round_ratio_krw(recommended_band, auction_bp, 10_000)
            recommended_auction = _snap_band_trade_price(
                auction_raw,
                min_krw=band_floor,
                max_krw=band_ceiling,
            )
        else:
            recommended_auction = None
        band_pct = (
            max(
                0,
                min(
                    90,
                    int(
                        round(
                            (current_price - recommended_band)
                            * 100
                            / current_price
                        )
                    ),
                ),
            )
            if current_price > 0 and recommended_band is not None
            else 0
        )

        expected_band_profit = (
            recommended_band - effective_cost
            if recommended_band is not None
            else None
        )
        expected_bunjang_profit = (
            _round_ratio_krw(recommended_bunjang, 10_000 - fee_bp, 10_000)
            - effective_cost
            if recommended_bunjang is not None
            else None
        )

        views_score = min(30, views // 10)
        daily_score = min(10, int(daily_views * 2))
        likes_score = min(15, likes)
        if season_status == "PEAK" or winter:
            season_score = 25
        elif season_status == "SHOULDER":
            season_score = 12
        else:
            season_score = 4
        tier_score = {"HIGH_END": 12, "MAINSTREAM": 8}.get(tier, 4)
        if current_price >= 50_000:
            price_score = 8
        elif current_price >= 30_000:
            price_score = 6
        elif current_price >= 15_000:
            price_score = 4
        else:
            price_score = 2
        liquidity_score = min(
            100,
            views_score
            + daily_score
            + likes_score
            + season_score
            + min(20, tier_score + price_score),
        )

        backup = attributes.get("cashflow_backup")
        return CashflowCandidate(
            sku_id=sku.sku_id,
            pid=str(attributes.get("bunjang_pid") or sku.sku_code),
            title=sku.title,
            brand=sku.brand,
            category=sku.category,
            size=sku.size,
            market_tier=tier,
            season_status=season_status,
            sourced_at=sourced_at,
            registered_at=registered,
            views=views,
            likes=likes,
            daily_views=daily_views,
            age_days=age_days,
            sourcing_cost_krw=cost,
            cost_known=cost_known,
            estimated_weight_kg=estimated_weight,
            effective_cost_krw=effective_cost,
            current_price_krw=current_price,
            applied_bunjang_discount_pct=bunjang_pct,
            applied_band_discount_pct=band_pct,
            bunjang_floor_krw=bunjang_floor,
            band_floor_krw=band_floor,
            recommended_bunjang_price_krw=recommended_bunjang,
            recommended_band_price_krw=recommended_band,
            recommended_auction_start_krw=recommended_auction,
            expected_band_profit_krw=expected_band_profit,
            expected_bunjang_profit_krw=expected_bunjang_profit,
            liquidity_score=liquidity_score,
            has_backup_price=isinstance(backup, Mapping) and bool(backup),
            band_eligible=band_eligible,
            bunjang_eligible=bunjang_eligible,
            band_ineligible_reason=band_ineligible_reason,
            ai_price_rationale=ai_price_rationale,
            active_channels=active_channels,
            urgent_round=urgent_round,
            unsold_urgent_days=unsold_urgent_days,
            band_rationale=band_rationale,
            thumbnail_path=thumbnail_path,
        )

    def list_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
        limit: int = 500,
    ) -> list[CashflowCandidate]:
        """List existing inventory only, excluding new sourcing at the cutoff."""
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        learned_pricer = self._get_band_learned_pricer()
        skus = self._load_skus()
        prepare = getattr(learned_pricer, "prepare", None)
        if callable(prepare):
            try:
                prepare(skus, days=60)
            except Exception:
                # BAND learning is advisory; keep liquidation listing available.
                pass
        candidates: list[CashflowCandidate] = []
        channels = self._active_channels_for([sku.sku_id for sku in skus])
        thumbnail_paths = self._thumbnail_paths_for([sku.sku_id for sku in skus])
        for sku in skus:
            candidate = self._build_candidate(
                sku,
                active_policy,
                now,
                cutoff,
                learned_pricer=learned_pricer,
                active_channels=channels.get(sku.sku_id, ()),
                thumbnail_path=thumbnail_paths.get(sku.sku_id, ""),
            )
            if candidate is None:
                continue
            if not self._preset_matches(candidate, preset):
                continue
            candidates.append(candidate)
        candidates.sort(
            key=lambda item: (-item.liquidity_score, -item.age_days, item.sku_id)
        )
        if str(preset or "").strip().upper() == "TOP20":
            candidates = candidates[:20]
        if limit > 0:
            candidates = candidates[:limit]
        return candidates

    def list_band_rotation_pool(
        self,
        policy: CashflowPolicy | None = None,
        *,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        """List all active Plan-B Band candidates in rotation priority order."""
        active_policy = replace(
            policy or CashflowPolicy(),
            cutoff_date_kst=None,
            exclude_new_sourcing=False,
        )
        now = now_kst or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        skus = self._load_skus()
        channels = self._active_channels_for([sku.sku_id for sku in skus])
        thumbnail_paths = self._thumbnail_paths_for([sku.sku_id for sku in skus])
        learned_pricer = self._get_band_learned_pricer()
        prepare = getattr(learned_pricer, "prepare", None)
        if callable(prepare):
            try:
                prepare(skus, days=60)
            except Exception:
                pass

        rotations = BandRotationRepository(self.db)
        listings = ListingRepository(self.db)
        pool: list[CashflowCandidate] = []
        posted_at_by_sku: dict[str, str] = {}
        for sku in skus:
            if not str(sku.title or "").strip():
                continue
            has_band_price = int(sku.band_list_price_krw or 0) > 0
            has_base_price = int(sku.base_list_price_krw or 0) > 0
            if (
                not has_band_price
                and not has_base_price
                and sku.state is not SkuState.ANALYZED
                and sku.attributes.get("band_only") is not True
            ):
                continue
            candidate = self._build_candidate(
                sku,
                active_policy,
                now,
                None,
                learned_pricer=learned_pricer,
                active_channels=channels.get(sku.sku_id, ()),
                thumbnail_path=thumbnail_paths.get(sku.sku_id, ""),
            )
            if candidate is None or not candidate.band_eligible:
                continue
            rotation = rotations.get_rotation(sku.sku_id)
            exposure_count = rotation.exposure_count if rotation is not None else 0
            last_posted_at = rotation.last_posted_at if rotation is not None else None
            posted_at_by_sku[sku.sku_id] = (
                last_posted_at or "" if exposure_count > 0 else ""
            )
            pending_reservation = any(
                listing.channel_code is ChannelCode.BAND
                and listing.listing_status
                in {ListingStatus.RESERVED, ListingStatus.ACTIVE}
                and bool(str(listing.remote_listing_id or "").strip())
                for listing in listings.list_for_sku(sku.sku_id)
            )
            rotation_status = (
                "예약중"
                if pending_reservation
                else (
                    "신규 대기"
                    if exposure_count == 0
                    else f"{exposure_count}회 노출 · 재순환"
                )
            )
            pool.append(
                replace(
                    candidate,
                    band_exposure_count=exposure_count,
                    band_rotation_status=rotation_status,
                )
            )

        pool.sort(
            key=lambda item: (
                item.band_rotation_status == "예약중",
                item.band_exposure_count > 0,
                item.band_exposure_count,
                posted_at_by_sku.get(item.sku_id, ""),
                -item.liquidity_score,
                item.sku_id,
            )
        )
        return pool

    def update_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        if isinstance(cost_krw, bool) or not isinstance(cost_krw, int):
            raise TypeError("sourcing cost must be an integer KRW")
        if cost_krw < 0:
            raise ValueError("sourcing cost must be >= 0")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            sourcing_cost_krw=cost_krw,
        )

    @staticmethod
    def _emit_progress(
        callback: Callable[[int, int, str], None] | None,
        current: int,
        total: int,
        label: str,
    ) -> None:
        emit_progress(callback, current, total, label)

    @staticmethod
    def _signal_identity(signal: Any) -> tuple[str, str, str]:
        return signal_identity(signal)

    def _match_band_sold_signal(
        self,
        signal: Any,
        *,
        listings: ListingRepository,
        skus: SkuRepository,
        sku_title_index: dict[str, list[Sku]],
    ) -> tuple[Sku, Any] | None:
        return match_band_sold_signal(
            signal,
            listings=listings,
            skus=skus,
            sku_title_index=sku_title_index,
        )

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only the two owned BAND feeds, mark OS sales, and hide linked Bunjang stock."""
        return reconcile_band_sales_and_hide_bunjang(
            self,
            band_adapters=band_adapters,
            hide_callback=hide_callback,
            auto_mode=auto_mode,
            progress_callback=progress_callback,
        )

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        bunjang_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated compatibility alias; this path only hides, never deletes."""
        return reconcile_band_sales_and_delete_bunjang(
            self,
            band_adapters=band_adapters,
            bunjang_adapters=bunjang_adapters,
            hide_callback=hide_callback,
            progress_callback=progress_callback,
        )

    @staticmethod
    def _coerce_candidates(
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        service: CashflowService,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        resolved: list[CashflowCandidate] = []
        unresolved: list[dict[str, str]] = []
        by_id: dict[str, CashflowCandidate] | None = None
        for item in items:
            if isinstance(item, CashflowCandidate):
                resolved.append(item)
                continue
            sku_id = (
                str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            if not sku_id:
                unresolved.append({"sku_id": "", "reason": "SKU 식별자가 없습니다."})
                continue
            if by_id is None:
                by_id = {
                    candidate.sku_id: candidate
                    for candidate in service.list_candidates(
                        "ALL_EXISTING", policy, limit=10_000
                    )
                }
            candidate = by_id.get(sku_id)
            if candidate is None:
                unresolved.append(
                    {"sku_id": sku_id, "reason": "기존 재고 대상이 아닙니다."}
                )
                continue
            resolved.append(candidate)
        del policy, now, cutoff
        return resolved, unresolved

    @staticmethod
    def _sku_is_excluded(sku: Sku, cutoff: str | None) -> bool:
        if _is_excluded_attribute(sku.attributes.get("cashflow_excluded")):
            return True
        reference = _sku_reference_date(sku)
        return bool(cutoff and reference and reference > cutoff)

    @staticmethod
    def _classify_candidates(
        candidates: Sequence[CashflowCandidate], cutoff: str | None
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        allowed: list[CashflowCandidate] = []
        blocked: list[dict[str, str]] = []
        for candidate in candidates:
            reference = _candidate_reference_date(candidate)
            if cutoff and reference and reference > cutoff:
                blocked.append(
                    {
                        "sku_id": candidate.sku_id,
                        "reason": "신규 사입 컷오프 이후 상품입니다.",
                    }
                )
                continue
            allowed.append(candidate)
        return allowed, blocked

    def resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        """Resolve SKU ids or mappings into current candidates without mutation."""
        active_policy = policy or CashflowPolicy()
        now = now_kst or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        return self._resolve_candidates(items, active_policy, now, cutoff)[0]

    def _resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        candidates, unresolved = self._coerce_candidates(
            items, policy, now, cutoff, service=self
        )
        allowed, blocked = self._classify_candidates(candidates, cutoff)
        return allowed, [*blocked, *unresolved]

    def apply_bunjang_urgent_prices(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = self._now()
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        skus = SkuRepository(self.db)
        applied: list[str] = []
        blocked: list[dict[str, Any]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for candidate in candidates:
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if self._sku_is_excluded(sku, cutoff):
                    excluded.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                if not candidate.bunjang_eligible:
                    excluded.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "밴드 전용 상품 · 번개 대상 아님",
                        }
                    )
                    continue
                current_state = sku.attributes.get("cashflow_bunjang_state")
                if isinstance(current_state, Mapping):
                    refreshed = self._build_candidate(
                        sku,
                        active_policy,
                        now,
                        cutoff,
                        active_channels=candidate.active_channels,
                    )
                    if refreshed is not None and refreshed.bunjang_eligible:
                        candidate = refreshed
                price = candidate.recommended_bunjang_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "번개 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                if not allow_below_floor and price < candidate.bunjang_floor_krw:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": (
                                f"최저 방어가 {candidate.bunjang_floor_krw:,}원 미만"
                            ),
                            "price_krw": price,
                            "floor_krw": candidate.bunjang_floor_krw,
                        }
                    )
                    continue

                attributes = dict(sku.attributes)
                backup = attributes.get("cashflow_backup")
                if not isinstance(backup, Mapping):
                    attributes["cashflow_backup"] = {
                        "base_list_price_krw": sku.base_list_price_krw,
                        "title": sku.title,
                        "description": sku.description,
                        "saved_at": now.isoformat(timespec="seconds"),
                    }
                    backup = attributes["cashflow_backup"]
                base_title = backup.get("title")
                if not isinstance(base_title, str):
                    base_title = sku.title
                base_description = backup.get("description")
                if not isinstance(base_description, str):
                    base_description = sku.description
                title = (
                    _bunjang_title_with_same_day_tag(base_title)
                    if add_same_day_tag
                    else base_title
                )
                description = base_description
                if (
                    add_bundle_notice
                    and URGENT_SALE_NOTICE not in description
                ):
                    description = f"{URGENT_SALE_NOTICE}{description}"

                today_kst = now.date().isoformat()
                prior_state_value = attributes.get("cashflow_bunjang_state")
                prior_state = (
                    prior_state_value
                    if isinstance(prior_state_value, Mapping)
                    else {}
                )
                first_applied_date = (
                    _date_prefix(prior_state.get("first_applied_date"))
                    or today_kst
                )
                last_applied_date = _date_prefix(
                    prior_state.get("last_applied_date")
                )
                prior_rounds = _attribute_int(prior_state, "rounds")
                if last_applied_date == today_kst:
                    rounds = max(1, prior_rounds)
                elif last_applied_date and today_kst > last_applied_date:
                    rounds = max(1, prior_rounds) + 1
                else:
                    rounds = max(1, prior_rounds)
                attributes["cashflow_bunjang_state"] = {
                    "first_applied_date": first_applied_date,
                    "last_applied_date": today_kst,
                    "last_applied_price_krw": int(price),
                    "rounds": rounds,
                }

                price_changed = sku.base_list_price_krw != price
                title_changed = sku.title != title
                description_changed = sku.description != description
                dirty_raw = attributes.get("bunjang_dirty_fields", [])
                dirty_fields = (
                    [str(field) for field in dirty_raw]
                    if isinstance(dirty_raw, list)
                    else []
                )
                for field, changed in (
                    ("price", price_changed),
                    ("title", title_changed),
                    ("description", description_changed),
                ):
                    if changed and field not in dirty_fields:
                        dirty_fields.append(field)
                attributes["bunjang_dirty_fields"] = dirty_fields
                already_dirty = attributes.get("bunjang_sync_dirty") is True
                if price_changed or title_changed or description_changed or dirty_fields:
                    attributes["bunjang_sync_dirty"] = True
                elif already_dirty:
                    attributes["bunjang_sync_dirty"] = True

                updates: dict[str, object] = {"attributes": attributes}
                if price_changed:
                    updates["base_list_price_krw"] = price
                if title_changed:
                    updates["title"] = title
                if description_changed:
                    updates["description"] = description
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        **updates,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    applied.append(sku.sku_id)

        return {
            "applied_count": len(applied),
            "applied_sku_ids": applied,
            "blocked_count": len(blocked),
            "blocked": blocked,
            "failed_count": len(failed),
            "failed": failed,
            "excluded_count": len(excluded),
            "excluded": excluded,
        }

    def restore_bunjang_backup_prices(
        self, sku_ids: Sequence[str]
    ) -> dict[str, Any]:
        skus = SkuRepository(self.db)
        restored: list[str] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []
        with self.db.write_transaction():
            for sku_id in dict.fromkeys(str(item) for item in sku_ids if str(item)):
                sku = skus.get_sku(sku_id)
                if sku is None:
                    failed.append({"sku_id": sku_id, "error": "SKU를 찾을 수 없습니다."})
                    continue
                backup = sku.attributes.get("cashflow_backup")
                if not isinstance(backup, Mapping):
                    skipped.append(
                        {"sku_id": sku_id, "reason": "급매 백업이 없습니다."}
                    )
                    continue
                fields: dict[str, object] = {}
                dirty_fields: list[str] = []
                price = backup.get("base_list_price_krw")
                if (
                    isinstance(price, int)
                    and not isinstance(price, bool)
                    and price > 0
                ):
                    fields["base_list_price_krw"] = price
                    dirty_fields.append("price")
                title = backup.get("title")
                if isinstance(title, str):
                    fields["title"] = title
                    dirty_fields.append("title")
                description = backup.get("description")
                if isinstance(description, str):
                    fields["description"] = description
                    dirty_fields.append("description")
                if not fields:
                    skipped.append(
                        {"sku_id": sku_id, "reason": "복원할 백업 값이 없습니다."}
                    )
                    continue
                attributes = dict(sku.attributes)
                attributes.pop("cashflow_bunjang_state", None)
                attributes["bunjang_sync_dirty"] = True
                existing_raw = attributes.get("bunjang_dirty_fields", [])
                existing = (
                    [str(field) for field in existing_raw]
                    if isinstance(existing_raw, list)
                    else []
                )
                for field in dirty_fields:
                    if field not in existing:
                        existing.append(field)
                attributes["bunjang_dirty_fields"] = existing
                attributes["cashflow_restored_at"] = self._now().isoformat(
                    timespec="seconds"
                )
                fields["attributes"] = attributes
                try:
                    skus.update_sku(
                        sku_id,
                        expected_lock_version=sku.lock_version,
                        **fields,
                    )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                else:
                    restored.append(sku_id)
        return {
            "restored_count": len(restored),
            "restored_sku_ids": restored,
            "skipped_count": len(skipped),
            "skipped": skipped,
            "failed_count": len(failed),
            "failed": failed,
        }

    @staticmethod
    def _band_copy_body(
        sku: Sku,
        *,
        band_price: int,
    ) -> str:
        return band_post_body(sku, band_price)

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
        direct_shell: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
        allow_excluded: bool = False,
    ) -> dict[str, Any]:
        active_policy = policy or CashflowPolicy()
        now = (now_kst or self._now())
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        candidates, excluded = self._resolve_candidates(
            items, active_policy, now, cutoff
        )
        candidates = list(dict.fromkeys(candidates))
        if direct_shell:
            candidates = candidates[:60]
        else:
            candidates.sort(key=lambda item: (-item.liquidity_score, item.sku_id))
        skipped_ineligible = [
            {
                "sku_id": item.sku_id,
                "reason": item.band_ineligible_reason or "밴드 판매 대상 제외",
            }
            for item in candidates
            if not item.band_eligible
        ]
        candidates = [item for item in candidates if item.band_eligible]
        if not candidates:
            return {
                "queued_count": 0,
                "already_channeled": [],
                "blocked": excluded,
                "blocked_count": len(excluded),
                "failed": [],
                "failed_count": 0,
                "excluded_count": len(excluded),
                "skipped_ineligible": skipped_ineligible,
                "skipped_ineligible_count": len(skipped_ineligible),
                "days_span": 0,
                "round_capacity": 0,
                "band_interval_minutes": _snap_interval_to_ten(
                    active_policy.band_interval_minutes
                ),
                "first_scheduled_kst": None,
                "last_scheduled_kst": None,
                "queued": [],
            }

        accounts = tuple(
            account
            for account in active_policy.band_accounts
            if str(account).strip()
        ) or ("default",)
        if direct_shell:
            accounts = ("default", "slot2")
        if direct_shell:
            per_account = 30
            round_capacity = 60
        else:
            per_account = max(1, int(active_policy.band_per_account_limit))
            requested_round_limit = max(1, int(active_policy.band_daily_limit))
            round_capacity = min(
                requested_round_limit, per_account * len(accounts)
            )
        interval = _snap_interval_to_ten(active_policy.band_interval_minutes)
        base_start = _earliest_band_schedule(
            now,
            hour=active_policy.band_start_hour_kst,
            minute=active_policy.band_start_minute_kst,
        )
        already_channeled = sorted(
            self._band_channeled_sku_ids([item.sku_id for item in candidates])
        )
        already_set = set(already_channeled)
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = [dict(item) for item in excluded]
        failed: list[dict[str, str]] = []
        schedule_index = (
            0
            if direct_shell
            else self._reserved_slots_on(base_start.date().isoformat())
        )
        with self.db.write_transaction():
            for candidate_index, candidate in enumerate(candidates, start=1):
                self._emit_progress(
                    progress_callback,
                    candidate_index,
                    len(candidates),
                    "밴드 예약 가격·일정 계산",
                )
                if candidate.sku_id in already_set:
                    continue
                sku = skus.get_sku(candidate.sku_id)
                if sku is None:
                    failed.append(
                        {"sku_id": candidate.sku_id, "error": "SKU를 찾을 수 없습니다."}
                    )
                    continue
                if not allow_excluded and self._sku_is_excluded(sku, cutoff):
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": "신규 사입 컷오프 또는 수동 제외 상품입니다.",
                        }
                    )
                    continue
                price = candidate.recommended_band_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": "밴드 급매가가 양의 정수 KRW가 아닙니다.",
                        }
                    )
                    continue
                band_floor = min(
                    candidate.band_floor_krw,
                    10_000 if _is_band_padding_or_coat(sku) else 5_000,
                )
                if not allow_below_floor and price < band_floor:
                    blocked.append(
                        {
                            "sku_id": sku.sku_id,
                            "reason": f"밴드 최저 방어가 {band_floor:,}원 미만",
                            "price_krw": price,
                            "floor_krw": band_floor,
                        }
                    )
                    continue

                if direct_shell:
                    account_id = "default" if candidate_index <= 30 else "slot2"
                    scheduled = base_start
                else:
                    day_offset = schedule_index // round_capacity
                    slot_in_round = schedule_index % round_capacity
                    account_slot = slot_in_round // per_account
                    account_index = min(account_slot, len(accounts) - 1)
                    account_id = str(accounts[account_index])
                    # Queued reservations keep 10-minute slots and roll over
                    # after the requested account capacity is exhausted.
                    scheduled = base_start + timedelta(days=day_offset)
                body = self._band_copy_body(sku, band_price=price)
                scheduled_text = scheduled.isoformat(timespec="seconds")
                try:
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        band_list_price_krw=price,
                    )
                    payload: dict[str, Any] = {
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "title": sku.title,
                        "body": body,
                        "extra_payload": {
                            "cashflow_sale": True,
                            "cashflow_mode": str(mode or "SHELL").upper(),
                            "band_interval_minutes": interval,
                        },
                    }
                    unpublished_listing = None
                    if direct_shell:
                        unpublished_listing = next(
                            (
                                item
                                for item in listings.list_for_sku(sku.sku_id)
                                if item.channel_code is ChannelCode.BAND
                                and item.listing_status
                                in {ListingStatus.DRAFT, ListingStatus.RESERVED}
                                and not str(item.remote_listing_id or "").strip()
                            ),
                            None,
                        )
                    if unpublished_listing is not None:
                        listing = listings.update_listing(
                            unpublished_listing.listing_id,
                            account_id=account_id,
                            listed_price_krw=price,
                            remote_listing_id=None,
                            remote_url=None,
                            channel_payload=payload,
                        )
                    else:
                        listing = listings.create_listing(
                            sku_id=sku.sku_id,
                            channel_code=ChannelCode.BAND,
                            account_id=account_id,
                            listed_price_krw=price,
                            listing_status=(
                                ListingStatus.DRAFT
                                if direct_shell
                                else ListingStatus.RESERVED
                            ),
                            channel_payload=payload,
                        )
                    if not direct_shell:
                        outbox.enqueue(
                            idempotency_key=(
                                f"cashflow-band:{mode}:{sku.sku_id}:"
                                f"{scheduled_text[:10]}"
                            ),
                            job_type=OutboxJobType.PUBLISH,
                            sku_id=sku.sku_id,
                            listing_id=listing.listing_id,
                            channel_code=ChannelCode.BAND,
                            account_id=account_id,
                            payload=payload,
                            available_at=scheduled_text,
                            now=now.isoformat(timespec="seconds"),
                        )
                except Exception as exc:
                    failed.append(
                        {
                            "sku_id": sku.sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                    )
                    continue
                queued.append(
                    {
                        "sku_id": sku.sku_id,
                        "account_id": account_id,
                        "price_krw": price,
                        "scheduled_for_kst": scheduled_text,
                        "listing_id": listing.listing_id,
                        "title": sku.title,
                        "body": body,
                        "mode": str(mode or "SHELL").upper(),
                    }
                )
                schedule_index += 1

        if queued:
            first_scheduled = queued[0]["scheduled_for_kst"]
            last_scheduled = max(item["scheduled_for_kst"] for item in queued)
            dates = {
                datetime.fromisoformat(item["scheduled_for_kst"]).date()
                for item in queued
            }
            days_span = (max(dates) - min(dates)).days + 1
        else:
            first_scheduled = None
            last_scheduled = None
            days_span = 0
        return {
            "queued_count": len(queued),
            "already_channeled": already_channeled,
            "blocked": blocked,
            "blocked_count": len(blocked),
            "failed": failed,
            "failed_count": len(failed),
            "excluded_count": len(excluded),
            "skipped_ineligible": skipped_ineligible,
            "skipped_ineligible_count": len(skipped_ineligible),
            "days_span": days_span,
            "round_capacity": round_capacity,
            "band_interval_minutes": interval,
            "first_scheduled_kst": first_scheduled,
            "last_scheduled_kst": last_scheduled,
            "queued": queued,
        }

    def _prepare_band_solo_candidates(
        self,
        sku_ids: Sequence[str],
        *,
        band_price_override_krw: int | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]], list[dict[str, str]]]:
        """Mark eligible ledger SKUs as BAND-only and prepare queue candidates."""
        if band_price_override_krw is not None and (
            isinstance(band_price_override_krw, bool)
            or not isinstance(band_price_override_krw, int)
            or band_price_override_krw <= 0
        ):
            raise ValueError("밴드 예약가는 양의 정수 KRW여야 합니다.")

        requested_ids = tuple(dict.fromkeys(str(value).strip() for value in sku_ids))
        requested_ids = tuple(value for value in requested_ids if value)
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        now = self._now()
        policy = CashflowPolicy(exclude_new_sourcing=False)
        channels = self._active_channels_for(requested_ids)
        candidates: list[CashflowCandidate] = []
        skipped: list[dict[str, str]] = []
        failed: list[dict[str, str]] = []

        for index, sku_id in enumerate(requested_ids, start=1):
            self._emit_progress(
                progress_callback, index, len(requested_ids), "밴드 단독 상품 확인"
            )
            sku = skus.get_sku(sku_id)
            if sku is None:
                failed.append({"sku_id": sku_id, "error": "SKU를 찾을 수 없습니다."})
                continue
            if sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                skipped.append(
                    {
                        "sku_id": sku_id,
                        "reason": f"{sku.state.value} 상품은 예약할 수 없습니다.",
                    }
                )
                continue

            active_bunjang = any(
                listing.channel_code is ChannelCode.BUNJANG
                and listing.listing_status is ListingStatus.ACTIVE
                for listing in listings.list_for_sku(sku_id)
            )
            price_source = (
                band_price_override_krw
                if band_price_override_krw is not None
                else (
                    sku.band_list_price_krw
                    if sku.band_list_price_krw > 0
                    else sku.base_list_price_krw
                )
            )
            band_price = (
                int(band_price_override_krw)
                if band_price_override_krw is not None
                else max(10_000, int(price_source or 10_000))
            )
            attributes = dict(sku.attributes)
            attributes["band_only"] = not active_bunjang
            try:
                skus.update_sku(
                    sku_id,
                    expected_lock_version=sku.lock_version,
                    attributes=attributes,
                    band_list_price_krw=band_price,
                )
            except Exception as exc:
                failed.append(
                    {"sku_id": sku_id, "error": f"{type(exc).__name__}: {exc}"}
                )
                continue

            updated_sku = skus.get_sku(sku_id)
            if updated_sku is None:
                failed.append({"sku_id": sku_id, "error": "SKU를 다시 읽지 못했습니다."})
                continue
            # Solo publishing is an explicit user action: ordinary cashflow tier,
            # sourcing-cutoff, and manual-exclusion filters do not apply here.
            candidate_sku = updated_sku
            if _is_excluded_attribute(candidate_sku.attributes.get("cashflow_excluded")):
                candidate_sku = replace(
                    candidate_sku,
                    attributes={**candidate_sku.attributes, "cashflow_excluded": False},
                )
            candidate = self._build_candidate(
                candidate_sku,
                policy,
                now,
                None,
                active_channels=channels.get(sku_id, ()),
            )
            if candidate is None:
                failed.append({"sku_id": sku_id, "error": "밴드 예약 후보를 만들 수 없습니다."})
                continue
            candidates.append(
                replace(
                    candidate,
                    band_eligible=True,
                    band_ineligible_reason="",
                    recommended_band_price_krw=band_price,
                )
            )
        return candidates, skipped, failed

    def enqueue_band_solo_reservations(
        self,
        sku_ids: Sequence[str],
        *,
        band_price_override_krw: int | None = None,
        direct_shell: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Queue ledger products directly to BAND without requiring Bunjang."""
        candidates, skipped, preparation_failures = self._prepare_band_solo_candidates(
            sku_ids,
            band_price_override_krw=band_price_override_krw,
            progress_callback=progress_callback,
        )
        result = self.enqueue_band_channeling_reservations(
            candidates,
            mode="SHELL",
            allow_below_floor=True,
            policy=CashflowPolicy(exclude_new_sourcing=False),
            direct_shell=direct_shell,
            progress_callback=progress_callback,
            allow_excluded=True,
        )
        result["failed"].extend(preparation_failures)
        result["failed_count"] += len(preparation_failures)
        result["skipped"] = skipped
        result["skipped_count"] = len(skipped)
        return result

    def build_band_copy_text(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
        deadline_text: str = "금요일 자정",
        bundle_2_price: int = 32_000,
        bundle_3_price: int = 45_000,
    ) -> str:
        del deadline_text, bundle_2_price, bundle_3_price
        key = str(mode or "URGENT_SALE").strip().upper()
        ordered = sorted(
            items, key=lambda item: (-item.liquidity_score, item.sku_id)
        )
        skus = SkuRepository(self.db)
        bodies = []
        for item in ordered:
            if not item.band_eligible:
                continue
            price = (
                item.recommended_auction_start_krw
                if key == "SAFE_AUCTION"
                else item.recommended_band_price_krw
            )
            if price is None:
                continue
            sku = skus.get_sku(item.sku_id)
            if sku is not None:
                bodies.append(band_post_body(sku, price))
            else:
                title = clean_band_title(item.title, {})
                bodies.append(f"{title}\n{price:,}")
        return "\n\n".join(bodies)


class CashflowServiceMixin(RuntimeServiceMixin):
    """Runtime facade methods for the cashflow liquidation tab."""

    def list_cashflow_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_candidates(preset, policy)

    def reconcile_bunjang_sold_against_band(
        self,
        sku_ids: Sequence[str] | None = None,
        *,
        delete_band_post: Callable[[str], bool] | None = None,
        comment_count_lookup: Mapping[str, int | None] | None = None,
    ) -> Any:
        """Manually run the fail-closed Bunjang-sale/BAND-exposure check."""
        from nnos.services.cross_channel_reconcile_service import (
            CrossChannelReconcileService,
        )

        return CrossChannelReconcileService(self.db).reconcile_bunjang_sold_against_band(
            sku_ids,
            delete_band_post=delete_band_post,
            comment_count_lookup=comment_count_lookup,
        )

    def recover_no_show_or_return(
        self,
        sku_ids: Sequence[str],
        *,
        reason: str = "NO_SHOW",
        note: str = "",
        unhide_bunjang: bool = True,
        unhide_callback: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    ) -> Any:
        """Expose audited sale recovery on the composed application runtime."""
        from nnos.services.cross_channel_reconcile_service import (
            CrossChannelReconcileService,
        )

        callback = unhide_callback
        if callback is None:
            def callback(targets: Sequence[str]) -> Mapping[str, Any]:
                return self.set_bunjang_hidden_batch(  # type: ignore[attr-defined]
                    list(targets), hidden=False
                )
        return CrossChannelReconcileService(self.db).recover_no_show_or_return(
            sku_ids,
            reason=reason,  # type: ignore[arg-type]
            note=note,
            unhide_bunjang=unhide_bunjang,
            unhide_callback=callback,
        )

    def list_band_rotation_pool(
        self,
        policy: CashflowPolicy | None = None,
        *,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_band_rotation_pool(
            policy, now_kst=now_kst
        )

    def update_cashflow_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        CashflowService(self.db).update_sourcing_cost(sku_id, cost_krw)

    def set_band_comment_permission(
        self, target_label: str, *, background: bool | None = None
    ) -> dict[str, Any]:
        """Change Damine account 1's band-wide comment permission."""
        from nnos.channels.band.shell_bridge import ShellBandBridge

        bridge = ShellBandBridge(
            self.storage,
            self.db,
            getattr(self, "channel_registry", None),
            background_mode=bool(getattr(self, "chrome_background_mode", False)),
        )
        result = bridge.set_comment_permission(
            target_label, account_id="default", background=background
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker("band", "default")
            except Exception:
                pass
        return result

    def learn_band_market_history(
        self,
        *,
        days: int = 60,
        skip_existing_closed: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[Any]:
        """Read-only BAND feed scan; posts are never edited or deleted."""
        from nnos.intelligence.band_market_learner import BandHistoryCollector

        collector = BandHistoryCollector(self.db, storage=self.storage)
        return collector.collect_band_feed(
            days=days,
            max_posts=1_500,
            skip_existing_closed=skip_existing_closed,
            progress_callback=progress_callback,
        )

    def find_band_sold_match_candidates(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
        background: bool | None = None,
    ) -> list[Any]:
        """Read and compare recent own posts for both configured BAND accounts."""
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        service = CashflowService(self.db)
        skus = [sku for sku in service._load_skus() if sku.state not in {SkuState.SOLD,
                                                                           SkuState.LIQUIDATED}]
        candidates = BandSoldMatcher(self.db).collect_and_match(
            skus,
            background=(
                bool(getattr(self, "chrome_background_mode", False))
                if background is None
                else bool(background)
            ),
            progress_callback=progress_callback,
        )
        sku_by_id = {sku.sku_id: sku for sku in skus}
        direct_url_owners = _band_post_url_owners(self.db, skus)
        candidates = [
            candidate
            for candidate in candidates
            if (sku := sku_by_id.get(str(getattr(candidate, "sku_id", ""))))
            is not None
            and _band_candidate_is_safe(
                candidate, sku, direct_url_owners=direct_url_owners
            )
        ]
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in ("default", "slot2"):
                try:
                    marker("band", account)
                except Exception:
                    pass
        return candidates

    def scan_band_own_posts_with_matches(
        self,
        *,
        days: int = 30,
        background: bool | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Scan both owned BAND accounts, then return every post with its match.

        The scan is strictly read-only.  Rows are ordered ``낙찰 확정`` first,
        then ``입찰 후보``, then ``진행중`` so the HUD can present a human
        confirmation queue without hiding unmatched posts.
        """
        from nnos.intelligence.band_market_learner import (
            BandHistoryCollector,
            evaluate_band_sale_signal,
        )
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        collector = BandHistoryCollector(
            self.db, storage=getattr(self, "storage", None)
        )
        active_background = (
            bool(getattr(self, "chrome_background_mode", False))
            if background is None
            else bool(background)
        )
        posts = collector.collect_own_posts(
            accounts=("default", "slot2"),
            days=days,
            background=active_background,
            progress_callback=progress_callback,
        )
        service = CashflowService(self.db)
        skus = [
            sku
            for sku in service._load_skus()
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}
        ]
        matcher = BandSoldMatcher(self.db, collector=collector)
        candidates = matcher.find_candidates(skus, posts)
        sku_by_id = {sku.sku_id: sku for sku in skus}
        post_by_uid = {post.post_uid: post for post in posts}
        direct_url_owners = _band_post_url_owners(self.db, skus)
        candidates = [
            candidate
            for candidate in candidates
            if (sku := sku_by_id.get(candidate.sku_id)) is not None
            and _band_candidate_is_safe(
                candidate,
                sku,
                direct_url_owners=direct_url_owners,
                post=post_by_uid.get(candidate.post_uid),
            )
        ]
        # ``find_candidates`` is best-first, so keep each post's best SKU.
        by_post: dict[str, Any] = {}
        for candidate in candidates:
            by_post.setdefault(candidate.post_uid, candidate)
        rows: list[dict[str, Any]] = []
        matched_post_links: list[tuple[str, str]] = []
        for post in posts:
            signal = evaluate_band_sale_signal(
                post.comments_summary,
                comment_count=post.comment_count,
                list_price_krw=post.list_price_krw,
            )
            candidate = by_post.get(post.post_uid)
            if candidate is not None and candidate.sku_id and post.post_uid:
                matched_post_links.append((candidate.sku_id, post.post_uid))
            rows.append(
                {
                    "account_id": post.account_id or "default",
                    "status_label": signal.status_label,
                    "sold_price_krw": signal.sold_price_krw,
                    "list_price_krw": int(post.list_price_krw or 0),
                    "posted_at": str(post.posted_at or ""),
                    "title": _band_post_title(post.body_text),
                    "size": str(post.size or ""),
                    "comment_count": max(0, int(post.comment_count or 0)),
                    "winning_or_last_comment": signal.winning_or_last_comment,
                    "post_url": post.post_url,
                    "matched_sku_id": candidate.sku_id if candidate else "",
                    "matched_sku_title": candidate.sku_title if candidate else "",
                    "match_rationale": (
                        candidate.rationale if candidate else "미매칭"
                    ),
                    "candidate": candidate,
                }
            )
        if matched_post_links:
            try:
                with self.db.write_transaction() as conn:
                    conn.executemany(
                        "UPDATE band_market_posts SET sku_id = ? "
                        "WHERE post_uid = ? AND COALESCE(sku_id, '') = '';",
                        matched_post_links,
                    )
            except Exception:
                pass
        order = {"낙찰 확정": 0, "입찰 후보": 1, "진행중": 2}
        rows.sort(
            key=lambda row: (
                order.get(str(row["status_label"]), 9),
                str(row["account_id"]),
                str(row["post_url"]),
            )
        )
        if progress_callback is not None:
            progress_callback(len(rows), len(rows), "밴드 판매완료 판정 완료")
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in dict.fromkeys(
                str(post.account_id or "default") for post in posts
            ):
                try:
                    marker("band", account)
                except Exception:
                    pass
        return {
            "rows": rows,
            "total": len(rows),
            "confirmed": sum(
                1 for row in rows if row["status_label"] == "낙찰 확정"
            ),
            "candidates": sum(
                1 for row in rows if row["status_label"] == "입찰 후보"
            ),
        }

    def reconcile_band_cross_links(self, *, days: int = 30) -> dict[str, int]:
        """Backfill standalone Band ledger posts and run strict 1:1 cross-channel linking."""
        from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
        from nnos.ledger.band_ledger_repo import BandLedgerRepository

        band_repo = BandLedgerRepository(self.db)
        backfilled = band_repo.backfill_from_band_market_posts(days=max(days, 90))
        link_result = ChannelCrossLinker(self.db).reconcile_band_to_skus(days=days)
        return {
            "backfilled_posts": backfilled,
            "total_band_posts": int(link_result.get("total_band_posts", 0)),
            "linked_1to1": int(link_result.get("linked_1to1", 0)),
            "band_only": int(link_result.get("band_only", 0)),
            "created_listings": int(link_result.get("created_listings", 0)),
        }

    def import_band_30d_ledger(
        self,
        *,
        days: int = 30,
        background: bool | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Collect 30-day own Band posts into standalone Band ledger, then 1:1 cross-link."""
        from nnos.domain.metadata_repair import infer_sku_metadata
        from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
        from nnos.ledger.band_ledger_repo import (
            BandLedgerPost,
            BandLedgerRepository,
            extract_band_pid,
            normalize_band_url,
        )

        scan = self.scan_band_own_posts_with_matches(
            days=days,
            background=background,
            progress_callback=progress_callback,
        )
        rows = scan.get("rows", []) if isinstance(scan, dict) else []
        band_repo = BandLedgerRepository(self.db)
        band_repo.backfill_from_band_market_posts(days=max(days, 90))

        standalone_posts: list[BandLedgerPost] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = normalize_band_url(row.get("post_url"))
            if not url:
                continue
            title = str(row.get("title") or "").strip()
            list_price = max(0, int(row.get("list_price_krw") or 0))
            sold_price_raw = row.get("sold_price_krw")
            sold_price = int(sold_price_raw) if sold_price_raw is not None else None
            inferred = infer_sku_metadata(
                title=title,
                current_size=str(row.get("size") or "Free"),
                price_krw=sold_price or list_price,
            )
            status_label = str(row.get("status_label") or "")
            post_status = (
                "SOLD"
                if status_label == "낙찰 확정"
                else "BID_CANDIDATE"
                if status_label == "입찰 후보"
                else "ACTIVE"
            )
            standalone_posts.append(
                BandLedgerPost(
                    band_pid=extract_band_pid(url),
                    post_uid=str(row.get("post_uid") or ""),
                    post_url=url,
                    account_id=str(row.get("account_id") or "default") or "default",
                    title=title,
                    brand=inferred.brand,
                    category=inferred.category,
                    gender_target=inferred.gender_target.value,
                    size=inferred.size,
                    garment_season=inferred.garment_season,
                    market_tier=inferred.market_tier,
                    list_price_krw=list_price,
                    sold_price_krw=sold_price,
                    post_status=post_status,
                    comment_count=max(0, int(row.get("comment_count") or 0)),
                    winning_comment=str(row.get("winning_or_last_comment") or ""),
                    posted_at=str(row.get("posted_at") or ""),
                )
            )
        if standalone_posts:
            band_repo.upsert_posts(standalone_posts)
        repaired_meta = band_repo.repair_all_metadata(days=max(days, 90))

        backed_up_photos = 0
        storage = getattr(self, "storage", None)
        app_root = getattr(storage, "app_root", None) if storage is not None else None
        if app_root is not None:
            for post in band_repo.list_posts(days=days):
                try:
                    saved = band_repo.backup_post_photos(app_root, post)
                    if saved:
                        backed_up_photos += 1
                except Exception:
                    continue

        link_result = ChannelCrossLinker(self.db).reconcile_band_to_skus(days=days)
        return {
            "total_posts": int(scan.get("total", len(rows))),
            "matched_skus": int(link_result.get("linked_1to1", 0)),
            "visual_linked": int(link_result.get("visual_linked", 0)),
            "linked_listings": int(link_result.get("created_listings", 0)),
            "band_only": int(link_result.get("band_only", 0)),
            "repaired_meta": repaired_meta,
            "backed_up_photos": backed_up_photos,
            "confirmed_sold": int(scan.get("confirmed", 0)),
            "bid_candidates": int(scan.get("candidates", 0)),
        }

    def confirm_band_sold_match_candidates(
        self,
        candidates: Sequence[Any],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply only user-confirmed rows, then hide linked Bunjang listings."""
        service = CashflowService(self.db)
        skus = {sku.sku_id: sku for sku in service._load_skus()}
        now_iso = service._now().isoformat(timespec="seconds")
        listings = ListingRepository(self.db)
        repo = SkuRepository(self.db)
        direct_url_owners = _band_post_url_owners(self.db, tuple(skus.values()))
        confirmed: dict[str, Any] = {}
        for candidate in candidates:
            sku_id = str(getattr(candidate, "sku_id", "") or "")
            sku = skus.get(sku_id)
            if (
                sku is not None
                and _band_candidate_is_safe(
                    candidate, sku, direct_url_owners=direct_url_owners
                )
                and sku_id
                and sku_id not in confirmed
            ):
                confirmed[sku_id] = candidate
        marked: list[str] = []
        for index, (sku_id, candidate) in enumerate(confirmed.items(), start=1):
            sku = skus.get(sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            confirmed_price = int(getattr(candidate, "sold_price_krw", 0) or 0)
            if confirmed_price <= 0:
                confirmed_price = int(
                    sku.band_list_price_krw or sku.base_list_price_krw or 0
                )
            repo.update_sku(
                sku_id,
                expected_lock_version=sku.lock_version,
                state=SkuState.SOLD,
                sold_channel=ChannelCode.BAND,
                sold_account_id=str(getattr(candidate, "account_id", "default") or "default"),
                sold_reference_url=str(getattr(candidate, "post_url", "") or "") or None,
                final_sold_price=confirmed_price,
                sold_at=now_iso,
            )
            marked.append(sku_id)
            post_url = str(getattr(candidate, "post_url", "") or "")
            if post_url:
                try:
                    with self.db.write_transaction() as conn:
                        conn.execute(
                            "UPDATE band_market_posts "
                            "SET sku_id = ?, is_sold = 1, "
                            "sold_price_krw = COALESCE(sold_price_krw, ?) "
                            "WHERE post_url = ?;",
                            (sku_id, confirmed_price, post_url),
                        )
                    from nnos.ledger.band_ledger_repo import (
                        BandLedgerRepository,
                        extract_band_pid,
                    )

                    band_repo = BandLedgerRepository(self.db)
                    band_repo.mark_band_post_sold(
                        post_url=post_url, sold_price_krw=confirmed_price
                    )
                    band_repo.upsert_cross_link(
                        sku_id=sku_id,
                        channel_code=ChannelCode.BAND.value,
                        remote_pid=extract_band_pid(post_url),
                        account_id=str(
                            getattr(candidate, "account_id", "default") or "default"
                        ),
                        remote_url=post_url,
                        match_status="CONFIRMED",
                        confidence=1.0,
                        match_rationale="판매확정 (영구 1:1 연결)",
                    )
                except Exception:
                    pass
            for listing in listings.list_for_sku(sku_id):
                if (listing.channel_code == ChannelCode.BAND
                        and listing.remote_url == post_url
                        and listing.listing_status != ListingStatus.SOLD_HERE):
                    try:
                        listings.transition_listing(
                            listing.listing_id,
                            ListingStatus.SOLD_HERE,
                            expected_from=listing.listing_status,
                            now=now_iso,
                        )
                    except Exception:
                        pass
            service._emit_progress(
                progress_callback,
                index,
                len(confirmed),
                f"OS SOLD 반영 {sku_id}",
            )
        hidden_result = self.set_bunjang_hidden_batch(marked, hidden=True) if marked else {
            "changed_sku_ids": [], "failed": []
        }
        return {
            "os_marked_sold": marked,
            "bunjang_hidden": list(hidden_result.get("changed_sku_ids", ())),
            "bunjang_hide_failed": list(hidden_result.get("failed", ())),
        }

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only default/slot2 own posts, mark OS SOLD, then hide Bunjang."""
        registry = getattr(self, "channel_registry", None)
        band_adapters: list[Any] = []
        if registry is not None:
            by_account: dict[str, Any] = {}
            for adapter in registry.list_by_channel(ChannelCode.BAND):
                account_id = str(getattr(adapter, "account_id", "") or "")
                if account_id in {"default", "slot2"}:
                    by_account.setdefault(account_id, adapter)
            band_adapters = [
                by_account[account_id]
                for account_id in ("default", "slot2")
                if account_id in by_account
            ]
        result = CashflowService(self.db).reconcile_band_sales_and_hide_bunjang(
            band_adapters=band_adapters,
            hide_callback=self.set_bunjang_hidden_batch,
            auto_mode=auto_mode,
            progress_callback=progress_callback,
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker) and not result.get("band_sync_failed"):
            for adapter in band_adapters:
                account_id = str(getattr(adapter, "account_id", "default") or "default")
                try:
                    marker("band", account_id)
                except Exception:
                    pass
        return result

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated name retained for callers; it performs hidden-state changes only."""
        return self.reconcile_band_sales_and_hide_bunjang(
            progress_callback=progress_callback
        )

    def run_band_daily_sync_and_learn(
        self,
        *,
        manual: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Run the 21:30 owned-account sync followed immediately by seven-day learning."""
        now = kst_now()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_planned_for_date FROM scheduler_checkpoints WHERE task_key = ?;",
                (_BAND_DAILY_CHECKPOINT,),
            ).fetchone()
        last_completed = str(row["last_planned_for_date"] or "") if row else ""
        planned_slot = (
            now.date().isoformat()
            if manual and now.time() >= time(21, 30)
            else pending_band_daily_sync_slot(now, last_completed)
        )
        if not manual and planned_slot is None:
            return {"skipped": True, "reason": "오늘 회차가 이미 완료되었습니다."}

        if planned_slot:
            with self.db.write_transaction() as conn:
                current = conn.execute(
                    """SELECT last_planned_for_date, status, detail_json
                       FROM scheduler_checkpoints WHERE task_key = ?;""",
                    (_BAND_DAILY_CHECKPOINT,),
                ).fetchone()
                if (
                    not manual
                    and current
                    and str(current["last_planned_for_date"] or "") == planned_slot
                ):
                    return {"skipped": True, "reason": "해당 회차가 이미 완료되었습니다."}
                if current and current["status"] == "RUNNING":
                    try:
                        details = json.loads(str(current["detail_json"] or "{}"))
                        running_pid = int(details.get("pid", 0))
                        running_slot = str(details.get("running_slot", ""))
                        if running_slot == planned_slot and running_pid > 0:
                            os.kill(running_pid, 0)
                            return {"skipped": True, "reason": "같은 회차가 이미 실행 중입니다."}
                    except (OSError, ValueError, TypeError, json.JSONDecodeError):
                        pass
                conn.execute(
                    """INSERT INTO scheduler_checkpoints (
                           task_key, last_started_at, status, detail_json, updated_at
                       ) VALUES (?, ?, 'RUNNING', ?, ?)
                       ON CONFLICT(task_key) DO UPDATE SET
                           last_started_at = excluded.last_started_at,
                           status = 'RUNNING', detail_json = excluded.detail_json,
                           updated_at = excluded.updated_at;""",
                    (
                        _BAND_DAILY_CHECKPOINT,
                        now.isoformat(timespec="seconds"),
                        json.dumps({"running_slot": planned_slot, "pid": os.getpid()}),
                        now.isoformat(timespec="seconds"),
                    ),
                )

        try:
            sync_result = self.reconcile_band_sales_and_hide_bunjang(
                auto_mode=not manual, progress_callback=progress_callback
            )
            if sync_result.get("band_sync_failed"):
                raise RuntimeError(
                    "밴드 계정 스캔 실패: "
                    + json.dumps(sync_result["band_sync_failed"], ensure_ascii=False)
                )
            posts = self.learn_band_market_history(
                days=7,
                skip_existing_closed=True,
                progress_callback=progress_callback,
            )
        except Exception as exc:
            if planned_slot:
                with self.db.write_transaction() as conn:
                    conn.execute(
                        """UPDATE scheduler_checkpoints
                           SET status='FAILED', detail_json=?, updated_at=?
                           WHERE task_key=?;""",
                        (json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                         kst_now().isoformat(timespec="seconds"), _BAND_DAILY_CHECKPOINT),
                    )
            raise
        if planned_slot:
            finished = kst_now().isoformat(timespec="seconds")
            with self.db.write_transaction() as conn:
                conn.execute(
                    """UPDATE scheduler_checkpoints
                       SET last_planned_for_date=?, last_succeeded_at=?, status='SUCCEEDED',
                           detail_json=?, updated_at=? WHERE task_key=?;""",
                    (
                        planned_slot,
                        finished,
                        json.dumps({"sold": sync_result.get("os_marked_sold", []),
                                    "hidden": sync_result.get("bunjang_hidden", []),
                                    "learned_posts": len(posts)}, ensure_ascii=False),
                        finished,
                        _BAND_DAILY_CHECKPOINT,
                    ),
                )
        return {"skipped": False, "slot": planned_slot, "sync": sync_result, "posts": posts}

    def apply_and_push_bunjang_urgent(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        push_remote: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        candidates = service.resolve_candidates(items, policy=policy)
        skus = SkuRepository(self.db)
        already_synced: list[str] = []
        for candidate in candidates:
            if not candidate.bunjang_eligible:
                continue
            sku = skus.get_sku(candidate.sku_id)
            if sku is None:
                continue
            backup = sku.attributes.get("cashflow_backup")
            if (
                isinstance(backup, Mapping)
                and sku.attributes.get("bunjang_sync_dirty") is False
            ):
                already_synced.append(candidate.sku_id)
        already_synced = list(dict.fromkeys(already_synced))
        already_synced_set = set(already_synced)
        apply_items = [
            item
            for item in items
            if (
                item.sku_id
                if isinstance(item, CashflowCandidate)
                else str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            not in already_synced_set
        ]
        local = service.apply_bunjang_urgent_prices(
            apply_items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            policy=policy,
        )
        pushed: dict[str, Any] | None = None
        if push_remote and local["applied_sku_ids"]:
            try:
                pushed = self.push_bunjang_updates(
                    list(local["applied_sku_ids"]),
                    progress_callback=progress_callback,
                )
            except Exception as exc:
                pending_ids = list(local["applied_sku_ids"])
                pushed = {
                    "applied_sku_ids": [],
                    "failed_count": len(pending_ids),
                    "failed": [
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        for sku_id in pending_ids
                    ],
                }
        applied_ids = (
            list(pushed.get("applied_sku_ids", ()))
            if pushed is not None
            else list(local["applied_sku_ids"])
        )
        push_failed = int(pushed.get("failed_count", 0)) if pushed else 0
        return {
            "applied_count": len(applied_ids),
            "applied_sku_ids": applied_ids,
            "local_applied_count": int(local["applied_count"]),
            "local_applied_sku_ids": list(local["applied_sku_ids"]),
            "blocked_count": int(local["blocked_count"]),
            "blocked": local["blocked"],
            "excluded_count": int(local["excluded_count"]),
            "excluded": local["excluded"],
            "failed_count": int(local["failed_count"]) + push_failed,
            "local_failed": local["failed"],
            "already_synced_count": len(already_synced),
            "already_synced_sku_ids": already_synced,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def restore_and_push_bunjang_backup(
        self,
        sku_ids: Sequence[str],
        *,
        push_remote: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        local = CashflowService(self.db).restore_bunjang_backup_prices(sku_ids)
        pushed: dict[str, Any] | None = None
        if push_remote and local["restored_sku_ids"]:
            pushed = self.push_bunjang_updates(
                list(local["restored_sku_ids"]),
                progress_callback=progress_callback,
            )
        return {
            **local,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        direct_shell: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
        allow_excluded: bool = False,
    ) -> dict[str, Any]:
        try:
            from nnos.channels.band.shell_bridge import ShellBandBridge

            bridge = ShellBandBridge(
                self.storage,
                self.db,
                self.channel_registry,
                background_mode=bool(getattr(self, "chrome_background_mode", False)),
            )
            account_ids = {
                account.id
                for account in bridge.accounts_store.load()
                if account.enabled and account.id in {"default", "slot2"}
            }
        except (ImportError, AttributeError, TypeError, OSError):
            account_ids = set()
            bridge = None
        if not direct_shell or bridge is None or account_ids != {"default", "slot2"}:
            return CashflowService(self.db).enqueue_band_channeling_reservations(
                items,
                mode=mode,
                allow_below_floor=allow_below_floor,
                policy=policy,
                direct_shell=False,
                progress_callback=progress_callback,
                allow_excluded=allow_excluded,
            )
        result = CashflowService(self.db).enqueue_band_channeling_reservations(
            items,
            mode=mode,
            allow_below_floor=allow_below_floor,
            policy=policy,
            direct_shell=True,
            progress_callback=progress_callback,
            allow_excluded=allow_excluded,
        )
        shell_result = bridge.publish_cashflow_reservations(
            result.get("queued", ()),
            progress_callback=progress_callback,
            background=bool(getattr(self, "chrome_background_mode", False)),
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in shell_result.get("succeeded_accounts", ()):
                try:
                    marker("band", str(account))
                except Exception:
                    pass
        result["shell_band"] = shell_result
        result["shell_band_direct"] = True
        result["failed_count"] += int(shell_result.get("failed_count", 0))
        result["failed"].extend(shell_result.get("failed", ()))
        return result

    def enqueue_band_solo_reservations(
        self,
        sku_ids: Sequence[str],
        *,
        band_price_override_krw: int | None = None,
        direct_shell: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Prepare ledger SKUs for BAND-only publishing, then use the shared pipeline."""
        service = CashflowService(self.db)
        candidates, skipped, preparation_failures = service._prepare_band_solo_candidates(
            sku_ids,
            band_price_override_krw=band_price_override_krw,
            progress_callback=progress_callback,
        )
        result = self.enqueue_band_channeling_reservations(
            candidates,
            mode="SHELL",
            allow_below_floor=True,
            policy=CashflowPolicy(exclude_new_sourcing=False),
            direct_shell=direct_shell,
            progress_callback=progress_callback,
            allow_excluded=True,
        )
        result["failed"].extend(preparation_failures)
        result["failed_count"] += len(preparation_failures)
        result["skipped"] = skipped
        result["skipped_count"] = len(skipped)
        return result

    def execute_full_cashflow_channeling(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        band_mode: str = "SHELL",
        allow_below_floor: bool = False,
        push_bunjang: bool = True,
        enqueue_band: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        active_policy = policy or CashflowPolicy()
        resolved = service.resolve_candidates(items, policy=active_policy)
        bunjang_result = self.apply_and_push_bunjang_urgent(
            items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            push_remote=push_bunjang,
            policy=policy,
            progress_callback=progress_callback,
        )
        band_result: dict[str, Any] | None = None
        if enqueue_band:
            band_result = self.enqueue_band_channeling_reservations(
                resolved,
                mode=band_mode,
                allow_below_floor=allow_below_floor,
                policy=active_policy,
                progress_callback=progress_callback,
            )
        band_queued_ids = (
            [str(item.get("sku_id", "")) for item in band_result.get("queued", ())]
            if band_result is not None
            else []
        )
        changed_ids = list(
            dict.fromkeys([*bunjang_result["local_applied_sku_ids"], *band_queued_ids])
        )
        bunjang_target_count = len(
            {
                candidate.sku_id
                for candidate in resolved
                if candidate.bunjang_eligible
            }
        )
        bunjang_complete_count = min(
            bunjang_target_count,
            int(bunjang_result["applied_count"])
            + int(bunjang_result.get("already_synced_count", 0)),
        )
        bunjang_not_applied_count = max(
            0, bunjang_target_count - bunjang_complete_count
        )
        bunjang_summary = (
            f"번개 반영 {bunjang_complete_count}건 / "
            f"미반영 {bunjang_not_applied_count}건"
        )
        failure_details: list[Mapping[str, Any]] = [
            item
            for item in bunjang_result.get("local_failed", ())
            if isinstance(item, Mapping)
        ]
        pushed = bunjang_result.get("push")
        if isinstance(pushed, Mapping):
            failure_details.extend(
                item
                for item in pushed.get("failed", ())
                if isinstance(item, Mapping)
            )
        not_applied_reasons = []
        if bunjang_result.get("failed_count"):
            not_applied_reasons.append(f"실패 {bunjang_result['failed_count']}건")
        if bunjang_result.get("blocked_count"):
            not_applied_reasons.append(f"방어선 차단 {bunjang_result['blocked_count']}건")
        if bunjang_result.get("excluded_count"):
            not_applied_reasons.append(f"제외 {bunjang_result['excluded_count']}건")
        if isinstance(pushed, Mapping) and pushed.get("skipped_count"):
            not_applied_reasons.append(
                f"원격 리스팅 미확인 {pushed['skipped_count']}건"
            )
        if not_applied_reasons:
            bunjang_summary += f" ({' · '.join(not_applied_reasons)})"
        if failure_details:
            first_error = str(
                failure_details[0].get("error")
                or failure_details[0].get("reason")
                or "상세 원인 미제공"
            )
            bunjang_summary += f" · 첫 실패: {first_error[:120]}"
        return {
            "requested_count": len(items),
            "bunjang_applied_count": int(bunjang_result["applied_count"]),
            "bunjang_local_applied_count": int(
                bunjang_result["local_applied_count"]
            ),
            "bunjang_failed_count": int(bunjang_result["failed_count"]),
            "bunjang_blocked_count": int(bunjang_result["blocked_count"]),
            "bunjang_already_synced_count": int(
                bunjang_result.get("already_synced_count", 0)
            ),
            "bunjang_not_applied_count": bunjang_not_applied_count,
            "bunjang_summary": bunjang_summary,
            "band_queued_count": (
                int(band_result["queued_count"]) if band_result is not None else 0
            ),
            "band_already_channeled_count": (
                len(band_result["already_channeled"])
                if band_result is not None
                else 0
            ),
            "band_blocked_count": (
                int(band_result.get("blocked_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible_count": (
                int(band_result.get("skipped_ineligible_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible": (
                list(band_result.get("skipped_ineligible", ()))
                if band_result is not None
                else []
            ),
            "band_failed_count": (
                int(band_result.get("failed_count", 0))
                if band_result is not None
                else 0
            ),
            "band_days_span": (
                int(band_result.get("days_span", 0))
                if band_result is not None
                else 0
            ),
            "band_first_scheduled_kst": (
                band_result.get("first_scheduled_kst")
                if band_result is not None
                else None
            ),
            "band_last_scheduled_kst": (
                band_result.get("last_scheduled_kst")
                if band_result is not None
                else None
            ),
            "skus_changed": changed_ids,
            "bunjang": bunjang_result,
            "band": band_result,
        }

    def build_band_urgent_copy(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
    ) -> str:
        return CashflowService(self.db).build_band_copy_text(items, mode=mode)


__all__ = [
    "BAND_ALLOWED_PRICES",
    "CashflowCandidate",
    "CashflowPolicy",
    "CashflowService",
    "CashflowServiceMixin",
    "SAME_DAY_TAG",
    "URGENT_SALE_NOTICE",
    "_ACTIVE_CHANNEL_STATUSES",
    "_BAND_CHANNELED_STATUSES",
    "_BAND_DAILY_CHECKPOINT",
    "_BAND_SALE_STATUSES",
    "_BAND_UNKNOWN_DATE",
    "_BOTTOM_TOKENS",
    "_BUNJANG_TITLE_LIMIT",
    "_CHANNEL_ORDER",
    "_COAT_TOKENS",
    "_HEAVY_OUTERWEAR_TOKENS",
    "_LIGHT_OUTERWEAR_TOKENS",
    "_LIGHT_TOP_TOKENS",
    "_MID_TOP_TOKENS",
    "_NON_TERMINAL_STATES",
    "_PADDING_TOKENS",
    "_TIER_LABELS",
    "_WINTER_TOKENS",
    "_ai_price_anchor",
    "_attribute_anchor_int",
    "_attribute_float",
    "_attribute_int",
    "_band_eligibility",
    "_band_post_title",
    "_band_price_bounds",
    "_band_row_date",
    "_band_row_is_sale",
    "_bunjang_title_with_same_day_tag",
    "_candidate_reference_date",
    "_ceil_1000",
    "_compute_ai_optimal_price_krw",
    "_compute_band_price_krw",
    "_date_prefix",
    "_earliest_band_schedule",
    "_estimate_garment_weight_kg",
    "_fee_basis_points",
    "_is_band_padding",
    "_is_band_padding_or_coat",
    "_is_excluded_attribute",
    "_normalize_tier",
    "_resolve_band_gender",
    "_round_1000",
    "_round_ratio_krw",
    "_safe_krw",
    "_sku_reference_date",
    "_snap_band_trade_price",
    "_snap_interval_to_ten",
    "_snap_minute_to_ten",
    "emit_progress",
    "match_band_sold_signal",
    "pending_band_daily_sync_slot",
    "reconcile_band_sales_and_delete_bunjang",
    "reconcile_band_sales_and_hide_bunjang",
    "signal_identity",
    "summarize_band_sales_by_date",
]

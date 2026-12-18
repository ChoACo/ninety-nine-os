"""Cashflow candidate scoring and Band rotation pool queries (PR-78)."""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any

from nnos.domain.band_rotation_planner import (
    assign_two_account_slots,
    classify_rotation_slot,
    inspect_band_listings_for_rotation,
    interleave_rotation_batch,
    parse_kst_datetime,
)
from nnos.domain.entities import Sku
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    SkuState,
)
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mappers import row_to_sku

from .band_rotation_queries import (
    load_active_future_band_reserved_sku_ids,
    load_band_ledger_exposure_history,
    load_sold_or_unavailable_sku_ids,
)
from .cashflow_models import (
    _ACTIVE_CHANNEL_STATUSES,
    _BAND_CHANNELED_STATUSES,
    _CHANNEL_ORDER,
    _NON_TERMINAL_STATES,
    _WINTER_TOKENS,
    CashflowCandidate,
    CashflowPolicy,
    _attribute_float,
    _attribute_int,
    _band_eligibility,
    _band_price_bounds,
    _ceil_1000,
    _compute_ai_optimal_price_krw,
    _date_prefix,
    _estimate_garment_weight_kg,
    _fee_basis_points,
    _is_band_padding,
    _is_excluded_attribute,
    _normalize_tier,
    _resolve_band_gender,
    _round_ratio_krw,
    _sku_reference_date,
    _snap_band_trade_price,
)


class CashflowCandidateMixin:
    """Candidate evaluation and Band rotation pool selection for CashflowService."""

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

    def _sold_or_unavailable_sku_ids(
        self, skus: Sequence[Sku] | None = None
    ) -> set[str]:
        return load_sold_or_unavailable_sku_ids(self.db, skus)

    def _band_ledger_exposure_history(
        self,
    ) -> dict[str, tuple[int, datetime | None]]:
        return load_band_ledger_exposure_history(self.db)

    def _band_channeled_sku_ids(
        self, sku_ids: Sequence[str], *, now_kst: datetime | None = None
    ) -> set[str]:
        return load_active_future_band_reserved_sku_ids(
            self.db, sku_ids, now_kst=parse_kst_datetime(now_kst) or self._now()
        )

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
            return CashflowCandidateMixin._is_winter_candidate(candidate)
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

        raw_band_price = (
            int(sku.band_list_price_krw)
            if sku.band_list_price_krw is not None and int(sku.band_list_price_krw) >= 1_000
            else 0
        )
        # Treat band_list_price_krw copied 1:1 from high base_list_price_krw as unset
        is_synced_base_copy = (
            raw_band_price >= 15_000
            and int(sku.base_list_price_krw or 0) == raw_band_price
        )
        existing_band_price = 0 if is_synced_base_copy else raw_band_price
        if policy.band_price_override_krw and int(policy.band_price_override_krw) >= 1_000:
            recommended_band = int(policy.band_price_override_krw)
            band_rationale = f"사용자 지정가 · {recommended_band:,}원"
        elif existing_band_price > 0:
            recommended_band = existing_band_price
            band_rationale = f"기존 밴드 지정가 · {recommended_band:,}원"
        elif band_eligible:
            from .cashflow_models import compute_band_ai_price_with_rationale

            recommended_band, band_rationale = compute_band_ai_price_with_rationale(
                sku,
                tier=tier,
                current_price=current_price,
                age_days=age_days,
                views=views,
                likes=likes,
                season_status=season_status,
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
        """List unsold Band candidates ordered by daily 60-item rotation priority."""
        active_policy = replace(
            policy or CashflowPolicy(),
            cutoff_date_kst=None,
            exclude_new_sourcing=False,
        )
        now = parse_kst_datetime(now_kst) or self._now()
        raw_skus = self._load_skus()
        sold_ids = self._sold_or_unavailable_sku_ids(raw_skus)
        skus = [sku for sku in raw_skus if sku.sku_id not in sold_ids]
        channels = self._active_channels_for([sku.sku_id for sku in skus])
        thumbnail_paths = self._thumbnail_paths_for([sku.sku_id for sku in skus])
        ledger_history = self._band_ledger_exposure_history()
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
        posted_sort_key_by_sku: dict[str, str] = {}
        preferred_slot_by_sku: dict[str, str] = {}
        gender_by_sku: dict[str, str] = {}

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
            if rotation is not None and rotation.rotation_status is BandRotationStatus.SOLD:
                continue

            listing_info = inspect_band_listings_for_rotation(
                listings.list_for_sku(sku.sku_id),
                now_kst=now,
            )
            ledger_count, ledger_last_dt = ledger_history.get(sku.sku_id, (0, None))
            rot_count = rotation.exposure_count if rotation is not None else 0
            rot_last_dt = (
                parse_kst_datetime(rotation.last_posted_at)
                if rotation is not None
                else None
            )

            exposure_count = max(rot_count, listing_info.past_post_count, ledger_count)
            latest_dt: datetime | None = None
            for dt_candidate in (rot_last_dt, listing_info.latest_posted_at, ledger_last_dt):
                if dt_candidate is not None and (latest_dt is None or dt_candidate > latest_dt):
                    latest_dt = dt_candidate

            slot_info = classify_rotation_slot(
                exposure_count=exposure_count,
                last_posted_at=latest_dt,
                has_active_future_reservation=listing_info.has_active_future_reservation,
                active_reservation_at=listing_info.active_reservation_scheduled_at,
                now_kst=now,
            )
            last_posted_iso = latest_dt.isoformat(timespec="seconds") if latest_dt else ""
            posted_sort_key_by_sku[sku.sku_id] = last_posted_iso
            preferred_slot_by_sku[sku.sku_id] = (
                str(rotation.next_account_slot or "default")
                if rotation is not None
                else "default"
            )
            gender_by_sku[sku.sku_id] = sku.gender_target.value

            pool.append(
                replace(
                    candidate,
                    band_exposure_count=exposure_count,
                    band_rotation_status=slot_info.status_label,
                    band_last_posted_at=last_posted_iso,
                    band_rotation_tier=slot_info.tier,
                    band_selectable=slot_info.selectable,
                    band_planned_account="",
                )
            )

        selectable = [item for item in pool if item.band_selectable]
        locked = [item for item in pool if not item.band_selectable]

        selectable.sort(
            key=lambda item: (
                item.band_rotation_tier,
                posted_sort_key_by_sku.get(item.sku_id, ""),
                item.band_exposure_count,
                -item.liquidity_score,
                item.sku_id,
            )
        )
        locked.sort(
            key=lambda item: (
                item.band_rotation_tier,
                posted_sort_key_by_sku.get(item.sku_id, ""),
                item.sku_id,
            )
        )

        # Interleave the top 60 selectable items for diverse Band feed cadence
        # and assign 30 + 30 across default (계정1) & slot2 (계정2).
        top_60_interleaved = interleave_rotation_batch(
            selectable,
            key_fn=lambda item: (
                item.brand.strip().casefold() or "(브랜드 미상)",
                item.category.strip().casefold() or "(카테고리 미상)",
                gender_by_sku.get(item.sku_id, ""),
            ),
            max_count=60,
        )
        assigned_pairs = assign_two_account_slots(
            top_60_interleaved,
            preferred_slot_fn=lambda item: preferred_slot_by_sku.get(item.sku_id, "default"),
            per_account=30,
        )
        top_60_ids = {item.sku_id for item, _slot in assigned_pairs}
        planned_top_60 = [
            replace(
                item,
                band_planned_account="계정1" if slot == "default" else "계정2",
            )
            for item, slot in assigned_pairs
        ]
        remaining_selectable = [
            item for item in selectable if item.sku_id not in top_60_ids
        ]
        return [*planned_top_60, *remaining_selectable, *locked]

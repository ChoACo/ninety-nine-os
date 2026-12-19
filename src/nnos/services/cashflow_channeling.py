"""Cashflow Bunjang urgent pricing and Band reservation channeling (PR-78)."""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from nnos.channels.band.post_content import band_post_body, clean_band_title
from nnos.domain.entities import KST, Sku
from nnos.domain.enums import (
    ChannelCode,
    ListingStatus,
    OutboxJobType,
    SkuState,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository

from .cashflow_models import (
    URGENT_SALE_NOTICE,
    CashflowCandidate,
    CashflowPolicy,
    _attribute_int,
    _bunjang_title_with_same_day_tag,
    _date_prefix,
    _earliest_band_schedule,
    _is_excluded_attribute,
    _snap_interval_to_ten,
)


class CashflowChannelingMixin:
    """Urgent pricing, backup restore, and Band reservation enqueue for CashflowService."""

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
        if allow_excluded:
            skipped_ineligible = []
        else:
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
            per_account = 30
            round_capacity = min(60, per_account * len(accounts))
        else:
            per_account = max(1, int(active_policy.band_per_account_limit))
            requested_round_limit = max(1, int(active_policy.band_daily_limit))
            round_capacity = min(
                requested_round_limit, per_account * len(accounts)
            )
        interval = max(0, int(active_policy.band_interval_minutes or 0))
        base_start = _earliest_band_schedule(
            now,
            hour=active_policy.band_start_hour_kst,
            minute=active_policy.band_start_minute_kst,
            schedule_date_kst=active_policy.band_schedule_date_kst,
        )
        sold_ids = self._sold_or_unavailable_sku_ids()
        sold_blocked = [
            {"sku_id": item.sku_id, "reason": "이미 판매완료된 상품입니다."}
            for item in candidates
            if item.sku_id in sold_ids
        ]
        candidates = [item for item in candidates if item.sku_id not in sold_ids]
        already_channeled = sorted(
            self._band_channeled_sku_ids(
                [item.sku_id for item in candidates], now_kst=now
            )
        )
        already_set = set(already_channeled)
        skus = SkuRepository(self.db)
        listings = ListingRepository(self.db)
        outbox = OutboxRepository(self.db)
        queued: list[dict[str, Any]] = []
        blocked: list[dict[str, Any]] = [dict(item) for item in excluded] + sold_blocked
        failed: list[dict[str, str]] = []
        schedule_index = (
            0
            if direct_shell
            else self._reserved_slots_on(base_start.date().isoformat())
        )
        account_slot_counts: dict[str, int] = {}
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
                override_price = (
                    int(active_policy.band_price_override_krw)
                    if active_policy.band_price_override_krw is not None
                    and int(active_policy.band_price_override_krw) >= 1_000
                    else 0
                )
                raw_sku_band_price = (
                    int(sku.band_list_price_krw)
                    if sku.band_list_price_krw is not None
                    and int(sku.band_list_price_krw) >= 1_000
                    else 0
                )
                is_synced_base_copy = (
                    raw_sku_band_price >= 15_000
                    and int(sku.base_list_price_krw or 0) == raw_sku_band_price
                )
                existing_sku_band_price = 0 if is_synced_base_copy else raw_sku_band_price
                manual_override = bool(sku.attributes.get("band_price_manual_override") is True)
                if override_price > 0:
                    price = override_price
                elif manual_override and existing_sku_band_price > 0:
                    price = existing_sku_band_price
                else:
                    price = candidate.recommended_band_price_krw
                if (
                    isinstance(price, bool)
                    or not isinstance(price, int)
                    or price <= 0
                ):
                    from .cashflow_models import compute_band_ai_price_with_rationale

                    fallback_price, _ = compute_band_ai_price_with_rationale(
                        sku,
                        tier=candidate.market_tier,
                        current_price=candidate.current_price_krw,
                        age_days=candidate.age_days,
                        views=candidate.views,
                        likes=candidate.likes,
                        season_status=candidate.season_status,
                        prev_band_price_krw=existing_sku_band_price,
                    )
                    price = int(fallback_price or max(1_000, candidate.band_floor_krw or 5_000))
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

                if direct_shell:
                    if len(accounts) == 1:
                        account_id = str(accounts[0])
                    else:
                        if not account_slot_counts:
                            try:
                                existing_rows = self.db.read_connection().execute(
                                    """
                                    SELECT COALESCE(NULLIF(account_id, ''), 'default') AS acct, COUNT(*) AS cnt
                                    FROM channel_listings
                                    WHERE UPPER(channel_code) = 'BAND'
                                      AND UPPER(listing_status) = 'RESERVED'
                                    GROUP BY COALESCE(NULLIF(account_id, ''), 'default');
                                    """
                                ).fetchall()
                                for er in existing_rows:
                                    account_slot_counts[f"__existing_{er['acct']}"] = int(er["cnt"] or 0)
                            except Exception:
                                pass
                        default_used = account_slot_counts.get("__existing_default", 0) + sum(
                            1 for q in queued if q.get("account_id") == "default"
                        )
                        slot2_used = account_slot_counts.get("__existing_slot2", 0) + sum(
                            1 for q in queued if q.get("account_id") == "slot2"
                        )
                        default_rem = max(0, 30 - default_used)
                        slot2_rem = max(0, 30 - slot2_used)
                        preferred = (
                            "slot2"
                            if candidate.band_planned_account == "계정2"
                            else ("default" if len(queued) % 2 == 0 else "slot2")
                        )
                        if preferred == "default" and default_rem > 0:
                            account_id = "default"
                        elif preferred == "slot2" and slot2_rem > 0:
                            account_id = "slot2"
                        elif default_rem >= slot2_rem and default_rem > 0:
                            account_id = "default"
                        elif slot2_rem > 0:
                            account_id = "slot2"
                        else:
                            account_id = "default" if default_used <= slot2_used else "slot2"
                    slot_idx = account_slot_counts.get(account_id, 0)
                    account_slot_counts[account_id] = slot_idx + 1
                    scheduled = base_start + timedelta(minutes=interval * slot_idx)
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
                    next_attrs = dict(sku.attributes)
                    next_attrs.pop("band_price_manual_override", None)
                    skus.update_sku(
                        sku.sku_id,
                        expected_lock_version=sku.lock_version,
                        attributes=next_attrs,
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
                    listing_id = ""
                    if not direct_shell:
                        listing = listings.create_listing(
                            sku_id=sku.sku_id,
                            channel_code=ChannelCode.BAND,
                            account_id=account_id,
                            listed_price_krw=price,
                            listing_status=ListingStatus.RESERVED,
                            channel_payload=payload,
                        )
                        listing_id = listing.listing_id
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
                        "listing_id": listing_id,
                        "title": sku.title,
                        "body": body,
                        "mode": str(mode or "SHELL").upper(),
                        "channel_payload": payload,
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
            attributes.pop("band_only", None)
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

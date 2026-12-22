"""Guardrailed autonomous Bunjang price markdown policy & executor."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from nnos.domain.entities import KST, kst_now
from nnos.domain.enums import SchedulerTaskStatus, SkuState
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.intelligence.pricing_engine_v2 import season_status_for_month
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.sku_repo import SkuRepository

logger = logging.getLogger(__name__)

AUTO_MARKDOWN_CHECKPOINT_KEY = "bunjang_auto_markdown_policy"

DEFAULT_AUTO_MARKDOWN_POLICY: dict[str, Any] = {
    "enabled": False,
    "max_daily_count": 20,
    "max_discount_pct": 15.0,
    "max_cumulative_discount_pct": 40.0,
    "high_end_price_threshold_krw": 70_000,
    "rotation_schedule_days": [5, 10, 15, 21],
    "exclude_high_end": True,
    "exclude_off_season": True,
    "consecutive_failures": 0,
    "kill_switch_tripped": False,
    "last_run_date": "",
    "today_approved_count": 0,
    "last_run_at": "",
    "last_summary": "",
}


def get_auto_markdown_policy(
    db: LedgerDatabase, *, now: datetime | None = None
) -> dict[str, Any]:
    """Read current guardrailed auto-markdown policy from SQLite checkpoints."""
    ref = (now or kst_now()).astimezone(KST)
    today = ref.date().isoformat()
    policy = dict(DEFAULT_AUTO_MARKDOWN_POLICY)
    try:
        cp = CheckpointRepository(db).get_checkpoint(AUTO_MARKDOWN_CHECKPOINT_KEY)
        if cp is not None and isinstance(cp.detail, dict):
            policy.update(cp.detail)
    except Exception:
        logger.debug("Failed reading auto-markdown checkpoint", exc_info=True)
    if str(policy.get("last_run_date") or "") != today:
        policy["today_approved_count"] = 0
    policy["enabled"] = bool(policy.get("enabled", False))
    policy["max_daily_count"] = max(1, min(50, int(policy.get("max_daily_count") or 20)))
    policy["max_discount_pct"] = max(
        5.0, min(15.0, float(policy.get("max_discount_pct") or 15.0))
    )
    policy["max_cumulative_discount_pct"] = max(
        10.0, min(50.0, float(policy.get("max_cumulative_discount_pct") or 40.0))
    )
    policy["high_end_price_threshold_krw"] = max(
        30_000, int(policy.get("high_end_price_threshold_krw") or 70_000)
    )
    policy["exclude_high_end"] = bool(policy.get("exclude_high_end", True))
    policy["exclude_off_season"] = bool(policy.get("exclude_off_season", True))
    policy["consecutive_failures"] = max(0, int(policy.get("consecutive_failures") or 0))
    policy["kill_switch_tripped"] = bool(policy.get("kill_switch_tripped", False))
    return policy


def update_auto_markdown_policy(
    db: LedgerDatabase,
    updates: dict[str, Any],
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persist updated guardrailed auto-markdown settings into SQLite SSOT."""
    ref = (now or kst_now()).astimezone(KST)
    policy = get_auto_markdown_policy(db, now=ref)
    if "enabled" in updates and updates["enabled"] is not None:
        policy["enabled"] = bool(updates["enabled"])
    if "max_daily_count" in updates and updates["max_daily_count"] is not None:
        policy["max_daily_count"] = max(1, min(50, int(updates["max_daily_count"])))
    if "max_discount_pct" in updates and updates["max_discount_pct"] is not None:
        policy["max_discount_pct"] = max(5.0, min(15.0, float(updates["max_discount_pct"])))
    if "exclude_high_end" in updates and updates["exclude_high_end"] is not None:
        policy["exclude_high_end"] = bool(updates["exclude_high_end"])
    if "exclude_off_season" in updates and updates["exclude_off_season"] is not None:
        policy["exclude_off_season"] = bool(updates["exclude_off_season"])
    if updates.get("reset_kill_switch"):
        policy["kill_switch_tripped"] = False
        policy["consecutive_failures"] = 0

    CheckpointRepository(db).upsert_checkpoint(
        AUTO_MARKDOWN_CHECKPOINT_KEY,
        status=SchedulerTaskStatus.SUCCEEDED,
        last_planned_for_date=str(policy.get("last_run_date") or ""),
        last_started_at=ref.isoformat(timespec="seconds"),
        last_succeeded_at=ref.isoformat(timespec="seconds"),
        detail=policy,
    )
    return policy


def _compute_bep_floor_krw(sku: Any) -> int:
    """Compute Q22/Q49/Q82 1kg=5,000 KRW + loss + fee Break-Even floor for L1 markdown."""
    sourcing_cost = int(getattr(sku, "sourcing_cost_krw", 0) or 0)
    attrs = getattr(sku, "attributes", None) or {}
    weight_kg = float(attrs.get("estimated_weight_kg") or 0.5)
    try:
        from nnos_shared.cost_policy import calculate_break_even_price

        bep = calculate_break_even_price(
            sourcing_cost_krw=sourcing_cost if sourcing_cost > 0 else None,
            weight_kg=weight_kg,
            channel="bunjang",
            shipping_included=False,
        )
        return bep.floor_price_krw
    except ImportError:
        base = sourcing_cost if sourcing_cost > 0 else int(round(weight_kg * 5_000 * 1.10))
        return max(3_000, int(((int(base / 0.965) + 99) // 100) * 100))


def run_guardrailed_auto_markdown(
    db: LedgerDatabase,
    runtime: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Auto-approve safe PRICE_RESISTANCE proposals within strict safety guardrails."""
    ref = (now or kst_now()).astimezone(KST)
    today = ref.date().isoformat()
    policy = get_auto_markdown_policy(db, now=ref)
    if not policy["enabled"]:
        return {
            "enabled": False,
            "approved_count": 0,
            "skipped_reason": "disabled",
            "policy": policy,
        }
    if policy.get("kill_switch_tripped"):
        return {
            "enabled": True,
            "approved_count": 0,
            "skipped_reason": "kill_switch_tripped",
            "policy": policy,
        }

    # Q25: respect 20:55~22:00 Damine/auction lockout and 02:45~03:15 reboot window
    from nnos.domain.damine_lockout import is_damine_lockout_window_kst

    cur_hm = (ref.hour, ref.minute)
    if (
        is_damine_lockout_window_kst(ref)
        or (20, 55) <= cur_hm <= (22, 0)
        or (2, 45) <= cur_hm <= (3, 15)
    ):
        return {
            "enabled": True,
            "approved_count": 0,
            "skipped_reason": "lockout_window",
            "policy": policy,
        }

    approve_fn = getattr(runtime, "approve_optimization_proposal", None)
    if not callable(approve_fn):
        return {
            "enabled": True,
            "approved_count": 0,
            "skipped_reason": "runtime_unavailable",
            "policy": policy,
        }

    already_today = int(policy.get("today_approved_count") or 0)
    remaining = max(0, int(policy["max_daily_count"]) - already_today)
    if remaining <= 0:
        return {
            "enabled": True,
            "approved_count": 0,
            "skipped_reason": "daily_cap_reached",
            "policy": policy,
        }

    prop_repo = OptimizationProposalRepository(db)
    sku_repo = SkuRepository(db)
    pending = prop_repo.list_proposals("PENDING")

    approved_ids: list[str] = []
    skipped_high_end = 0
    skipped_off_season = 0
    skipped_cap = 0
    consecutive_failures = int(policy.get("consecutive_failures") or 0)
    kill_tripped = False
    high_end_threshold = int(policy.get("high_end_price_threshold_krw") or 70_000)

    for prop in pending:
        if len(approved_ids) >= remaining or kill_tripped:
            break
        if prop.diagnosis_code != "PRICE_RESISTANCE" or prop.proposal_type != "PRICE":
            continue
        sku = sku_repo.get_sku(prop.sku_id)
        if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
            continue
        current_price = int(sku.base_list_price_krw or 0)
        proposed_price = prop.proposed_payload.get("base_list_price_krw")
        if (
            isinstance(proposed_price, bool)
            or not isinstance(proposed_price, int)
            or current_price <= 0
            or proposed_price >= current_price
        ):
            continue

        tier = str(sku.attributes.get("market_tier") or "NON_MAINSTREAM").upper()
        if policy["exclude_high_end"] and (
            tier == "HIGH_END" or current_price >= high_end_threshold
        ):
            skipped_high_end += 1
            continue

        season = str(sku.attributes.get("garment_season") or "ALL_SEASON").upper()
        season_status = season_status_for_month(season, ref.month)
        if policy["exclude_off_season"] and season_status == "OFF_SEASON":
            skipped_off_season += 1
            continue

        discount_pct = ((current_price - proposed_price) / current_price) * 100.0
        if discount_pct > float(policy["max_discount_pct"]) + 0.05:
            skipped_cap += 1
            continue

        min_floor = max(
            OptimizationAdvisor._minimum_price_for_sku(sku, tier),
            _compute_bep_floor_krw(sku),
        )
        if proposed_price < min_floor:
            skipped_cap += 1
            continue

        try:
            approve_fn(prop.proposal_id, apply_immediately=False)
            approved_ids.append(prop.proposal_id)
            consecutive_failures = 0
        except Exception as exc:
            consecutive_failures += 1
            logger.debug("Auto-markdown skipped %s: %s", prop.proposal_id, exc)
            if consecutive_failures >= 3:
                kill_tripped = True
                logger.warning("Auto-markdown kill-switch tripped after 3 consecutive failures")

    now_iso = ref.isoformat(timespec="seconds")
    new_today_count = already_today + len(approved_ids)
    daily_max = policy["max_daily_count"]
    summary = (
        f"자동 인하 승인 {len(approved_ids)}건 (금일 누적 {new_today_count}/{daily_max}건)"
        if approved_ids
        else f"가드레일 대상 없음 (고가제외 {skipped_high_end} · 역시즌제외 {skipped_off_season})"
    )
    policy["last_run_date"] = today
    policy["today_approved_count"] = new_today_count
    policy["consecutive_failures"] = consecutive_failures
    policy["kill_switch_tripped"] = kill_tripped
    policy["last_run_at"] = now_iso
    policy["last_summary"] = summary

    CheckpointRepository(db).upsert_checkpoint(
        AUTO_MARKDOWN_CHECKPOINT_KEY,
        status=SchedulerTaskStatus.SUCCEEDED,
        last_planned_for_date=today,
        last_started_at=now_iso,
        last_succeeded_at=now_iso,
        detail=policy,
    )
    return {
        "enabled": True,
        "approved_count": len(approved_ids),
        "approved_proposal_ids": approved_ids,
        "skipped_high_end": skipped_high_end,
        "skipped_off_season": skipped_off_season,
        "skipped_cap": skipped_cap,
        "kill_switch_tripped": kill_tripped,
        "summary": summary,
        "policy": policy,
    }


__all__ = [
    "AUTO_MARKDOWN_CHECKPOINT_KEY",
    "DEFAULT_AUTO_MARKDOWN_POLICY",
    "get_auto_markdown_policy",
    "run_guardrailed_auto_markdown",
    "update_auto_markdown_policy",
]

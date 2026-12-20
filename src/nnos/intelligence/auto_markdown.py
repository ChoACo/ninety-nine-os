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
    "max_daily_count": 10,
    "max_discount_pct": 15.0,
    "exclude_high_end": True,
    "exclude_off_season": True,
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
    policy["max_daily_count"] = max(1, min(30, int(policy.get("max_daily_count") or 10)))
    policy["max_discount_pct"] = max(
        5.0, min(15.0, float(policy.get("max_discount_pct") or 15.0))
    )
    policy["exclude_high_end"] = bool(policy.get("exclude_high_end", True))
    policy["exclude_off_season"] = bool(policy.get("exclude_off_season", True))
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
        policy["max_daily_count"] = max(1, min(30, int(updates["max_daily_count"])))
    if "max_discount_pct" in updates and updates["max_discount_pct"] is not None:
        policy["max_discount_pct"] = max(5.0, min(15.0, float(updates["max_discount_pct"])))
    if "exclude_high_end" in updates and updates["exclude_high_end"] is not None:
        policy["exclude_high_end"] = bool(updates["exclude_high_end"])
    if "exclude_off_season" in updates and updates["exclude_off_season"] is not None:
        policy["exclude_off_season"] = bool(updates["exclude_off_season"])

    CheckpointRepository(db).upsert_checkpoint(
        AUTO_MARKDOWN_CHECKPOINT_KEY,
        status=SchedulerTaskStatus.SUCCEEDED,
        last_planned_for_date=str(policy.get("last_run_date") or ""),
        last_started_at=ref.isoformat(timespec="seconds"),
        last_succeeded_at=ref.isoformat(timespec="seconds"),
        detail=policy,
    )
    return policy


def run_guardrailed_auto_markdown(
    db: LedgerDatabase,
    runtime: Any,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Auto-approve safe PRICE_RESISTANCE proposals within strict safety guardrails.

    Approved SKUs are marked ``bunjang_dirty_fields=['price']`` so Clockwork gear #2
    (``bunjang_dirty_push``) pushes the markdown to Bunjang and records ``applied_baseline``.
    """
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

    for prop in pending:
        if len(approved_ids) >= remaining:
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
        if policy["exclude_high_end"] and tier == "HIGH_END":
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

        min_floor = OptimizationAdvisor._minimum_price_for_sku(sku, tier)
        if proposed_price < min_floor:
            skipped_cap += 1
            continue

        try:
            approve_fn(prop.proposal_id, apply_immediately=False)
            approved_ids.append(prop.proposal_id)
        except Exception as exc:
            logger.debug("Auto-markdown skipped %s: %s", prop.proposal_id, exc)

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

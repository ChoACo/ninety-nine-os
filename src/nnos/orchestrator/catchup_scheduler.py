"""Deterministic wake-time catch-up runbook (Layer 4)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from nnos.channels.band.planner import next_weekdays, select_rotation_batch
from nnos.channels.base import SoldSignal
from nnos.channels.registry import ChannelRegistry
from nnos.domain.band_eligibility import evaluate_band_transfer_eligibility
from nnos.domain.entities import (
    KST,
    PRIORITY_PUBLISH,
    LiquidateTransitionCommand,
    Sku,
    kst_now,
)
from nnos.domain.enums import (
    ACTIVE_LISTING_STATUSES,
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    OutboxJobStatus,
    OutboxJobType,
    SchedulerTaskStatus,
    SkuState,
)
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.orchestrator.cross_channel_lock import (
    CrossChannelLock,
    DispatchReport,
    LockOutcome,
    OutboxDispatcher,
)
from nnos.transports.sleep_guard import PowerEvent

DEFAULT_MIN_MARKDOWN_PRICE_KRW: int = 15_000
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class MarkdownRule:
    """Age-based fixed KRW markdown, cumulative from the original listing price."""

    after_days: int
    markdown_amount_krw: int
    minimum_price_krw: int | None = None

    def __post_init__(self) -> None:
        if self.after_days < 0:
            raise ValueError("after_days must be >= 0")
        if self.markdown_amount_krw < 0:
            raise ValueError("markdown_amount_krw must be >= 0")
        if self.minimum_price_krw is not None and self.minimum_price_krw < 0:
            raise ValueError("minimum_price_krw must be >= 0")

    def price_after_markdown(
        self,
        base_price_krw: int,
        *,
        cost_floor_krw: int = 0,
        minimum_price_krw: int | None = None,
    ) -> int:
        """Subtract a fixed amount from the original price while preserving the floor."""
        if base_price_krw < 0 or cost_floor_krw < 0:
            raise ValueError("prices must be >= 0")
        minimum = (
            minimum_price_krw
            if minimum_price_krw is not None
            else self.minimum_price_krw
            if self.minimum_price_krw is not None
            else 10_000
        )
        if minimum < 0:
            raise ValueError("minimum_price_krw must be >= 0")
        return max(
            minimum,
            cost_floor_krw,
            base_price_krw - self.markdown_amount_krw,
        )


DEFAULT_MARKDOWN_RULES: tuple[MarkdownRule, ...] = (
    MarkdownRule(after_days=3, markdown_amount_krw=2_000),
    MarkdownRule(after_days=6, markdown_amount_krw=5_000),
)


@dataclass(frozen=True, slots=True)
class CatchUpReport:
    """Operator-facing summary of a single wake catch-up cycle."""

    wake_reason: PowerEvent
    started_at_kst: str
    completed_steps: tuple[str, ...] = ()
    failed_step: str | None = None
    errors: tuple[str, ...] = ()
    reclaimed_jobs: int = 0
    sold_signals: int = 0
    duplicate_sale_conflicts: tuple[str, ...] = ()
    liquidated_skus: tuple[str, ...] = ()
    markdown_jobs: tuple[str, ...] = ()
    publish_jobs: tuple[str, ...] = ()
    planned_for_date: date | None = None
    dispatch_reports: tuple[DispatchReport, ...] = ()

    @property
    def succeeded(self) -> bool:
        return self.failed_step is None


class WakeCatchUpScheduler:
    """Run required recovery, sale, liquidation, markdown, reserve, maintenance DAG."""

    STEP_KEYS: tuple[str, ...] = (
        "STEP_0_OUTBOX_RECOVERY",
        "SYNC_SOLD_ALL",
        "LIQUIDATE_14D",
        "PRICE_MARKDOWN",
        "BAND_NEXT_DAY_10AM_RESERVE",
        "IDLE_MAINTENANCE",
    )

    def __init__(
        self,
        unit_of_work: LedgerUnitOfWork,
        outbox_repo: OutboxRepository,
        checkpoint_repo: CheckpointRepository,
        band_rotation_repo: BandRotationRepository,
        channel_registry: ChannelRegistry,
        cross_channel_lock: CrossChannelLock,
        outbox_dispatcher: OutboxDispatcher,
        *,
        clock: Callable[[], datetime] = kst_now,
        archive_hook: Callable[[], object] | None = None,
        sold_media_cleanup_hook: Callable[[], object] | None = None,
        orphan_media_cleanup_hook: Callable[[], object] | None = None,
        sold_signal_hook: Callable[[SoldSignal, Sku], object] | None = None,
        markdown_rules: tuple[MarkdownRule, ...] = DEFAULT_MARKDOWN_RULES,
        minimum_sale_price_krw: int = 10_000,
        reserve_buffer_days: int = 1,
        rotation_batch_size: int = 10,
    ) -> None:
        if reserve_buffer_days < 1:
            raise ValueError("reserve_buffer_days must be >= 1")
        if rotation_batch_size < 1:
            raise ValueError("rotation_batch_size must be >= 1")
        if (
            isinstance(minimum_sale_price_krw, bool)
            or not isinstance(minimum_sale_price_krw, int)
            or minimum_sale_price_krw < 0
        ):
            raise ValueError("minimum_sale_price_krw must be a non-negative integer KRW amount")
        self._uow = unit_of_work
        self._outbox = outbox_repo
        self._checkpoints = checkpoint_repo
        self._rotations = band_rotation_repo
        self._registry = channel_registry
        self._cross_channel_lock = cross_channel_lock
        self._dispatcher = outbox_dispatcher
        self._clock = clock
        self._archive_hook = archive_hook
        self._sold_media_cleanup_hook = sold_media_cleanup_hook
        self._orphan_media_cleanup_hook = orphan_media_cleanup_hook
        self._sold_signal_hook = sold_signal_hook
        self._markdown_rules = tuple(sorted(markdown_rules, key=lambda rule: rule.after_days))
        self._minimum_sale_price_krw = minimum_sale_price_krw
        self._reserve_buffer_days = reserve_buffer_days
        self._rotation_batch_size = rotation_batch_size
        self._listings = ListingRepository(unit_of_work.db)
        self._skus = SkuRepository(unit_of_work.db)

    def run_catchup_cycle(
        self,
        wake_reason: PowerEvent,
        *,
        now_kst: datetime | None = None,
    ) -> CatchUpReport:
        """Run each catch-up phase strictly after its predecessor succeeds."""
        now = self._normalize_kst(now_kst or self._clock())
        now_iso = now.isoformat(timespec="milliseconds")
        wake_epoch_id = f"{wake_reason.value}:{now_iso}"
        target_plan_date = next_weekdays(
            now.date() + timedelta(days=self._reserve_buffer_days), 1
        )[0]
        report_state: dict[str, Any] = {
            "completed_steps": [],
            "errors": [],
            "reclaimed_jobs": 0,
            "sold_signals": 0,
            "duplicate_sale_conflicts": [],
            "liquidated_skus": [],
            "markdown_jobs": [],
            "publish_jobs": [],
            "planned_for_date": target_plan_date,
            "prior_band_checkpoint": self._checkpoints.get_checkpoint(
                "BAND_NEXT_DAY_10AM_RESERVE"
            ),
            "dispatch_reports": [],
        }
        callbacks: tuple[Callable[[], None], ...] = (
            lambda: self._step_0(now_iso, report_state),
            lambda: self._step_1(now_iso, wake_epoch_id, report_state),
            lambda: self._step_2(now_iso, wake_epoch_id, report_state),
            lambda: self._step_3(now, now_iso, wake_epoch_id, report_state),
            lambda: self._step_4(now, now_iso, wake_epoch_id, report_state),
            lambda: self._step_5(now_iso, wake_epoch_id, report_state),
        )
        failed_step: str | None = None
        for task_key, callback in zip(self.STEP_KEYS, callbacks, strict=True):
            planned_date = (
                target_plan_date.isoformat()
                if task_key == "BAND_NEXT_DAY_10AM_RESERVE"
                else None
            )
            self._checkpoints.start_task(
                task_key,
                planned_for_date=planned_date,
                wake_epoch_id=wake_epoch_id,
                detail={"wake_reason": wake_reason.value},
                now=now_iso,
            )
            try:
                callback()
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                self._checkpoints.fail_task(
                    task_key,
                    detail={"error": detail, "wake_reason": wake_reason.value},
                    now=now_iso,
                )
                report_state["errors"].append(f"{task_key}: {detail}")
                failed_step = task_key
                break
            self._checkpoints.complete_task(
                task_key,
                status=SchedulerTaskStatus.SUCCEEDED,
                detail={"wake_reason": wake_reason.value},
                now=now_iso,
            )
            report_state["completed_steps"].append(task_key)

        return CatchUpReport(
            wake_reason=wake_reason,
            started_at_kst=now_iso,
            completed_steps=tuple(report_state["completed_steps"]),
            failed_step=failed_step,
            errors=tuple(report_state["errors"]),
            reclaimed_jobs=int(report_state["reclaimed_jobs"]),
            sold_signals=int(report_state["sold_signals"]),
            duplicate_sale_conflicts=tuple(report_state["duplicate_sale_conflicts"]),
            liquidated_skus=tuple(report_state["liquidated_skus"]),
            markdown_jobs=tuple(report_state["markdown_jobs"]),
            publish_jobs=tuple(report_state["publish_jobs"]),
            planned_for_date=(
                report_state["planned_for_date"]
                if isinstance(report_state["planned_for_date"], date)
                else None
            ),
            dispatch_reports=tuple(report_state["dispatch_reports"]),
        )

    def _step_0(self, now: str, state: dict[str, Any]) -> None:
        reclaimed = self._outbox.reclaim_expired_leases(now=now)
        state["reclaimed_jobs"] = len(reclaimed)
        self._drain(state, job_types=(OutboxJobType.DELIST,))

    def _step_1(self, _now: str, _wake_epoch_id: str, state: dict[str, Any]) -> None:
        signals: list[SoldSignal] = []
        adapters = self._registry.all_adapters()
        bunjang_adapters = [
            adapter
            for adapter in adapters
            if adapter.channel_code is ChannelCode.BUNJANG
        ]
        bunjang_listings = (
            self._listings.list_sync_targets(
                channel_code=ChannelCode.BUNJANG,
                statuses=frozenset(ListingStatus),
            )
            if bunjang_adapters
            else []
        )
        bunjang_account_ids = {listing.account_id for listing in bunjang_listings}
        initial_default_only = not bunjang_account_ids
        for adapter in adapters:
            if adapter.channel_code is ChannelCode.BUNJANG:
                if initial_default_only:
                    if adapter.account_id != "default":
                        continue
                elif adapter.account_id not in bunjang_account_ids:
                    continue
            targets = self._listings.list_sync_targets(
                channel_code=adapter.channel_code,
                account_id=adapter.account_id,
                statuses=ACTIVE_LISTING_STATUSES,
            )
            signals.extend(adapter.sync_sold(targets))
        state["sold_signals"] = len(signals)
        for signal in signals:
            outcome: LockOutcome = self._cross_channel_lock.handle_sold_signal(signal)
            if outcome.duplicate_sale_conflict:
                state["duplicate_sale_conflicts"].append(outcome.conflict_detail)
                continue
            if outcome.result is not None and self._sold_signal_hook is not None:
                try:
                    self._sold_signal_hook(signal, outcome.result.sku)
                except Exception:
                    logger.exception(
                        "Sold-signal hook failed for %s", signal.remote_listing_id
                    )
            self._drain(state, job_types=(OutboxJobType.DELIST,))

    def _step_2(self, now: str, _wake_epoch_id: str, state: dict[str, Any]) -> None:
        liquidated: list[str] = []
        for rotation in self._rotations.list_expiry_targets(now=now):
            sku = self._uow.get_sku(rotation.sku_id)
            if sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            try:
                self._uow.liquidate_sku_and_delist_all(
                    LiquidateTransitionCommand(
                        sku_id=sku.sku_id,
                        actor="wake_catchup_scheduler",
                        reason="14일 경과 미판매 자동 폐기",
                        liquidated_at=now,
                    )
                )
                liquidated.append(sku.sku_id)
            except InventoryAlreadyLockedError:
                # A concurrent sale/terminal transition wins; never reverse it.
                continue
        state["liquidated_skus"] = liquidated
        self._drain(state, job_types=(OutboxJobType.LIQUIDATE_DELIST,))

    def _step_3(
        self, now: datetime, now_iso: str, _wake_epoch_id: str, state: dict[str, Any]
    ) -> None:
        jobs: list[str] = []
        candidates = [
            *self._skus.list_by_state(SkuState.LISTED),
            *self._skus.list_by_state(SkuState.ROTATING),
        ]
        for sku in candidates:
            since = self._markdown_anchor(sku)
            if since is None:
                continue
            age_days = (now.date() - since).days
            applicable = [rule for rule in self._markdown_rules if age_days >= rule.after_days]
            if not applicable:
                continue
            rule = applicable[-1]
            for listing in self._listings.list_for_sku(sku.sku_id):
                if listing.listing_status not in ACTIVE_LISTING_STATUSES:
                    continue
                if listing.channel_code not in {ChannelCode.BUNJANG, ChannelCode.FRUITS}:
                    continue
                base_price = (
                    sku.band_list_price_krw
                    if listing.channel_code == ChannelCode.BAND
                    else sku.base_list_price_krw
                )
                target_price = rule.price_after_markdown(
                    base_price,
                    cost_floor_krw=sku.sourcing_cost_krw,
                    minimum_price_krw=max(
                        DEFAULT_MIN_MARKDOWN_PRICE_KRW,
                        self._minimum_sale_price_krw,
                        sku.sourcing_cost_krw,
                        rule.minimum_price_krw or 0,
                    ),
                )
                if target_price >= listing.listed_price_krw:
                    continue
                job, _created = self._outbox.enqueue(
                    idempotency_key=(
                        f"markdown:{sku.sku_id}:{listing.listing_id}:"
                        f"{rule.after_days}:{target_price}"
                    ),
                    job_type=OutboxJobType.UPDATE_PRICE,
                    sku_id=sku.sku_id,
                    listing_id=listing.listing_id,
                    channel_code=listing.channel_code,
                    account_id=listing.account_id,
                    priority=50,
                    payload={
                        "new_price_krw": target_price,
                        "markdown_after_days": rule.after_days,
                        "markdown_amount_krw": rule.markdown_amount_krw,
                    },
                    now=now_iso,
                )
                jobs.append(job.job_id)
        state["markdown_jobs"] = jobs
        self._drain(state, job_types=(OutboxJobType.UPDATE_PRICE,))

    def _step_4(
        self, _now: datetime, now_iso: str, wake_epoch_id: str, state: dict[str, Any]
    ) -> None:
        target_date = state["planned_for_date"]
        prior = state["prior_band_checkpoint"]
        if (
            prior is not None
            and prior.status == SchedulerTaskStatus.SUCCEEDED
            and prior.last_planned_for_date == target_date.isoformat()
        ):
            return

        candidates = [
            rotation
            for rotation in self._rotations.list_rotation_candidates(now=now_iso)
            if self._uow.get_sku(rotation.sku_id).state
            not in {SkuState.SOLD, SkuState.LIQUIDATED}
            and evaluate_band_transfer_eligibility(
                self._uow.get_sku(rotation.sku_id),
                now_kst=_now,
            ).eligible
        ]
        start_dt = datetime.combine(target_date, time(hour=10), tzinfo=KST)
        plan = select_rotation_batch(
            candidates,
            start_dt=start_dt,
            days_count=1,
            daily_target=self._rotation_batch_size,
        )
        jobs: list[str] = []
        for slots in plan.assignments.values():
            for slot in slots:
                sku = self._uow.get_sku(slot.item.sku_id)
                # Recheck terminal state immediately before enqueue; Step 1/2 are SSOT.
                if sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                    continue
                price = sku.band_list_price_krw or sku.base_list_price_krw
                job, _created = self._outbox.enqueue(
                    idempotency_key=(
                        f"publish:{sku.sku_id}:{slot.account_id}:{target_date.isoformat()}"
                    ),
                    job_type=OutboxJobType.PUBLISH,
                    sku_id=sku.sku_id,
                    channel_code=ChannelCode.BAND,
                    account_id=slot.account_id,
                    priority=PRIORITY_PUBLISH,
                    payload={
                        "price_krw": price,
                        "scheduled_for_kst": slot.scheduled_at,
                        "title": sku.title,
                        "body": slot.item.band_body_text,
                    },
                    now=now_iso,
                )
                jobs.append(job.job_id)
                updated_status = (
                    BandRotationStatus.SCHEDULED
                    if job.status != OutboxJobStatus.RECONCILE_REQUIRED
                    else slot.item.rotation_status
                )
                if updated_status == BandRotationStatus.SCHEDULED:
                    self._rotations.update_rotation(
                        sku.sku_id,
                        rotation_status=updated_status,
                        exposure_count=slot.item.exposure_count + 1,
                        next_account_slot="slot2" if slot.account_id == "default" else "default",
                        now=now_iso,
                    )
        state["publish_jobs"] = jobs
        self._drain(state, job_types=(OutboxJobType.PUBLISH,))
        # Keep the planned date in the checkpoint whether the batch was empty or not.
        self._checkpoints.update_checkpoint(
            "BAND_NEXT_DAY_10AM_RESERVE",
            last_planned_for_date=target_date.isoformat(),
            last_wake_epoch_id=wake_epoch_id,
        )

    def _step_5(self, _now: str, _wake_epoch_id: str, _state: dict[str, Any]) -> None:
        if self._sold_media_cleanup_hook is not None:
            self._sold_media_cleanup_hook()
        if self._orphan_media_cleanup_hook is not None:
            self._orphan_media_cleanup_hook()
        if self._archive_hook is not None:
            self._archive_hook()
        self._uow.db.wal_checkpoint("PASSIVE")

    def _drain(self, state: dict[str, Any], *, job_types: tuple[OutboxJobType, ...]) -> None:
        state["dispatch_reports"].append(
            self._dispatcher.drain(max_jobs=10_000, job_types=job_types)
        )

    def _markdown_anchor(self, sku: Sku) -> date | None:
        rotation = self._rotations.get_rotation(sku.sku_id)
        value = sku.first_listed_at or (rotation.first_posted_at if rotation else None)
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
        return self._normalize_kst(parsed).date()

    @staticmethod
    def _normalize_kst(value: datetime) -> datetime:
        if value.tzinfo is None:
            return value.replace(tzinfo=KST)
        return value.astimezone(KST)


__all__ = [
    "CatchUpReport",
    "DEFAULT_MARKDOWN_RULES",
    "DEFAULT_MIN_MARKDOWN_PRICE_KRW",
    "MarkdownRule",
    "WakeCatchUpScheduler",
]

"""Layer-4 sale locking and fail-closed transactional outbox dispatch."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from nnos.channels.base import (
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import ChannelRegistry
from nnos.domain.entities import (
    KST,
    ChannelListing,
    CrossChannelLockResult,
    OutboxJob,
    SoldTransitionCommand,
    kst_now,
)
from nnos.domain.enums import (
    ListingStatus,
    OutboxJobType,
)
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.transports.sleep_guard import SleepGuard


@dataclass(frozen=True, slots=True)
class LockOutcome:
    """Result of trying to record one verified sale signal."""

    result: CrossChannelLockResult | None
    duplicate_sale_conflict: bool = False
    conflict_detail: str = ""


class CrossChannelLock:
    """Commit a sale and all sibling delists through the ledger transaction."""

    def __init__(self, unit_of_work: LedgerUnitOfWork) -> None:
        self._uow = unit_of_work
        self._listings = ListingRepository(unit_of_work.db)
        self._skus = SkuRepository(unit_of_work.db)

    def handle_sold_signal(self, signal: SoldSignal) -> LockOutcome:
        """Atomically lock the SKU and queue urgent sibling delists.

        A concurrent winner is reported to the caller rather than propagated as an
        exception, allowing the HUD's exception queue to surface the conflict.
        """
        listing = self._listings.find_by_remote_listing(
            channel_code=signal.channel_code,
            account_id=signal.account_id,
            remote_listing_id=signal.remote_listing_id,
        )
        sku_id = signal.sku_id or (listing.sku_id if listing is not None else None)
        if sku_id is None and signal.sku_code:
            sku = self._skus.get_by_sku_code(signal.sku_code)
            sku_id = sku.sku_id if sku is not None else None
        if sku_id is None:
            raise ValueError(
                "SoldSignal must resolve to a ledger SKU by sku_id, sku_code, or remote listing"
            )

        try:
            result = self._uow.record_sold_and_lock_channels(
                SoldTransitionCommand(
                    sku_id=sku_id,
                    sold_channel=signal.channel_code,
                    final_sold_price=signal.final_sold_price_krw,
                    actor=f"sync_sold:{signal.channel_code.value}:{signal.account_id}",
                    sold_account_id=signal.account_id,
                    winning_listing_id=listing.listing_id if listing is not None else None,
                    sold_reference_url=signal.remote_url
                    or (listing.remote_url if listing is not None else None),
                    price_source=signal.price_source,
                    winning_bidder_name=signal.winning_bidder_name,
                    winning_comment_text=signal.winning_comment_text,
                    sold_at=signal.detected_at,
                )
            )
        except InventoryAlreadyLockedError as exc:
            return LockOutcome(
                result=None,
                duplicate_sale_conflict=True,
                conflict_detail=str(exc),
            )
        return LockOutcome(result=result)


@dataclass(frozen=True, slots=True)
class DispatchReport:
    """Deterministic summary of jobs claimed by one drain operation."""

    claimed: tuple[str, ...] = ()
    completed: tuple[str, ...] = ()
    quarantined: tuple[str, ...] = ()


class OutboxDispatcher:
    """Execute ledger commands through registered adapters, never peer adapters."""

    def __init__(
        self,
        unit_of_work: LedgerUnitOfWork,
        outbox_repo: OutboxRepository,
        channel_registry: ChannelRegistry,
        sleep_guard: SleepGuard,
        *,
        clock: Callable[[], datetime] = kst_now,
    ) -> None:
        self._uow = unit_of_work
        self._outbox = outbox_repo
        self._registry = channel_registry
        self._sleep_guard = sleep_guard
        self._clock = clock
        self._listings = ListingRepository(unit_of_work.db)
        self._skus = SkuRepository(unit_of_work.db)

    def drain(
        self,
        max_jobs: int = 50,
        *,
        worker_id: str = "evening-daemon",
        job_types: Sequence[OutboxJobType] | None = None,
    ) -> DispatchReport:
        """Claim and dispatch jobs in priority order, isolating ambiguity immediately."""
        if max_jobs < 0:
            raise ValueError("max_jobs must be >= 0")
        claimed_ids: list[str] = []
        completed_ids: list[str] = []
        quarantined_ids: list[str] = []
        for _ in range(max_jobs):
            now = self._now_iso()
            job = self._outbox.claim_next(
                worker_id=worker_id,
                now=now,
                job_types=job_types,
            )
            if job is None:
                break
            claimed_ids.append(job.job_id)
            try:
                with self._sleep_guard.critical_section(
                    f"outbox:{job.job_type.value}:{job.job_id}"
                ):
                    outcome = self._execute(job, now=now)
                if not _is_verified_success(outcome):
                    detail = _outcome_error(outcome)
                    self._quarantine(job, worker_id, detail)
                    quarantined_ids.append(job.job_id)
                    continue
                self._outbox.complete_job(
                    job.job_id, worker_id=worker_id, now=self._now_iso()
                )
                completed_ids.append(job.job_id)
            except Exception as exc:
                self._quarantine(job, worker_id, f"{type(exc).__name__}: {exc}")
                quarantined_ids.append(job.job_id)
        return DispatchReport(
            claimed=tuple(claimed_ids),
            completed=tuple(completed_ids),
            quarantined=tuple(quarantined_ids),
        )

    def _execute(self, job: OutboxJob, *, now: str) -> MutationOutcome | PublishOutcome:
        adapter = self._registry.get(job.channel_code, job.account_id)
        if job.job_type in {OutboxJobType.DELIST, OutboxJobType.LIQUIDATE_DELIST}:
            listing = self._listing_for(job)
            result = adapter.delist(
                listing,
                reason=str(job.payload.get("reason", job.job_type.value)),
            )
            if _is_verified_success(result):
                self._listings.transition_listing(
                    listing.listing_id,
                    ListingStatus.DELISTED,
                    now=now,
                )
            return result
        if job.job_type == OutboxJobType.UPDATE_PRICE:
            listing = self._listing_for(job)
            price = _payload_int(job.payload, "new_price_krw")
            result = adapter.update_price(listing, price)
            if _is_verified_success(result):
                self._listings.update_listing(
                    listing.listing_id,
                    listed_price_krw=price,
                    now=now,
                )
            return result
        if job.job_type == OutboxJobType.PUBLISH:
            sku = self._skus.get_sku(job.sku_id)
            if sku is None:
                raise ValueError(f"Publish SKU not found: {job.sku_id}")
            paths = self._media_paths(job.sku_id)
            request = PublishRequest(
                sku=sku,
                channel_code=job.channel_code,
                account_id=job.account_id,
                price_krw=_payload_int(job.payload, "price_krw"),
                media_paths=paths,
                idempotency_key=job.idempotency_key,
                scheduled_for_kst=_payload_str_or_none(job.payload, "scheduled_for_kst"),
                title_override=_payload_str_or_none(job.payload, "title"),
                body_override=_payload_str_or_none(job.payload, "body"),
                extra_payload=_payload_dict(job.payload, "extra_payload"),
            )
            publish_result = adapter.publish(request)
            if _is_verified_success(publish_result):
                self._uow.upsert_channel_listing(
                    sku_id=job.sku_id,
                    channel_code=job.channel_code,
                    account_id=job.account_id,
                    listed_price_krw=request.price_krw,
                    listing_status=publish_result.listing_status,
                    remote_listing_id=publish_result.remote_listing_id,
                    remote_url=publish_result.remote_url,
                    channel_payload=publish_result.channel_payload,
                    now=publish_result.published_at or now,
                )
            return publish_result
        raise ValueError(f"Unsupported outbox job type: {job.job_type.value}")

    def _listing_for(self, job: OutboxJob) -> ChannelListing:
        if job.listing_id is None:
            raise ValueError(f"{job.job_type.value} job has no listing_id")
        listing = self._listings.get_listing(job.listing_id)
        if listing is None:
            raise ValueError(f"Listing not found: {job.listing_id}")
        if listing.channel_code != job.channel_code or listing.account_id != job.account_id:
            raise ValueError(f"Outbox/listing target mismatch for {job.job_id}")
        return listing

    def _media_paths(self, sku_id: str) -> tuple[Path, ...]:
        with self._uow.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT original_path FROM sku_media
                WHERE sku_id = ? AND storage_tier = 'HOT_SSD'
                ORDER BY is_primary DESC, sort_order ASC, media_id ASC;
                """,
                (sku_id,),
            ).fetchall()
        return tuple(Path(str(row["original_path"])) for row in rows)

    def _quarantine(self, job: OutboxJob, worker_id: str, error: str) -> None:
        self._outbox.quarantine_job(
            job.job_id,
            error=error,
            worker_id=worker_id,
            now=self._now_iso(),
        )
        if job.listing_id is not None:
            listing = self._listings.get_listing(job.listing_id)
            if listing is not None and listing.listing_status != ListingStatus.RECONCILE_REQUIRED:
                try:
                    self._listings.transition_listing(
                        listing.listing_id,
                        ListingStatus.RECONCILE_REQUIRED,
                        error_detail=error,
                        now=self._now_iso(),
                    )
                except Exception:
                    # The persistent outbox quarantine is authoritative even if a
                    # listing's lifecycle no longer permits this secondary update.
                    pass

    def _now_iso(self) -> str:
        now = self._clock()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        else:
            now = now.astimezone(KST)
        return now.isoformat(timespec="milliseconds")


def _is_verified_success(outcome: MutationOutcome | PublishOutcome) -> bool:
    return (
        outcome.succeeded
        and outcome.verified
        and not outcome.reconcile_required
        and (
            not isinstance(outcome, PublishOutcome)
            or outcome.listing_status != ListingStatus.RECONCILE_REQUIRED
        )
    )


def _outcome_error(outcome: MutationOutcome | PublishOutcome) -> str:
    detail = outcome.error_detail or "Marketplace outcome was not verified"
    return f"RECONCILE_REQUIRED: {detail}"


def _payload_int(payload: dict[str, Any], key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Outbox payload {key!r} must be a non-negative integer")
    return value


def _payload_str_or_none(payload: dict[str, Any], key: str) -> str | None:
    value = payload.get(key)
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"Outbox payload {key!r} must be a string")
    return value


def _payload_dict(payload: dict[str, Any], key: str) -> dict[str, Any]:
    value = payload.get(key, {})
    if not isinstance(value, dict):
        raise ValueError(f"Outbox payload {key!r} must be an object")
    return value


__all__ = [
    "CrossChannelLock",
    "DispatchReport",
    "LockOutcome",
    "OutboxDispatcher",
]

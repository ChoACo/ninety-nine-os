"""Layer-4 sale locking and fail-closed transactional outbox dispatch."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any

from nnos.channels.band.planner import next_weekdays
from nnos.channels.band.staging_media import BandStagingMedia, cleanup_staging_for_paths
from nnos.channels.base import (
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig
from nnos.domain.entities import (
    KST,
    ChannelListing,
    CrossChannelLockResult,
    OutboxJob,
    SoldTransitionCommand,
    kst_now,
)
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    MediaRole,
    OutboxJobType,
    SkuState,
    StorageTier,
)
from nnos.domain.media_order import effective_media
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.errors import InventoryAlreadyLockedError
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.transports.sleep_guard import SleepGuard

logger = logging.getLogger(__name__)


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
    deferred: tuple[str, ...] = ()
    failed: tuple[str, ...] = ()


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
        storage: StorageConfig | None = None,
    ) -> None:
        self._uow = unit_of_work
        self._outbox = outbox_repo
        self._registry = channel_registry
        self._sleep_guard = sleep_guard
        self._clock = clock
        self._storage = storage
        self._listings = ListingRepository(unit_of_work.db)
        self._skus = SkuRepository(unit_of_work.db)
        self._rotations = BandRotationRepository(unit_of_work.db)

    def drain(
        self,
        max_jobs: int = 50,
        *,
        worker_id: str = "evening-daemon",
        job_types: Sequence[OutboxJobType] | None = None,
        job_id: str | None = None,
    ) -> DispatchReport:
        """Claim and dispatch jobs in priority order, isolating ambiguity immediately."""
        if max_jobs < 0:
            raise ValueError("max_jobs must be >= 0")
        claimed_ids: list[str] = []
        completed_ids: list[str] = []
        quarantined_ids: list[str] = []
        deferred_ids: list[str] = []
        failed_ids: list[str] = []
        for _ in range(max_jobs):
            now = self._now_iso()
            job = self._outbox.claim_next(
                worker_id=worker_id,
                now=now,
                job_types=job_types,
                job_id=job_id,
            )
            if job is None:
                break
            claimed_ids.append(job.job_id)
            try:
                with self._sleep_guard.critical_section(
                    f"outbox:{job.job_type.value}:{job.job_id}"
                ):
                    outcome = self._execute(job, now=now)
                if (
                    job.channel_code == ChannelCode.BAND
                    and isinstance(outcome, PublishOutcome)
                    and bool(outcome.channel_payload.get("capacity_full"))
                ):
                    dispatch_time = datetime.fromisoformat(now)
                    next_weekday = next_weekdays(dispatch_time.date() + timedelta(days=1), 1)[0]
                    scheduled = datetime.combine(next_weekday, time(hour=10), tzinfo=KST)
                    self._outbox.defer_job(
                        job.job_id,
                        scheduled_for_kst=scheduled.isoformat(timespec="seconds"),
                        available_at=(scheduled - timedelta(minutes=10)).isoformat(
                            timespec="seconds"
                        ),
                        worker_id=worker_id,
                        now=self._now_iso(),
                    )
                    deferred_ids.append(job.job_id)
                    continue
                if not _is_verified_success(outcome):
                    if job.job_type == OutboxJobType.PUBLISH:
                        self._outbox.fail_job(
                            job.job_id,
                            error=(
                                outcome.error_detail
                                or "마켓 등록 완료와 상품번호를 확인하지 못했습니다."
                            ),
                            worker_id=worker_id,
                            retryable=True,
                            now=self._now_iso(),
                        )
                        failed_ids.append(job.job_id)
                        continue
                    detail = _outcome_error(outcome)
                    self._quarantine(job, worker_id, detail)
                    quarantined_ids.append(job.job_id)
                    continue
                self._outbox.complete_job(
                    job.job_id, worker_id=worker_id, now=self._now_iso()
                )
                completed_ids.append(job.job_id)
            except Exception as exc:
                detail = f"{type(exc).__name__}: {exc}"
                if job.job_type == OutboxJobType.PUBLISH:
                    # Publish errors are shown in the workspace and are safe to
                    # supersede/retry there; exception quarantine is reserved for
                    # sale-lock sibling delists.
                    self._outbox.fail_job(
                        job.job_id,
                        error=detail,
                        worker_id=worker_id,
                        retryable=True,
                        now=self._now_iso(),
                    )
                    failed_ids.append(job.job_id)
                else:
                    self._quarantine(job, worker_id, detail)
                    quarantined_ids.append(job.job_id)
        return DispatchReport(
            claimed=tuple(claimed_ids),
            completed=tuple(completed_ids),
            quarantined=tuple(quarantined_ids),
            deferred=tuple(deferred_ids),
            failed=tuple(failed_ids),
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
            staging: BandStagingMedia | None = None
            if job.channel_code == ChannelCode.BAND and len(paths) < 3 and self._storage:
                bunjang_account, pid = self._bunjang_photo_source(sku.sku_id, sku.attributes)
                if pid:
                    source = self._registry.get(ChannelCode.BUNJANG, bunjang_account)
                    staging = BandStagingMedia(self._storage, source.transport)
                    _staging_dir, downloaded = staging.stage(sku_id=sku.sku_id, pid=pid)
                    paths = (*paths, *downloaded[: max(0, 10 - len(paths))])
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
                extra_payload=self._publish_extra_payload(job),
            )
            try:
                publish_result = adapter.publish(request)
            except Exception as exc:
                if job.channel_code != ChannelCode.BUNJANG:
                    raise
                # BunjangAdapter owns the submit boundary and returns a
                # reconcile outcome for uncertain post-click results. An
                # exception escaping publish() therefore happened before a
                # result/submission was reported and is safe to retry.
                return PublishOutcome(
                    succeeded=False,
                    verified=False,
                    listing_status=ListingStatus.DRAFT,
                    error_detail=(
                        "번개장터 제출 전 단계에서 어댑터 오류가 발생했습니다: "
                        f"{type(exc).__name__}: {exc}"
                    ),
                    channel_payload={
                        "channel": ChannelCode.BUNJANG.value,
                        "submitted": False,
                    },
                )
            if _is_verified_success(publish_result):
                self._record_publish_success(job, request, publish_result, now=now)
                if staging is not None:
                    try:
                        cleanup_staging_for_paths(staging, tuple(Path(path) for path in paths))
                    except Exception:
                        # A verified reservation is durable; cleanup failure leaves
                        # the hidden directory available for manual inspection.
                        logger.warning(
                            "Verified BAND reservation left staging media for SKU %s",
                            job.sku_id,
                            exc_info=True,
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
        media = [
            item
            for item in self._skus.list_media(sku_id)
            if item.storage_tier == StorageTier.HOT_SSD
            and item.media_role != MediaRole.STUDIO_VTON
        ]
        return tuple(
            Path(item.original_path)
            for item in effective_media(media)
            if Path(item.original_path).is_file()
        )

    def _bunjang_photo_source(
        self, sku_id: str, attributes: dict[str, Any]
    ) -> tuple[str, str | None]:
        pid = str(attributes.get("bunjang_pid") or "").strip()
        account_id = str(attributes.get("bunjang_account_id") or "default").strip() or "default"
        with self._uow.db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT account_id, remote_listing_id
                FROM channel_listings
                WHERE sku_id = ? AND channel_code = ?
                  AND remote_listing_id IS NOT NULL AND remote_listing_id != ''
                ORDER BY updated_at DESC;
                """,
                (sku_id, ChannelCode.BUNJANG.value),
            ).fetchall()
        for row in rows:
            remote_id = str(row["remote_listing_id"] or "").strip()
            if remote_id.isdigit():
                return str(row["account_id"] or account_id), remote_id or pid
        return account_id, pid if pid.isdigit() else None

    @staticmethod
    def _publish_extra_payload(job: OutboxJob) -> dict[str, Any]:
        extra = _payload_dict(job.payload, "extra_payload")
        # PUBLISH outbox jobs are explicit production submissions. Fruits uses
        # preview mode only when a caller deliberately sets dry_run=True.
        if job.channel_code == ChannelCode.FRUITS:
            extra.setdefault("dry_run", False)
        return extra

    def _record_publish_success(
        self,
        job: OutboxJob,
        request: PublishRequest,
        outcome: PublishOutcome,
        *,
        now: str,
    ) -> None:
        """Atomically persist the real remote identity and SKU publish lifecycle."""
        with self._uow.db.write_transaction():
            self._uow.upsert_channel_listing(
                sku_id=job.sku_id,
                channel_code=job.channel_code,
                account_id=job.account_id,
                listing_id=job.listing_id,
                listed_price_krw=request.price_krw,
                listing_status=outcome.listing_status,
                remote_listing_id=outcome.remote_listing_id,
                remote_url=outcome.remote_url,
                channel_payload=outcome.channel_payload,
                now=outcome.published_at or now,
            )
            current = self._skus.get_sku(job.sku_id)
            if current is None:
                raise ValueError(f"Published SKU disappeared: {job.sku_id}")
            target_state = (
                SkuState.ROTATING
                if job.channel_code == ChannelCode.BAND
                or current.state == SkuState.ROTATING
                else SkuState.LISTED
            )
            if current.state != target_state:
                self._uow.transition_sku_state(
                    job.sku_id,
                    target_state,
                    event_type=(
                        "SKU_BAND_RESERVED"
                        if target_state == SkuState.ROTATING
                        else "SKU_LISTED"
                    ),
                    actor=f"outbox_publish:{job.channel_code.value}",
                    payload={
                        "listing_id": job.listing_id,
                        "remote_listing_id": outcome.remote_listing_id,
                        "remote_url": outcome.remote_url,
                        "listing_status": outcome.listing_status.value,
                    },
                )
            if job.channel_code == ChannelCode.BAND:
                self._record_band_reservation(job, request, outcome, now=now)

    def _record_band_reservation(
        self,
        job: OutboxJob,
        request: PublishRequest,
        outcome: PublishOutcome,
        *,
        now: str,
    ) -> None:
        scheduled_raw = _payload_str_or_none(job.payload, "scheduled_for_kst")
        if not scheduled_raw:
            raise ValueError("Verified BAND reservation has no scheduled_for_kst")
        scheduled = datetime.fromisoformat(scheduled_raw)
        if scheduled.tzinfo is None:
            raise ValueError("BAND scheduled_for_kst must include a timezone")
        scheduled = scheduled.astimezone(KST)
        expires_at = (scheduled + timedelta(days=14)).isoformat()
        body_text = str(
            outcome.channel_payload.get("body_text")
            or job.payload.get("body")
            or ""
        )
        current = self._rotations.get_rotation(job.sku_id)
        next_slot = "slot2" if job.account_id == "default" else "default"
        if current is None:
            self._rotations.create_rotation(
                job.sku_id,
                rotation_status=BandRotationStatus.SCHEDULED,
                next_account_slot=next_slot,
                exposure_count=1,
                first_posted_at=scheduled.isoformat(),
                last_posted_at=scheduled.isoformat(),
                cooldown_until_kst=(scheduled + timedelta(days=14)).isoformat(),
                expires_at_kst=expires_at,
                band_body_text=body_text,
            )
            return
        changes: dict[str, object] = {
            "rotation_status": BandRotationStatus.SCHEDULED,
            "next_account_slot": next_slot,
            "band_body_text": body_text or current.band_body_text,
            "expires_at_kst": current.expires_at_kst or expires_at,
            "first_posted_at": current.first_posted_at or scheduled.isoformat(),
        }
        if current.rotation_status != BandRotationStatus.SCHEDULED:
            changes.update(
                exposure_count=current.exposure_count + 1,
                last_posted_at=scheduled.isoformat(),
                cooldown_until_kst=(scheduled + timedelta(days=14)).isoformat(),
            )
        self._rotations.update_rotation(job.sku_id, now=now, **changes)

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
            or (
                outcome.listing_status in {ListingStatus.ACTIVE, ListingStatus.RESERVED}
                and bool(outcome.remote_listing_id and outcome.remote_listing_id.strip())
            )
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

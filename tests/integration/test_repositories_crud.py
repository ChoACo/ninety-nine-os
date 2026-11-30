from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from nnos.domain.entities import kst_now
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobStatus,
    OutboxJobType,
    SchedulerTaskStatus,
    ShotType,
    SkuState,
)
from nnos.ledger import (
    BandRotationRepository,
    CheckpointRepository,
    DuplicateContentUidError,
    DuplicateMediaError,
    InvalidListingTransitionError,
    LedgerDatabase,
    ListingRepository,
    OptimisticLockError,
    OutboxRepository,
    SkuRepository,
)


def _new_sku(repo: SkuRepository, suffix: str) -> str:
    sku = repo.create_sku(
        sku_code=f"NN-REPO-{suffix}",
        content_uid=f"uid_repo_{suffix}",
        brand="데상트",
        size="XL",
        category="자켓",
        sourcing_cost_krw=4_000,
        base_list_price_krw=29_000,
        band_list_price_krw=10_000,
    )
    return sku.sku_id


def test_sku_repository_crud_optimistic_lock_and_media(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "sku_repo.sqlite3") as db:
        repo = SkuRepository(db)
        sku = repo.create_sku(
            sku_code="NN-REPO-0001",
            content_uid="uid_repo_0001",
            brand="데상트",
            size="XL",
            category="자켓",
            gender_target=GenderTarget.MEN,
            sourcing_cost_krw=4_000,
            base_list_price_krw=29_000,
            band_list_price_krw=10_000,
            measurements={"가슴": 55, "총장": 70},
            attributes={"색상": "블랙"},
        )

        assert sku.state == SkuState.SOURCED
        assert sku.lock_version == 1
        assert sku.measurements == {"가슴": 55, "총장": 70}
        assert repo.get_sku(sku.sku_id) == sku
        assert repo.get_by_sku_code("NN-REPO-0001") == sku
        assert repo.get_by_content_uid("uid_repo_0001") == sku
        assert repo.content_uid_exists("uid_repo_0001")
        assert not repo.content_uid_exists("uid_missing")

        with pytest.raises(DuplicateContentUidError):
            repo.create_sku(
                sku_code="NN-REPO-0001B",
                content_uid="uid_repo_0001",
            )

        updated = repo.update_sku(
            sku.sku_id,
            expected_lock_version=1,
            title="데상트 바람막이 XL",
            brand="나이키",
            state=SkuState.PHOTOGRAPHED,
        )
        assert updated.lock_version == 2
        assert updated.title == "데상트 바람막이 XL"
        assert updated.brand == "나이키"
        assert updated.state == SkuState.PHOTOGRAPHED

        with pytest.raises(OptimisticLockError):
            repo.update_sku(
                sku.sku_id,
                expected_lock_version=1,
                title="stale writer",
            )

        assert [item.sku_id for item in repo.list_by_state(SkuState.PHOTOGRAPHED)] == [
            sku.sku_id
        ]
        assert [item.sku_id for item in repo.list_by_brand("나이키")] == [sku.sku_id]
        assert repo.list_by_brand("데상트") == []

        media = repo.add_media(
            sku_id=sku.sku_id,
            original_path="C:/photos/front.jpg",
            original_sha256="a" * 64,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.ORIGINAL,
            is_primary=True,
            sort_order=0,
        )
        assert media.is_primary
        assert media.created_at
        assert repo.get_media(media.media_id) == media

        second = repo.add_media(
            sku_id=sku.sku_id,
            original_path="C:/photos/back.jpg",
            original_sha256="b" * 64,
            shot_type=ShotType.BACK,
            sort_order=1,
        )
        with pytest.raises(DuplicateMediaError):
            repo.add_media(
                sku_id=sku.sku_id,
                original_path="C:/photos/back-copy.jpg",
                original_sha256="b" * 64,
                shot_type=ShotType.BACK,
            )

        promoted = repo.update_media(second.media_id, is_primary=True)
        assert promoted.is_primary
        ordered = repo.list_media(sku.sku_id)
        assert [item.media_id for item in ordered] == [second.media_id, media.media_id]
        assert repo.list_media(sku.sku_id)[1].is_primary is False

        assert repo.delete_media(media.media_id)
        assert repo.delete_media(second.media_id)
        assert repo.delete_sku(sku.sku_id)
        assert repo.get_sku(sku.sku_id) is None


def test_listing_repository_crud_active_lookup_and_guarded_transitions(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "listing_repo.sqlite3") as db:
        sku_repo = SkuRepository(db)
        listing_repo = ListingRepository(db)
        sku_id = _new_sku(sku_repo, "0101")

        listing = listing_repo.create_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            listed_price_krw=29_000,
            listing_status=ListingStatus.DRAFT,
            remote_listing_id="bj_draft_0101",
            channel_payload={"template": "bunjang-v2"},
        )
        assert listing.listing_status == ListingStatus.DRAFT
        assert listing.channel_payload == {"template": "bunjang-v2"}
        assert listing_repo.list_active_for_sku(sku_id) == []

        active = listing_repo.transition_listing(
            listing.listing_id,
            ListingStatus.ACTIVE,
            expected_from=ListingStatus.DRAFT,
        )
        assert active.listing_status == ListingStatus.ACTIVE
        assert active.published_at is not None
        assert [item.listing_id for item in listing_repo.list_active_for_sku(sku_id)] == [
            listing.listing_id
        ]

        sync_targets = listing_repo.list_sync_targets(
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
        )
        assert [item.listing_id for item in sync_targets] == [listing.listing_id]

        priced = listing_repo.update_listing(
            listing.listing_id,
            listed_price_krw=27_000,
            channel_payload={"template": "bunjang-v2", "revision": 2},
        )
        assert priced.listed_price_krw == 27_000
        assert priced.channel_payload["revision"] == 2

        queued = listing_repo.transition_listing(
            listing.listing_id,
            ListingStatus.DELIST_QUEUED,
            expected_from=ListingStatus.ACTIVE,
        )
        assert queued.listing_status == ListingStatus.DELIST_QUEUED

        delisted = listing_repo.transition_listing(
            listing.listing_id,
            ListingStatus.DELISTED,
        )
        assert delisted.listing_status == ListingStatus.DELISTED
        assert delisted.delisted_at is not None

        with pytest.raises(InvalidListingTransitionError):
            listing_repo.transition_listing(
                listing.listing_id,
                ListingStatus.SOLD_HERE,
                expected_from=ListingStatus.DELISTED,
            )
        with pytest.raises(InvalidListingTransitionError):
            listing_repo.transition_listing(
                listing.listing_id,
                ListingStatus.ACTIVE,
                expected_from=ListingStatus.ACTIVE,
            )

        assert listing_repo.delete_listing(listing.listing_id)
        assert listing_repo.get_listing(listing.listing_id) is None


def test_band_rotation_candidates_expiry_and_highest_bid(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "band_rotation_repo.sqlite3") as db:
        sku_repo = SkuRepository(db)
        rotation_repo = BandRotationRepository(db)
        now = kst_now()
        now_iso = now.isoformat(timespec="milliseconds")

        sku_a = _new_sku(sku_repo, "0201")
        sku_b = _new_sku(sku_repo, "0202")
        sku_c = _new_sku(sku_repo, "0203")

        rotation_repo.create_rotation(
            sku_a,
            exposure_count=2,
            last_posted_at=(now - timedelta(days=1)).isoformat(timespec="milliseconds"),
            first_posted_at=(now - timedelta(days=10)).isoformat(timespec="milliseconds"),
        )
        rotation_repo.create_rotation(sku_b, exposure_count=0, last_posted_at=None)
        rotation_repo.create_rotation(
            sku_c,
            exposure_count=0,
            last_posted_at=(now - timedelta(days=3)).isoformat(timespec="milliseconds"),
            expires_at_kst=(now + timedelta(days=1)).isoformat(timespec="milliseconds"),
        )

        candidates = rotation_repo.list_rotation_candidates(now=now_iso)
        assert [item.sku_id for item in candidates] == [sku_b, sku_c, sku_a]

        rotation_repo.update_rotation(
            sku_c,
            expires_at_kst=(now - timedelta(seconds=1)).isoformat(timespec="milliseconds"),
        )
        assert [item.sku_id for item in rotation_repo.list_rotation_candidates(now=now_iso)] == [
            sku_b,
            sku_a,
        ]
        expiry_targets = rotation_repo.list_expiry_targets(now=now_iso)
        assert [item.sku_id for item in expiry_targets] == [sku_c]
        assert expiry_targets[0].rotation_status == BandRotationStatus.ELIGIBLE

        first_bid = rotation_repo.record_highest_bid(
            sku_a,
            highest_bid_krw=12_000,
            winning_bidder_name="첫입찰",
            winning_comment_text="1.2 참여",
            winning_post_url="https://band.us/post/a",
        )
        assert first_bid.highest_bid_krw == 12_000
        assert first_bid.winning_bidder_name == "첫입찰"

        higher_bid = rotation_repo.record_highest_bid(
            sku_a,
            highest_bid_krw=15_000,
            winning_bidder_name="최고입찰",
            winning_comment_text="1.5 참여",
        )
        assert higher_bid.highest_bid_krw == 15_000
        assert higher_bid.winning_bidder_name == "최고입찰"

        lower_bid = rotation_repo.record_highest_bid(
            sku_a,
            highest_bid_krw=14_000,
            winning_bidder_name="낮은입찰",
        )
        assert lower_bid.highest_bid_krw == 15_000
        assert lower_bid.winning_bidder_name == "최고입찰"

        scheduled = rotation_repo.update_rotation(
            sku_b,
            rotation_status=BandRotationStatus.SCHEDULED,
            next_account_slot="slot2",
            exposure_count=1,
        )
        assert scheduled.rotation_status == BandRotationStatus.SCHEDULED
        assert scheduled.next_account_slot == "slot2"
        assert scheduled.exposure_count == 1

        assert rotation_repo.delete_rotation(sku_a)
        assert rotation_repo.get_rotation(sku_a) is None


def test_outbox_repository_enqueue_claim_complete_fail_and_requeue(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "outbox_crud.sqlite3") as db:
        sku_repo = SkuRepository(db)
        outbox = OutboxRepository(db)
        sku_id = _new_sku(sku_repo, "0301")

        publish, created = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:bunjang",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=100,
            payload={"title": "데상트 자켓"},
        )
        assert created
        assert publish.status == OutboxJobStatus.PENDING

        duplicate, created_again = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:bunjang",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=100,
            payload={"title": "중복 요청"},
        )
        assert created_again is False
        assert duplicate.job_id == publish.job_id
        assert duplicate.payload == {"title": "데상트 자켓"}
        assert len(outbox.list_jobs()) == 1

        delist, _ = outbox.enqueue(
            idempotency_key=f"delist:{sku_id}:bunjang",
            job_type=OutboxJobType.DELIST,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=10,
        )
        claimed = outbox.claim_next(worker_id="worker-1", lease_seconds=60)
        assert claimed is not None
        assert claimed.job_id == delist.job_id
        assert claimed.status == OutboxJobStatus.IN_FLIGHT
        assert claimed.attempt_count == 1
        assert claimed.lease_expires_at is not None

        done = outbox.complete_job(claimed.job_id, worker_id="worker-1")
        assert done.status == OutboxJobStatus.DONE
        assert done.lease_expires_at is None
        assert done.locked_by is None

        claimed_publish = outbox.claim_next(worker_id="worker-2", lease_seconds=60)
        assert claimed_publish is not None
        assert claimed_publish.job_id == publish.job_id
        dead = outbox.fail_job(
            claimed_publish.job_id,
            error="remote DOM mismatch",
            worker_id="worker-2",
            force_dead=True,
        )
        assert dead.status == OutboxJobStatus.DEAD
        assert dead.last_error == "remote DOM mismatch"

        reconcile_job, _ = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:fruits",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.FRUITS,
            priority=100,
        )
        reconcile_claim = outbox.claim_next(worker_id="worker-3", lease_seconds=60)
        assert reconcile_claim is not None
        assert reconcile_claim.job_id == reconcile_job.job_id
        reconcile = outbox.fail_job(
            reconcile_claim.job_id,
            error="timeout after click",
            worker_id="worker-3",
        )
        assert reconcile.status == OutboxJobStatus.RECONCILE_REQUIRED
        assert outbox.claim_next(worker_id="worker-4") is None

        requeued = outbox.requeue_for_reconcile(reconcile.job_id)
        assert requeued.status == OutboxJobStatus.PENDING
        assert requeued.attempt_count == 0
        reclaimed = outbox.claim_next(worker_id="worker-4", lease_seconds=60)
        assert reclaimed is not None
        assert reclaimed.job_id == reconcile.job_id

        assert outbox.delete_job(reclaimed.job_id)
        assert outbox.get_job(reclaimed.job_id) is None


def test_checkpoint_repository_wake_catch_up_lifecycle(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "checkpoint_repo.sqlite3") as db:
        checkpoints = CheckpointRepository(db)
        now = kst_now()

        started = checkpoints.start_task(
            "band_rotation",
            planned_for_date="2026-12-01",
            wake_epoch_id="wake-20261201-1700",
            detail={"phase": "scan_sales"},
            now=now.isoformat(timespec="milliseconds"),
        )
        assert started.status == SchedulerTaskStatus.RUNNING
        assert started.last_planned_for_date == "2026-12-01"
        assert started.last_started_at is not None
        assert started.last_wake_epoch_id == "wake-20261201-1700"
        assert started.detail == {"phase": "scan_sales"}

        succeeded = checkpoints.complete_task(
            "band_rotation",
            detail={"phase": "done", "scanned": 12},
        )
        assert succeeded.status == SchedulerTaskStatus.SUCCEEDED
        assert succeeded.last_succeeded_at is not None
        assert succeeded.detail["scanned"] == 12

        restarted = checkpoints.start_task("band_rotation", planned_for_date="2026-12-02")
        assert restarted.status == SchedulerTaskStatus.RUNNING
        assert restarted.last_succeeded_at == succeeded.last_succeeded_at
        assert restarted.last_planned_for_date == "2026-12-02"

        interrupted = checkpoints.interrupt_task(
            "band_rotation",
            detail={"reason": "windows_sleep"},
        )
        assert interrupted.status == SchedulerTaskStatus.INTERRUPTED_BY_SLEEP
        assert interrupted.detail == {"reason": "windows_sleep"}

        failed = checkpoints.fail_task("band_rotation", detail={"reason": "dom_error"})
        assert failed.status == SchedulerTaskStatus.FAILED

        checkpoints.upsert_checkpoint(
            "media_archive",
            status=SchedulerTaskStatus.IDLE,
            last_planned_for_date="2026-12-01",
            detail={"queued": 0},
        )
        assert [item.task_key for item in checkpoints.list_checkpoints()] == [
            "band_rotation",
            "media_archive",
        ]
        updated = checkpoints.update_checkpoint(
            "media_archive",
            status=SchedulerTaskStatus.SUCCEEDED,
            detail={"archived": 3},
        )
        assert updated.status == SchedulerTaskStatus.SUCCEEDED
        assert updated.detail == {"archived": 3}

        assert checkpoints.delete_checkpoint("media_archive")
        assert checkpoints.get_checkpoint("media_archive") is None

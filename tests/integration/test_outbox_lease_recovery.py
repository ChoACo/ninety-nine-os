from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from nnos.domain.entities import kst_now
from nnos.domain.enums import (
    ChannelCode,
    OutboxJobStatus,
    OutboxJobType,
)
from nnos.ledger import (
    LedgerDatabase,
    OutboxJobStateError,
    OutboxRepository,
    SkuRepository,
)


def _prepare_sku(db: LedgerDatabase, suffix: str) -> str:
    repo = SkuRepository(db)
    return repo.create_sku(
        sku_code=f"NN-LEASE-{suffix}",
        content_uid=f"uid_lease_{suffix}",
        brand="데상트",
        base_list_price_krw=29_000,
    ).sku_id


def test_duplicate_idempotency_key_returns_original_job(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "duplicate_key.sqlite3") as db:
        outbox = OutboxRepository(db)
        sku_id = _prepare_sku(db, "1001")

        first, created = outbox.enqueue(
            idempotency_key=f"delist:{sku_id}:listing-1",
            job_type=OutboxJobType.DELIST,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=10,
            payload={"reason": "SOLD_ON_BAND"},
        )
        second, created_again = outbox.enqueue(
            idempotency_key=f"delist:{sku_id}:listing-1",
            job_type=OutboxJobType.DELIST,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=10,
            payload={"reason": "DUPLICATE_CLICK"},
        )

        assert created is True
        assert created_again is False
        assert second.job_id == first.job_id
        assert second.payload == {"reason": "SOLD_ON_BAND"}
        assert len(outbox.list_jobs()) == 1
        assert outbox.get_by_idempotency_key(first.idempotency_key) == first


def test_claim_order_is_delist_then_price_then_publish(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "priority_claim.sqlite3") as db:
        outbox = OutboxRepository(db)
        sku_id = _prepare_sku(db, "2002")

        publish, _ = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:band",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.BAND,
            priority=100,
        )
        update_price, _ = outbox.enqueue(
            idempotency_key=f"update_price:{sku_id}:band",
            job_type=OutboxJobType.UPDATE_PRICE,
            sku_id=sku_id,
            channel_code=ChannelCode.BAND,
            priority=50,
        )
        delist, _ = outbox.enqueue(
            idempotency_key=f"delist:{sku_id}:band",
            job_type=OutboxJobType.DELIST,
            sku_id=sku_id,
            channel_code=ChannelCode.BAND,
            priority=10,
        )

        claimed_ids: list[str] = []
        for worker in ("worker-1", "worker-2", "worker-3"):
            claimed = outbox.claim_next(worker_id=worker, lease_seconds=60)
            assert claimed is not None
            claimed_ids.append(claimed.job_id)
            outbox.complete_job(claimed.job_id, worker_id=worker)

        assert claimed_ids == [delist.job_id, update_price.job_id, publish.job_id]
        assert outbox.claim_next(worker_id="worker-4") is None


def test_expired_in_flight_lease_is_quarantined_after_sleep_resume(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "lease_recovery.sqlite3") as db:
        outbox = OutboxRepository(db)
        sku_id = _prepare_sku(db, "3003")

        interrupted, _ = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:bunjang",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            priority=100,
        )
        active, _ = outbox.enqueue(
            idempotency_key=f"delist:{sku_id}:fruits",
            job_type=OutboxJobType.DELIST,
            sku_id=sku_id,
            channel_code=ChannelCode.FRUITS,
            priority=10,
        )
        t0 = kst_now()

        claimed_interrupted = outbox.claim_next(
            worker_id="sleeping-worker",
            now=t0.isoformat(timespec="milliseconds"),
            lease_seconds=30,
        )
        assert claimed_interrupted is not None
        assert claimed_interrupted.job_id == active.job_id  # DELIST wins priority.

        claimed_publish = outbox.claim_next(
            worker_id="sleeping-worker",
            now=t0.isoformat(timespec="milliseconds"),
            lease_seconds=3_600,
        )
        assert claimed_publish is not None
        assert claimed_publish.job_id == interrupted.job_id

        # Wake up 5 minutes later: only the 30s lease is expired.
        wake_at = t0 + timedelta(minutes=5)
        reclaimed = outbox.reclaim_expired_leases(
            now=wake_at.isoformat(timespec="milliseconds")
        )
        assert [job.job_id for job in reclaimed] == [active.job_id]
        assert reclaimed[0].status == OutboxJobStatus.RECONCILE_REQUIRED
        assert reclaimed[0].locked_by is None
        assert reclaimed[0].lease_expires_at is None
        assert "LEASE_EXPIRED" in reclaimed[0].last_error

        survive = outbox.get_job(interrupted.job_id)
        assert survive is not None
        assert survive.status == OutboxJobStatus.IN_FLIGHT
        assert survive.locked_by == "sleeping-worker"

        with pytest.raises(OutboxJobStateError):
            outbox.complete_job(active.job_id, worker_id="sleeping-worker")

        # A quarantined job requires explicit reconciliation, never silent retry.
        assert outbox.claim_next(worker_id="fresh-worker", now=wake_at.isoformat()) is None
        requeued = outbox.requeue_for_reconcile(active.job_id, now=wake_at.isoformat())
        assert requeued.status == OutboxJobStatus.PENDING
        reclaimable = outbox.claim_next(
            worker_id="fresh-worker",
            now=wake_at.isoformat(timespec="milliseconds"),
            lease_seconds=60,
        )
        assert reclaimable is not None
        assert reclaimable.job_id == active.job_id


def test_lease_expiry_boundary_is_strictly_less_than_now(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "lease_boundary.sqlite3") as db:
        outbox = OutboxRepository(db)
        sku_id = _prepare_sku(db, "4004")

        job, _ = outbox.enqueue(
            idempotency_key=f"update_price:{sku_id}:band",
            job_type=OutboxJobType.UPDATE_PRICE,
            sku_id=sku_id,
            channel_code=ChannelCode.BAND,
            priority=50,
        )
        t0 = kst_now()
        t0_iso = t0.isoformat(timespec="milliseconds")
        claimed = outbox.claim_next(worker_id="worker", now=t0_iso, lease_seconds=60)
        assert claimed is not None
        assert claimed.job_id == job.job_id

        exact_expiry = (t0 + timedelta(seconds=60)).isoformat(timespec="milliseconds")
        assert outbox.reclaim_expired_leases(now=exact_expiry) == []

        just_after = (t0 + timedelta(seconds=60, milliseconds=1)).isoformat(
            timespec="milliseconds"
        )
        reclaimed = outbox.reclaim_expired_leases(now=just_after)
        assert [item.job_id for item in reclaimed] == [job.job_id]
        assert reclaimed[0].status == OutboxJobStatus.RECONCILE_REQUIRED


def test_interrupted_publish_lease_is_retryable_not_quarantined(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "publish_lease_recovery.sqlite3") as db:
        outbox = OutboxRepository(db)
        sku_id = _prepare_sku(db, "4005")
        job, _ = outbox.enqueue(
            idempotency_key=f"publish:{sku_id}:bunjang",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
        )
        started = kst_now()
        claimed = outbox.claim_next(
            worker_id="interrupted-publisher",
            now=started.isoformat(timespec="milliseconds"),
            lease_seconds=30,
        )
        assert claimed is not None and claimed.job_id == job.job_id

        recovered = outbox.reclaim_expired_leases(
            now=(started + timedelta(seconds=31)).isoformat(timespec="milliseconds")
        )

        assert len(recovered) == 1
        assert recovered[0].status == OutboxJobStatus.FAILED
        assert "LEASE_EXPIRED" in recovered[0].last_error

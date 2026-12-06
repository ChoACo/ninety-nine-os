from __future__ import annotations

from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from nnos.channels.band.planner import next_weekdays
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import ChannelRegistry
from nnos.domain.entities import KST, ChannelListing, Sku
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    OutboxJobStatus,
    OutboxJobType,
    SchedulerTaskStatus,
    SkuState,
)
from nnos.ledger import (
    BandRotationRepository,
    CheckpointRepository,
    LedgerDatabase,
    LedgerUnitOfWork,
    OutboxRepository,
)
from nnos.orchestrator import (
    CrossChannelLock,
    OutboxDispatcher,
    WakeCatchUpScheduler,
)
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.sleep_guard import NoOpPowerApi, PowerEvent, SleepGuard


class MockTransport:
    kind = TransportKind.WEB_CDP
    transport_id = "runbook-transport"

    def check_transport(self) -> TransportHealth:
        return TransportHealth(self.kind, self.transport_id, True, True)

    def acquire_session(self, purpose: str = "session", **_kwargs: Any) -> Any:
        return nullcontext()

    def heal_after_sleep(self) -> TransportHealth:
        return self.check_transport()

    def capture_forensics(self, label: str) -> Any:
        return None

    def close(self) -> None:
        return None


class MockAdapter(ChannelAdapter[MockTransport]):
    def __init__(
        self,
        channel: ChannelCode,
        events: list[tuple[str, str]],
        *,
        account_id: str = "default",
        sold_signals: tuple[SoldSignal, ...] = (),
    ) -> None:
        super().__init__(
            channel_code=channel,
            account_id=account_id,
            transport=MockTransport(),
        )
        self.events = events
        self.sold_signals = sold_signals
        self.published_sku_ids: list[str] = []
        self.sync_sold_calls = 0

    def publish(self, request: PublishRequest) -> PublishOutcome:
        self.events.append(("publish", request.sku.sku_id))
        self.published_sku_ids.append(request.sku.sku_id)
        return PublishOutcome.verified_reserved(
            remote_listing_id=f"reserved-{request.sku.sku_id}",
            remote_url=f"https://mock.invalid/{request.sku.sku_id}",
            published_at=WAKE_NOW.isoformat(),
        )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        self.events.append(("markdown", listing.sku_id))
        return MutationOutcome.verified_ok(
            remote_listing_id=listing.remote_listing_id,
            updated_price_krw=new_price_krw,
        )

    def sync_sold(
        self, active_listings: Sequence[ChannelListing] = ()
    ) -> tuple[SoldSignal, ...]:
        self.sync_sold_calls += 1
        self.events.append(("sync_sold", self.channel_code.value))
        available_remote_ids = {
            listing.remote_listing_id for listing in active_listings if listing.remote_listing_id
        }
        return tuple(
            signal
            for signal in self.sold_signals
            if signal.remote_listing_id in available_remote_ids
        )

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        self.events.append(("delist", listing.sku_id))
        return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)

    def health_check(self) -> TransportHealth:
        return self.transport.check_transport()


def _sku(
    uow: LedgerUnitOfWork,
    *,
    suffix: str,
    now: datetime,
    state: SkuState = SkuState.ROTATING,
    price: int = 30_000,
) -> Sku:
    sku = uow.register_sku(
        sku_code=f"NN-CATCHUP-{suffix}",
        content_uid=f"uid-catchup-{suffix}",
        title=f"Catch-up {suffix}",
        sourcing_cost_krw=5_000,
        base_list_price_krw=price,
        band_list_price_krw=10_000,
    )
    for next_state in (
        SkuState.PHOTOGRAPHED,
        SkuState.ANALYZED,
        SkuState.LISTED,
    ):
        uow.transition_sku_state(
            sku.sku_id,
            next_state,
            event_type=f"TEST_{next_state.value}",
            actor="test",
        )
    if state == SkuState.ROTATING:
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ROTATING,
            event_type="TEST_ROTATING",
            actor="test",
        )
    with uow.db.write_transaction() as conn:
        conn.execute(
            "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
            ((now - timedelta(days=12)).isoformat(), sku.sku_id),
        )
    return uow.get_sku(sku.sku_id)


def _listing(
    uow: LedgerUnitOfWork,
    sku: Sku,
    channel: ChannelCode,
    suffix: str,
) -> ChannelListing:
    return uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=channel,
        account_id="default",
        remote_listing_id=f"{channel.value}-{suffix}",
        listed_price_krw=(
            10_000 if channel == ChannelCode.BAND else sku.base_list_price_krw
        ),
        listing_status=ListingStatus.ACTIVE,
    )


@pytest.mark.parametrize(
    ("wake_now", "sleep_hours"),
    (
        (datetime(2026, 12, 2, 17, 5, tzinfo=KST), 18),
        (datetime(2026, 12, 3, 17, 5, tzinfo=KST), 42),
    ),
)
def test_wake_catchup_runs_steps_in_order_and_never_reserves_sold_sku(
    tmp_path: Path,
    wake_now: datetime,
    sleep_hours: int,
) -> None:
    global WAKE_NOW
    WAKE_NOW = wake_now
    events: list[tuple[str, str]] = []
    archive_calls: list[str] = []

    with LedgerDatabase(tmp_path / f"catchup-{sleep_hours}.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        outbox = OutboxRepository(db)
        checkpoints = CheckpointRepository(db)
        rotations = BandRotationRepository(db)

        sold_sku = _sku(uow, suffix=f"sold-{sleep_hours}", now=wake_now)
        sold_bunjang = _listing(uow, sold_sku, ChannelCode.BUNJANG, f"sold-{sleep_hours}")
        _listing(uow, sold_sku, ChannelCode.BAND, f"sold-{sleep_hours}")
        rotations.create_rotation(
            sold_sku.sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            first_posted_at=(wake_now - timedelta(days=3)).isoformat(),
            expires_at_kst=(wake_now + timedelta(days=10)).isoformat(),
        )
        sold_signal = SoldSignal(
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id=sold_bunjang.remote_listing_id or "",
            final_sold_price_krw=29_000,
            sku_id=sold_sku.sku_id,
            detected_at=wake_now.isoformat(),
            price_source="PLATFORM_ORDER",
        )

        expired_sku = _sku(uow, suffix=f"expired-{sleep_hours}", now=wake_now)
        expired_bunjang = _listing(
            uow, expired_sku, ChannelCode.BUNJANG, f"expired-{sleep_hours}"
        )
        expired_band = _listing(uow, expired_sku, ChannelCode.BAND, f"expired-{sleep_hours}")
        rotations.create_rotation(
            expired_sku.sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            first_posted_at=(wake_now - timedelta(days=14)).isoformat(),
            expires_at_kst=(wake_now - timedelta(seconds=1)).isoformat(),
        )

        markdown_sku = _sku(
            uow,
            suffix=f"markdown-{sleep_hours}",
            now=wake_now,
            state=SkuState.LISTED,
        )
        markdown_listing = _listing(
            uow, markdown_sku, ChannelCode.BUNJANG, f"markdown-{sleep_hours}"
        )
        floor_markdown_sku = _sku(
            uow,
            suffix=f"markdown-floor-{sleep_hours}",
            now=wake_now,
            state=SkuState.LISTED,
            price=16_000,
        )
        floor_markdown_listing = _listing(
            uow, floor_markdown_sku, ChannelCode.BUNJANG, f"markdown-floor-{sleep_hours}"
        )
        at_floor_sku = _sku(
            uow,
            suffix=f"markdown-at-floor-{sleep_hours}",
            now=wake_now,
            state=SkuState.LISTED,
            price=15_000,
        )
        at_floor_listing = _listing(
            uow, at_floor_sku, ChannelCode.BUNJANG, f"markdown-at-floor-{sleep_hours}"
        )
        with db.write_transaction() as conn:
            conn.executemany(
                "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
                (
                    ((wake_now - timedelta(days=12)).isoformat(), markdown_sku.sku_id),
                    ((wake_now - timedelta(days=3)).isoformat(), floor_markdown_sku.sku_id),
                    ((wake_now - timedelta(days=3)).isoformat(), at_floor_sku.sku_id),
                ),
            )

        candidate_sku = _sku(uow, suffix=f"reserve-{sleep_hours}", now=wake_now)
        rotations.create_rotation(
            candidate_sku.sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            first_posted_at=(wake_now - timedelta(days=1)).isoformat(),
            expires_at_kst=(wake_now + timedelta(days=30)).isoformat(),
            band_body_text="10,000원 예약 상품",
        )

        stale_publish = None
        if sleep_hours == 42:
            reserve_date = next_weekdays(wake_now.date() + timedelta(days=1), 1)[0]
            stale_publish, _ = outbox.enqueue(
                idempotency_key=(
                    f"publish:{candidate_sku.sku_id}:default:{reserve_date.isoformat()}"
                ),
                job_type=OutboxJobType.PUBLISH,
                sku_id=candidate_sku.sku_id,
                channel_code=ChannelCode.BAND,
                account_id="default",
                priority=100,
                payload={
                    "price_krw": candidate_sku.band_list_price_krw,
                    "scheduled_for_kst": datetime.combine(
                        reserve_date, datetime.min.time(), tzinfo=KST
                    ).replace(hour=10).isoformat(),
                },
                now=(wake_now - timedelta(hours=sleep_hours)).isoformat(),
            )
            claimed = outbox.claim_next(
                worker_id="interrupted-worker",
                now=(wake_now - timedelta(hours=sleep_hours)).isoformat(),
                lease_seconds=60,
                job_types=(OutboxJobType.PUBLISH,),
            )
            assert claimed is not None
            assert claimed.job_id == stale_publish.job_id

        registry = ChannelRegistry()
        bunjang = MockAdapter(
            ChannelCode.BUNJANG,
            events,
            sold_signals=(sold_signal,),
        )
        bunjang_slot2 = MockAdapter(
            ChannelCode.BUNJANG,
            events,
            account_id="slot2",
        )
        band = MockAdapter(ChannelCode.BAND, events)
        registry.register(bunjang)
        registry.register(bunjang_slot2)
        registry.register(band)
        dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            SleepGuard(power_api=NoOpPowerApi()),
            clock=lambda: wake_now,
        )
        def archive_hook() -> None:
            archive_calls.append("archive")

        sold_hook_calls: list[tuple[str, str]] = []
        scheduler = WakeCatchUpScheduler(
            uow,
            outbox,
            checkpoints,
            rotations,
            registry,
            CrossChannelLock(uow),
            dispatcher,
            clock=lambda: wake_now,
            archive_hook=archive_hook,
            sold_signal_hook=lambda signal, sku: sold_hook_calls.append(
                (signal.remote_listing_id, sku.sku_id)
            ),
            rotation_batch_size=5,
        )

        report = scheduler.run_catchup_cycle(
            PowerEvent.RESUMED_FROM_SLEEP,
            now_kst=wake_now,
        )

        assert report.succeeded
        assert report.completed_steps == WakeCatchUpScheduler.STEP_KEYS
        assert report.sold_signals == 1
        assert bunjang.sync_sold_calls == 1
        assert bunjang_slot2.sync_sold_calls == 0
        assert sold_hook_calls == [
            (sold_signal.remote_listing_id, sold_sku.sku_id)
        ]
        assert report.liquidated_skus == (expired_sku.sku_id,)
        assert report.planned_for_date == next_weekdays(
            wake_now.date() + timedelta(days=1), 1
        )[0]
        assert uow.get_sku(sold_sku.sku_id).state == SkuState.SOLD
        assert uow.get_sku(expired_sku.sku_id).state == SkuState.LIQUIDATED
        assert uow.get_sku(candidate_sku.sku_id).state == SkuState.ROTATING
        assert all(
            job.status == OutboxJobStatus.DONE
            for job in outbox.list_jobs(sku_id=expired_sku.sku_id)
        )
        for listing in (expired_bunjang, expired_band):
            assert (
                next(
                    item
                    for item in uow.list_channel_listings(expired_sku.sku_id)
                    if item.listing_id == listing.listing_id
                ).listing_status
                == ListingStatus.DELISTED
            )
        updated_markdown = next(
            item
            for item in uow.list_channel_listings(markdown_sku.sku_id)
            if item.listing_id == markdown_listing.listing_id
        )
        assert updated_markdown.listed_price_krw == 25_000
        updated_floor = next(
            item
            for item in uow.list_channel_listings(floor_markdown_sku.sku_id)
            if item.listing_id == floor_markdown_listing.listing_id
        )
        unchanged_floor = next(
            item
            for item in uow.list_channel_listings(at_floor_sku.sku_id)
            if item.listing_id == at_floor_listing.listing_id
        )
        assert updated_floor.listed_price_krw == 15_000
        assert unchanged_floor.listed_price_krw == 15_000
        assert sold_sku.sku_id not in bunjang.published_sku_ids
        assert sold_sku.sku_id not in band.published_sku_ids

        if sleep_hours == 42:
            assert report.reclaimed_jobs == 1
            assert stale_publish is not None
            recovered = outbox.get_job(stale_publish.job_id)
            assert recovered is not None
            assert recovered.status == OutboxJobStatus.FAILED
            assert recovered.attempt_count == 1
            assert candidate_sku.sku_id not in band.published_sku_ids
        else:
            assert report.reclaimed_jobs == 0
            assert band.published_sku_ids == [candidate_sku.sku_id]

        for key in WakeCatchUpScheduler.STEP_KEYS:
            checkpoint = checkpoints.get_checkpoint(key)
            assert checkpoint is not None
            assert checkpoint.status == SchedulerTaskStatus.SUCCEEDED
        assert archive_calls == ["archive"]

        event_kinds = [kind for kind, _identifier in events]
        assert event_kinds[:2] == ["sync_sold", "sync_sold"]
        assert event_kinds.index("delist") < event_kinds.index("markdown")
        if sleep_hours == 18:
            assert event_kinds.index("markdown") < event_kinds.index("publish")
        else:
            assert "publish" not in event_kinds


def test_markdown_rounding_and_minimum_price_floor() -> None:
    from nnos.orchestrator import MarkdownRule

    rule = MarkdownRule(after_days=3, markdown_amount_krw=2_000, minimum_price_krw=1_000)
    assert rule.price_after_markdown(29_000) == 27_000
    assert rule.price_after_markdown(10_000, cost_floor_krw=9_500) == 9_500

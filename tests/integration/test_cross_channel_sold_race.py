from __future__ import annotations

import threading
from collections.abc import Sequence
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path
from typing import Any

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
    ChannelCode,
    ListingStatus,
    OutboxJobStatus,
    SkuState,
)
from nnos.ledger import LedgerDatabase, LedgerUnitOfWork, OutboxRepository
from nnos.orchestrator import CrossChannelLock, OutboxDispatcher
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.sleep_guard import NoOpPowerApi, SleepGuard

FIXED_NOW = datetime(2026, 12, 1, 17, 5, tzinfo=KST)


class MockTransport:
    kind = TransportKind.WEB_CDP
    transport_id = "mock-transport"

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
        calls: list[tuple[str, str]],
        *,
        reconcile_delists: bool = False,
    ) -> None:
        super().__init__(
            channel_code=channel,
            account_id="default",
            transport=MockTransport(),
        )
        self.calls = calls
        self.reconcile_delists = reconcile_delists

    def publish(self, request: PublishRequest) -> PublishOutcome:
        return PublishOutcome.verified_active(
            remote_listing_id=f"{self.channel_code.value}-{request.sku.sku_id}",
            published_at=FIXED_NOW.isoformat(),
        )

    def update_price(self, listing: ChannelListing, new_price_krw: int) -> MutationOutcome:
        return MutationOutcome.verified_ok(
            remote_listing_id=listing.remote_listing_id,
            updated_price_krw=new_price_krw,
        )

    def sync_sold(
        self, active_listings: Sequence[ChannelListing] = ()
    ) -> tuple[SoldSignal, ...]:
        return ()

    def delist(self, listing: ChannelListing, *, reason: str = "") -> MutationOutcome:
        self.calls.append((self.channel_code.value, listing.listing_id))
        if self.reconcile_delists:
            return MutationOutcome.quarantine_reconcile(
                error_detail="mock remote verification was inconclusive",
                remote_listing_id=listing.remote_listing_id,
            )
        return MutationOutcome.verified_ok(remote_listing_id=listing.remote_listing_id)

    def health_check(self) -> TransportHealth:
        return self.transport.check_transport()


def _listed_sku(
    uow: LedgerUnitOfWork, *, suffix: str, channels: tuple[ChannelCode, ...]
) -> tuple[Sku, dict[ChannelCode, ChannelListing]]:
    sku = uow.register_sku(
        sku_code=f"NN-RACE-{suffix}",
        content_uid=f"uid-race-{suffix}",
        title=f"mock sku {suffix}",
        base_list_price_krw=30_000,
        band_list_price_krw=10_000,
    )
    for target in (
        SkuState.PHOTOGRAPHED,
        SkuState.ANALYZED,
        SkuState.LISTED,
        SkuState.ROTATING,
    ):
        uow.transition_sku_state(
            sku.sku_id,
            target,
            event_type=f"TEST_{target.value}",
            actor="test",
        )
    listings: dict[ChannelCode, ChannelListing] = {}
    for channel in channels:
        listings[channel] = uow.upsert_channel_listing(
            sku_id=sku.sku_id,
            channel_code=channel,
            account_id="default",
            remote_listing_id=f"{channel.value}-{suffix}",
            listed_price_krw=10_000 if channel == ChannelCode.BAND else 30_000,
            listing_status=ListingStatus.ACTIVE,
        )
    return uow.get_sku(sku.sku_id), listings


def _dispatcher(
    uow: LedgerUnitOfWork,
    outbox: OutboxRepository,
    adapters: tuple[MockAdapter, ...],
    clock_now: datetime,
) -> OutboxDispatcher:
    registry = ChannelRegistry()
    for adapter in adapters:
        registry.register(adapter)
    return OutboxDispatcher(
        uow,
        outbox,
        registry,
        SleepGuard(power_api=NoOpPowerApi()),
        clock=lambda: clock_now,
    )


def test_band_bid_and_bunjang_sale_have_one_winner_and_priority_delists(
    tmp_path: Path,
) -> None:
    calls: list[tuple[str, str]] = []
    with LedgerDatabase(tmp_path / "race.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        outbox = OutboxRepository(db)
        sku, listings = _listed_sku(
            uow,
            suffix="race",
            channels=(ChannelCode.BAND, ChannelCode.BUNJANG, ChannelCode.FRUITS),
        )
        lock = CrossChannelLock(uow)
        barrier = threading.Barrier(2)
        outcomes = []

        def record_sale(channel: ChannelCode, price: int) -> None:
            barrier.wait()
            outcomes.append(
                lock.handle_sold_signal(
                    SoldSignal(
                        channel_code=channel,
                        account_id="default",
                        remote_listing_id=listings[channel].remote_listing_id or "",
                        final_sold_price_krw=price,
                        sku_id=sku.sku_id,
                        detected_at=FIXED_NOW.isoformat(),
                        price_source="HIGHEST_BID" if channel == ChannelCode.BAND else "ORDER",
                    )
                )
            )

        band_thread = threading.Thread(
            target=record_sale, args=(ChannelCode.BAND, 16_000)
        )
        bunjang_thread = threading.Thread(
            target=record_sale, args=(ChannelCode.BUNJANG, 29_000)
        )
        band_thread.start()
        bunjang_thread.start()
        band_thread.join(timeout=5)
        bunjang_thread.join(timeout=5)

        winners = [outcome for outcome in outcomes if outcome.result is not None]
        conflicts = [outcome for outcome in outcomes if outcome.duplicate_sale_conflict]
        assert len(winners) == 1
        assert len(conflicts) == 1
        assert uow.get_sku(sku.sku_id).state == SkuState.SOLD
        pending = outbox.list_jobs(status=OutboxJobStatus.PENDING, sku_id=sku.sku_id)
        assert pending
        assert all(job.priority == 10 for job in pending)
        assert all(job.job_type.value == "DELIST" for job in pending)

        dispatcher = _dispatcher(
            uow,
            outbox,
            (
                MockAdapter(ChannelCode.BAND, calls),
                MockAdapter(ChannelCode.BUNJANG, calls),
                MockAdapter(ChannelCode.FRUITS, calls),
            ),
            FIXED_NOW,
        )
        result = dispatcher.drain()
        assert len(result.completed) == len(pending)
        assert not result.quarantined
        assert {listing_id for _channel, listing_id in calls} == {
            job.listing_id for job in pending
        }


def test_ambiguous_delist_is_quarantined_without_automatic_retry(tmp_path: Path) -> None:
    calls: list[tuple[str, str]] = []
    with LedgerDatabase(tmp_path / "reconcile.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        outbox = OutboxRepository(db)
        sku, listings = _listed_sku(
            uow,
            suffix="reconcile",
            channels=(ChannelCode.BAND, ChannelCode.BUNJANG),
        )
        target = listings[ChannelCode.BUNJANG]
        CrossChannelLock(uow).handle_sold_signal(
            SoldSignal(
                channel_code=ChannelCode.BAND,
                account_id="default",
                remote_listing_id=listings[ChannelCode.BAND].remote_listing_id or "",
                final_sold_price_krw=15_000,
                sku_id=sku.sku_id,
                detected_at=FIXED_NOW.isoformat(),
            )
        )
        dispatcher = _dispatcher(
            uow,
            outbox,
            (
                MockAdapter(ChannelCode.BAND, calls),
                MockAdapter(ChannelCode.BUNJANG, calls, reconcile_delists=True),
            ),
            FIXED_NOW,
        )

        first = dispatcher.drain()
        assert len(first.quarantined) == 1
        quarantined = outbox.get_job(first.quarantined[0])
        assert quarantined is not None
        assert quarantined.status == OutboxJobStatus.RECONCILE_REQUIRED
        assert quarantined.attempt_count == 1

        second = dispatcher.drain()
        assert second.claimed == ()
        assert calls == [(ChannelCode.BUNJANG.value, target.listing_id)]
        assert outbox.get_job(quarantined.job_id).status == OutboxJobStatus.RECONCILE_REQUIRED


def test_sold_channel_controls_band_delist_queue_membership(tmp_path: Path) -> None:
    channels = (ChannelCode.BAND, ChannelCode.BUNJANG, ChannelCode.FRUITS)
    for sold_channel in channels:
        calls: list[tuple[str, str]] = []
        with LedgerDatabase(tmp_path / f"sale-{sold_channel.value}.sqlite3") as db:
            uow = LedgerUnitOfWork(db)
            outbox = OutboxRepository(db)
            sku, listings = _listed_sku(
                uow,
                suffix=f"sale-{sold_channel.value}",
                channels=channels,
            )
            lock = CrossChannelLock(uow)
            outcome = lock.handle_sold_signal(
                SoldSignal(
                    channel_code=sold_channel,
                    account_id="default",
                    remote_listing_id=listings[sold_channel].remote_listing_id or "",
                    final_sold_price_krw=20_000,
                    sku_id=sku.sku_id,
                    detected_at=FIXED_NOW.isoformat(),
                )
            )
            assert outcome.result is not None
            pending = outbox.list_jobs(status=OutboxJobStatus.PENDING, sku_id=sku.sku_id)
            queued_channels = {job.channel_code for job in pending}
            if sold_channel == ChannelCode.BAND:
                assert queued_channels == {ChannelCode.BUNJANG, ChannelCode.FRUITS}
                assert all(
                    job.listing_id != listings[ChannelCode.BAND].listing_id
                    for job in pending
                )
            else:
                assert ChannelCode.BAND in queued_channels
                assert sold_channel not in queued_channels
                assert len(pending) == 2

            dispatcher = _dispatcher(
                uow,
                outbox,
                tuple(MockAdapter(channel, calls) for channel in channels),
                FIXED_NOW,
            )
            report = dispatcher.drain()
            assert len(report.completed) == len(pending)
            called_channels = {channel for channel, _listing_id in calls}
            if sold_channel == ChannelCode.BAND:
                assert ChannelCode.BAND.value not in called_channels
            else:
                assert ChannelCode.BAND.value in called_channels

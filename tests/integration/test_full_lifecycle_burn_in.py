from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from PIL import Image

from nnos.budget.governor import BudgetExhaustedError, BudgetGovernor
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig
from nnos.domain.entities import kst_now
from nnos.domain.enums import (
    BudgetBucket,
    BudgetMode,
    ChannelCode,
    ListingStatus,
    ShotType,
    SkuState,
)
from nnos.gpu.shot_and_rag import EmbeddingRepository, encode_f16_vector
from nnos.gpu.worker import LocalPerceptionResult
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.lifecycle.media_archiver import StorageLifecycleManager
from nnos.orchestrator.catchup_scheduler import WakeCatchUpScheduler
from nnos.orchestrator.cross_channel_lock import CrossChannelLock, OutboxDispatcher
from nnos.orchestrator.intake_pipeline import IntakePipeline
from nnos.transports.base import TransportHealth, TransportKind
from nnos.transports.sleep_guard import NoOpPowerApi, PowerEvent, SleepGuard


class _FakeTransport:
    kind = TransportKind.WEB_CDP

    def __init__(self, name: str) -> None:
        self.transport_id = f"burn-in:{name}"

    @contextmanager
    def acquire_session(self, *_args: object, **_kwargs: object) -> Iterator[None]:
        yield

    def heal_after_sleep(self) -> None:
        return None

    def close(self) -> None:
        return None


class _FakeAdapter(ChannelAdapter[_FakeTransport]):
    def __init__(self, channel: ChannelCode) -> None:
        super().__init__(
            channel_code=channel,
            account_id="default",
            transport=_FakeTransport(channel.value),
        )
        self.sale_signals: dict[str, SoldSignal] = {}

    def publish(self, request: PublishRequest) -> PublishOutcome:
        remote_id = f"{self.channel_code.value}-{request.sku.sku_id}"
        if self.channel_code == ChannelCode.BAND:
            return PublishOutcome.verified_reserved(
                remote_listing_id=remote_id,
                remote_url=f"https://example.test/{remote_id}",
                channel_payload={
                    "body_text": f"{request.sku.size} {request.sku.brand}\n"
                    f"{request.price_krw:,}".replace(",", "."),
                },
            )
        return PublishOutcome.verified_active(
            remote_listing_id=remote_id,
            remote_url=f"https://example.test/{remote_id}",
        )

    def update_price(self, _listing: Any, new_price_krw: int) -> MutationOutcome:
        return MutationOutcome(
            succeeded=True, verified=True, updated_price_krw=new_price_krw
        )

    def sync_sold(self, active_listings: Any = ()) -> tuple[SoldSignal, ...]:
        signals = tuple(
            self.sale_signals[listing.remote_listing_id]
            for listing in active_listings
            if listing.remote_listing_id in self.sale_signals
        )
        self.sale_signals.clear()
        return signals

    def delist(self, listing: Any, *, reason: str = "") -> MutationOutcome:
        return MutationOutcome(
            succeeded=True,
            verified=True,
            remote_listing_id=listing.remote_listing_id,
            metadata={"reason": reason},
        )

    def health_check(self) -> TransportHealth:
        return TransportHealth(
            kind=self.transport_kind,
            transport_id=self.transport.transport_id,
            connected=True,
            target_ready=True,
        )


class _FakeGpu:
    def perceive_product(
        self,
        image_paths: list[Path],
        **_kwargs: object,
    ) -> tuple[LocalPerceptionResult, ...]:
        vector = encode_f16_vector((1.0, 0.0, 0.0, 0.0))
        return tuple(
            LocalPerceptionResult(
                image_path=str(path),
                shot_type=ShotType.FRONT,
                shot_confidence=1.0,
                embedding_model_id="burn-in-test",
                embedding_f16=vector,
            )
            for path in image_paths
        )

    def render_studio_assets(self, *_args: object, **_kwargs: object) -> Any:
        raise AssertionError("Studio rendering is disabled for this burn-in.")


class _FakeOpenRouter:
    def call_role(self, *_args: object, **_kwargs: object) -> Any:
        from types import SimpleNamespace

        return SimpleNamespace(
            data={
                "seo_title": "Burn-in garment",
                "description": "Integration burn-in item.",
                "brand": "NN",
                "category": "Outerwear",
                "size": "M",
                "size_source": "neck_tag",
                "measurements": None,
                "measurement_source": "none",
                "ai_suggested_price": 20_000,
            }
        )


class _FakeEmbedder:
    model_id = "burn-in-test"

    def embed_image(self, _path: str | Path) -> bytes:
        return encode_f16_vector((1.0, 0.0, 0.0, 0.0))


def _budget_burn_in(db: LedgerDatabase) -> None:
    governor = BudgetGovernor(db)
    first = governor.acquire_lease(
        bucket=BudgetBucket.INTAKE,
        role="writing",
        estimated_cost_micro_usd=3_900_000,
        max_tokens=2_000,
    )
    governor.settle_lease(first, provider_reported_micro_usd=4_000_000)
    assert governor.get_bucket_status(BudgetBucket.INTAKE).mode == BudgetMode.DEGRADED_80
    degraded = governor.acquire_lease(
        bucket=BudgetBucket.INTAKE,
        role="writing",
        estimated_cost_micro_usd=100_000,
        max_tokens=2_000,
    )
    assert degraded.mode == BudgetMode.DEGRADED_80
    assert degraded.max_tokens == 1_000
    governor.settle_lease(degraded, provider_reported_micro_usd=1_000_000)
    assert governor.get_bucket_status(BudgetBucket.INTAKE).mode == BudgetMode.BLOCKED_100
    try:
        governor.acquire_lease(
            bucket=BudgetBucket.INTAKE,
            role="writing",
            estimated_cost_micro_usd=1,
        )
    except BudgetExhaustedError:
        pass
    else:
        raise AssertionError("A full $5 bucket must reject further execution leases.")


def test_full_100_sku_lifecycle_burn_in(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "app")
    storage.ensure_directories()
    image_root = tmp_path / "incoming"
    image_root.mkdir()
    photo_groups: list[list[Path]] = []
    for index in range(100):
        photo = image_root / f"garment-{index:03d}.png"
        Image.new("RGB", (48, 48), (index, 100, 180)).save(photo, format="PNG")
        photo_groups.append([photo])

    with LedgerDatabase(tmp_path / "burn-in.sqlite3") as db:
        _budget_burn_in(db)
        uow = LedgerUnitOfWork(db)
        rotations = BandRotationRepository(db)
        listings = ListingRepository(db)
        outbox = OutboxRepository(db)
        registry = ChannelRegistry()
        adapters = {
            channel: _FakeAdapter(channel)
            for channel in (ChannelCode.BUNJANG, ChannelCode.FRUITS, ChannelCode.BAND)
        }
        for adapter in adapters.values():
            registry.register(adapter)
        sleep_guard = SleepGuard(power_api=NoOpPowerApi())
        clock_state = {"now": kst_now()}

        def clock() -> datetime:
            return clock_state["now"]

        dispatcher = OutboxDispatcher(
            uow, outbox, registry, sleep_guard, clock=clock
        )
        cross_channel = CrossChannelLock(uow)
        archive = StorageLifecycleManager(
            db,
            storage.cold_archive_root,
            embedder=_FakeEmbedder(),
        )
        scheduler = WakeCatchUpScheduler(
            uow,
            outbox,
            CheckpointRepository(db),
            rotations,
            registry,
            cross_channel,
            dispatcher,
            clock=clock,
            archive_hook=lambda: archive.archive_terminal_skus(
                archive_after_days=30, batch_limit=200
            ),
        )
        for adapter in adapters.values():
            sleep_guard.register_transport(adapter.transport)
        wake_reports = []
        sleep_guard.register_hook(
            PowerEvent.RESUMED_FROM_SLEEP,
            lambda: wake_reports.append(
                scheduler.run_catchup_cycle(
                    PowerEvent.RESUMED_FROM_SLEEP,
                    now_kst=terminal_at,
                )
            ),
            name="burn_in_wake_catchup",
        )
        intake = IntakePipeline(
            db,
            storage,
            _FakeGpu(),  # type: ignore[arg-type]
            _FakeOpenRouter(),  # type: ignore[arg-type]
            unit_of_work=uow,
        )
        result = intake.ingest_garment_groups(
            photo_groups,
            sourcing_cost_krw=5_000,
            enable_studio=False,
        )
        assert len(result.created_sku_ids) == 100
        assert len(result.listing_ids) == 300
        assert not result.errors

        clock_state["now"] = kst_now()
        first_publish = dispatcher.drain(max_jobs=1_000)
        assert len(first_publish.completed) == 300
        now = kst_now()
        terminal_at = now + timedelta(hours=18)
        for sku_id in result.created_sku_ids:
            sku = uow.get_sku(sku_id)
            assert sku.state == SkuState.ROTATING
            assert rotations.get_rotation(sku_id) is not None

        sold_ids = set(result.created_sku_ids[:20])
        for sku_id in sold_ids:
            band_listing = next(
                item
                for item in listings.list_for_sku(sku_id)
                if item.channel_code == ChannelCode.BAND
                and item.listing_status == ListingStatus.RESERVED
            )
            adapters[ChannelCode.BAND].sale_signals[band_listing.remote_listing_id or ""] = (
                SoldSignal(
                    channel_code=ChannelCode.BAND,
                    account_id="default",
                    remote_listing_id=band_listing.remote_listing_id or "",
                    final_sold_price_krw=25_000,
                    sku_id=sku_id,
                    remote_url=band_listing.remote_url,
                    price_source="HIGHEST_BID_COMMENT",
                    winning_bidder_name="burn-buyer",
                    winning_comment_text="25,000원에 구매합니다",
                    detected_at=terminal_at.isoformat(),
                )
            )

        clock_state["now"] = terminal_at + timedelta(seconds=1)
        power_report = sleep_guard.on_power_event(PowerEvent.RESUMED_FROM_SLEEP)
        assert power_report.ok
        assert power_report.healed_transport_count == 3
        wake_report = wake_reports[0]
        assert wake_report.succeeded
        assert wake_report.sold_signals == 20
        delisted = sum(
            listing.listing_status == ListingStatus.DELISTED
            for sku_id in sold_ids
            for listing in listings.list_for_sku(sku_id)
            if listing.channel_code != ChannelCode.BAND
        )
        assert delisted == 40, wake_report.dispatch_reports
        for sku_id in sold_ids:
            sku = uow.get_sku(sku_id)
            assert sku.state == SkuState.SOLD
            assert sku.final_sold_price == 25_000
            rotation = rotations.get_rotation(sku_id)
            assert rotation is not None
            assert rotation.highest_bid_krw == 25_000
            assert rotation.winning_bidder_name == "burn-buyer"

        expiry_deadlines: list[datetime] = []
        for sku_id in result.created_sku_ids[20:]:
            rotation = rotations.get_rotation(sku_id)
            if rotation is not None and rotation.expires_at_kst is not None:
                expiry_deadlines.append(datetime.fromisoformat(rotation.expires_at_kst))
        expiry_time = max([now + timedelta(days=16, hours=1), *expiry_deadlines]) + timedelta(
            seconds=1
        )
        clock_state["now"] = expiry_time
        expiry_report = scheduler.run_catchup_cycle(
            PowerEvent.COLD_BOOT,
            now_kst=expiry_time,
        )
        assert expiry_report.succeeded
        assert len(expiry_report.liquidated_skus) == 80
        for sku_id in result.created_sku_ids[20:]:
            assert uow.get_sku(sku_id).state == SkuState.LIQUIDATED

        archive_time = expiry_time + timedelta(days=31)
        archive_report = archive.archive_terminal_skus(
            now_kst=archive_time,
            archive_after_days=30,
            batch_limit=200,
        )
        assert archive_report.archived_count == 100
        cold_sold_media = SkuRepository(db).list_media(result.created_sku_ids[0])
        assert cold_sold_media[0].storage_tier.value == "COLD_ARCHIVED"
        matches = EmbeddingRepository(db).search_similar_sold(
            encode_f16_vector((1.0, 0.0, 0.0, 0.0)),
            min_similarity=0.99,
        )
        assert matches
        assert matches[0].sku_id in sold_ids
        assert matches[0].final_sold_price_krw == 25_000

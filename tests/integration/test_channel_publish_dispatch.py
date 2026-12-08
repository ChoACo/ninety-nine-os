from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image

from nnos.bootstrap import NnosRuntime
from nnos.channels.base import (
    ChannelAdapter,
    MutationOutcome,
    PublishOutcome,
    PublishRequest,
    SoldSignal,
)
from nnos.channels.registry import ChannelRegistry
from nnos.config.paths import StorageConfig
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    OutboxJobStatus,
    OutboxJobType,
    ShotType,
    SkuState,
    StorageTier,
)
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.orchestrator.cross_channel_lock import OutboxDispatcher
from nnos.orchestrator.intake_pipeline import IntakeResult
from nnos.transports.base import TransportHealth, TransportKind


class _SleepGuard:
    @contextmanager
    def critical_section(self, _name: str):
        yield


class _PublishAdapter(ChannelAdapter[Any]):
    def __init__(self, channel: ChannelCode) -> None:
        super().__init__(
            channel_code=channel,
            account_id="default",
            transport=SimpleNamespace(kind=TransportKind.WEB_CDP),
        )
        self.request: PublishRequest | None = None

    def publish(self, request: PublishRequest) -> PublishOutcome:
        self.request = request
        if self.channel_code == ChannelCode.BAND:
            return PublishOutcome.verified_reserved(
                remote_listing_id="reserved://default/2026-12-04T10:00:00+09:00/item",
                channel_payload={"body_text": "M 테스트\n10.000"},
            )
        return PublishOutcome.verified_active(
            remote_listing_id=f"{self.channel_code.value}-remote-1",
            remote_url=f"https://{self.channel_code.value}.example/item/1",
        )

    def update_price(self, _listing: object, _new_price_krw: int) -> MutationOutcome:
        return MutationOutcome.verified_ok()

    def sync_sold(self, _active_listings: object = ()) -> tuple[SoldSignal, ...]:
        return ()

    def delist(self, _listing: object, *, reason: str = "") -> MutationOutcome:
        return MutationOutcome.verified_ok(detail=reason)

    def health_check(self) -> TransportHealth:
        return TransportHealth(
            kind=TransportKind.WEB_CDP,
            transport_id=f"test:{self.channel_code.value}",
            connected=True,
            target_ready=True,
        )


class _CapacityFullBandAdapter(_PublishAdapter):
    def publish(self, request: PublishRequest) -> PublishOutcome:
        self.request = request
        return PublishOutcome(
            succeeded=False,
            verified=False,
            listing_status=ListingStatus.DRAFT,
            error_detail="예약 cap full",
            channel_payload={"capacity_full": True, "deferred": True},
        )


class _PreSubmitFailBunjangAdapter(_PublishAdapter):
    def publish(self, request: PublishRequest) -> PublishOutcome:
        self.request = request
        return PublishOutcome(
            succeeded=False,
            verified=False,
            listing_status=ListingStatus.DRAFT,
            error_detail="Playwright connection closed before submit",
            channel_payload={"channel": "bunjang", "submitted": False},
        )


class _BatchBunjangAdapter(_PublishAdapter):
    def __init__(self) -> None:
        super().__init__(ChannelCode.BUNJANG)
        self.batch_calls: list[tuple[PublishRequest, ...]] = []
        self.batch_submit_flags: list[bool] = []

    def publish_batch(
        self,
        requests: tuple[PublishRequest, ...],
        *,
        dry_run: bool = False,
        submit: bool = True,
    ) -> tuple[PublishOutcome, ...]:
        assert not dry_run
        self.batch_calls.append(requests)
        self.batch_submit_flags.append(submit)
        if not submit:
            return tuple(
                PublishOutcome(
                    succeeded=False,
                    verified=True,
                    listing_status=ListingStatus.DRAFT,
                    channel_payload={"submit": False},
                )
                for _ in requests
            )
        outcomes: list[PublishOutcome] = []
        for index, _request in enumerate(requests):
            if index == 0:
                outcomes.append(
                    PublishOutcome.verified_active(
                        remote_listing_id="bulk-remote-1",
                        remote_url="https://bunjang.example/item/bulk-1",
                    )
                )
            else:
                outcomes.append(
                    PublishOutcome(
                        succeeded=False,
                        verified=False,
                        listing_status=ListingStatus.DRAFT,
                        error_detail="두 번째 상품 검증 실패",
                    )
                )
        return tuple(outcomes)


class _ChunkSuccessBunjangAdapter(_BatchBunjangAdapter):
    def publish_batch(
        self,
        requests: tuple[PublishRequest, ...],
        *,
        dry_run: bool = False,
        submit: bool = True,
    ) -> tuple[PublishOutcome, ...]:
        assert not dry_run
        self.batch_calls.append(requests)
        self.batch_submit_flags.append(submit)
        return tuple(
            PublishOutcome.verified_active(
                remote_listing_id=f"chunk-remote-{request.sku.sku_code}",
                remote_url=f"https://bunjang.example/item/{request.sku.sku_code}",
            )
            for request in requests
        )


def _create_analyzed_bunjang_skus(
    db: LedgerDatabase,
    uow: LedgerUnitOfWork,
    tmp_path: Path,
    count: int,
    *,
    prefix: str = "CHUNK",
) -> list[str]:
    repository = SkuRepository(db)
    sku_ids: list[str] = []
    for index in range(count):
        sku = uow.register_sku(
            sku_code=f"NN-{prefix}-{index}",
            content_uid=f"content-{prefix.lower()}-{index}",
            title=f"{prefix} 코트 {index}",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000 + index * 1_000,
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="TEST_PHOTOGRAPHED",
            actor="test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="TEST_ANALYZED",
            actor="test",
        )
        photo = tmp_path / f"{prefix.lower()}-{index}.jpg"
        photo.write_bytes(b"front")
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(photo),
            original_sha256=f"{index:064d}",
            shot_type=ShotType.FRONT,
            media_role=MediaRole.ORIGINAL,
            sort_order=0,
            is_primary=True,
        )
        sku_ids.append(sku.sku_id)
    return sku_ids


@pytest.mark.parametrize(
    ("channel", "expected_state", "expected_listing_status"),
    [
        (ChannelCode.BUNJANG, SkuState.LISTED, ListingStatus.ACTIVE),
        (ChannelCode.FRUITS, SkuState.LISTED, ListingStatus.ACTIVE),
        (ChannelCode.BAND, SkuState.ROTATING, ListingStatus.RESERVED),
    ],
)
def test_publish_outbox_uses_studio_front_first_and_records_verified_identity(
    tmp_path: Path,
    channel: ChannelCode,
    expected_state: SkuState,
    expected_listing_status: ListingStatus,
) -> None:
    with LedgerDatabase(tmp_path / f"{channel.value}.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code=f"NN-{channel.value.upper()}-PUBLISH",
            content_uid=f"content-{channel.value}",
            title="[M] 테스트 코트",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
            band_list_price_krw=10_000,
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="TEST_PHOTOGRAPHED",
            actor="test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="TEST_ANALYZED",
            actor="test",
        )
        repo = SkuRepository(db)
        media_dir = tmp_path / "media"
        media_dir.mkdir()
        original = media_dir / "front-original.jpg"
        studio = media_dir / "front-studio.jpg"
        back_original = media_dir / "back-original.jpg"
        back_studio = media_dir / "back-studio.jpg"
        detail = media_dir / "detail.jpg"
        vton = media_dir / "virtual-tryon.jpg"
        for path in (original, studio, back_original, back_studio, detail, vton):
            path.write_bytes(path.name.encode())
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(original),
            original_sha256="a" * 64,
            shot_type=ShotType.FRONT,
            sort_order=0,
            is_primary=True,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(studio),
            original_sha256="b" * 64,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.STUDIO_SHADOW,
            sort_order=8,
            storage_tier=StorageTier.HOT_SSD,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(back_original),
            original_sha256="f" * 64,
            shot_type=ShotType.BACK,
            sort_order=1,
            storage_tier=StorageTier.HOT_SSD,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(back_studio),
            original_sha256="g" * 64,
            shot_type=ShotType.BACK,
            media_role=MediaRole.STUDIO_SHADOW,
            sort_order=1,
            storage_tier=StorageTier.HOT_SSD,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(detail),
            original_sha256="c" * 64,
            shot_type=ShotType.DETAIL,
            sort_order=1,
        )
        repo.add_media(
            sku_id=sku.sku_id,
            original_path=str(vton),
            original_sha256="e" * 64,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.STUDIO_VTON,
            sort_order=9,
        )

        listing = ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=channel,
            account_id="default",
            listed_price_krw=10_000 if channel == ChannelCode.BAND else 25_000,
        )
        outbox = OutboxRepository(db)
        payload: dict[str, Any] = {
            "price_krw": listing.listed_price_krw,
            "title": sku.title,
            "extra_payload": {"dry_run": False},
        }
        if channel == ChannelCode.BAND:
            payload["scheduled_for_kst"] = "2026-12-04T10:00:00+09:00"
        job, _created = outbox.enqueue(
            idempotency_key=f"publish:{listing.listing_id}",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            channel_code=channel,
            account_id="default",
            listing_id=listing.listing_id,
            payload=payload,
        )
        adapter = _PublishAdapter(channel)
        registry = ChannelRegistry()
        registry.register(adapter)
        dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            _SleepGuard(),  # type: ignore[arg-type]
        )

        report = dispatcher.drain(
            max_jobs=1,
            worker_id="channel-test",
            job_types=(OutboxJobType.PUBLISH,),
            job_id=job.job_id,
        )

        assert report.completed == (job.job_id,), outbox.get_job(job.job_id).last_error
        assert adapter.request is not None
        assert adapter.request.media_paths[0] == studio
        assert adapter.request.media_paths[1] == back_studio
        assert original not in adapter.request.media_paths
        assert back_original not in adapter.request.media_paths
        assert detail in adapter.request.media_paths
        assert vton not in adapter.request.media_paths
        if channel == ChannelCode.FRUITS:
            assert adapter.request.extra_payload["dry_run"] is False
        saved_listing = ListingRepository(db).get_listing(listing.listing_id)
        assert saved_listing is not None
        assert saved_listing.listing_status == expected_listing_status
        assert saved_listing.remote_listing_id is not None
        if channel == ChannelCode.BAND:
            assert saved_listing.remote_url is None
            assert saved_listing.remote_listing_id.startswith("reserved://")
        else:
            assert saved_listing.remote_url is not None
        assert SkuRepository(db).get_sku(sku.sku_id).state == expected_state  # type: ignore[union-attr]
        if channel == ChannelCode.BAND:
            rotation = BandRotationRepository(db).get_rotation(sku.sku_id)
            assert rotation is not None
            assert rotation.rotation_status == BandRotationStatus.SCHEDULED
            assert rotation.band_body_text == "M 테스트\n10.000"


def test_band_capacity_full_job_is_deferred_instead_of_quarantined(tmp_path: Path) -> None:
    now = datetime.fromisoformat("2026-12-04T09:00:00+09:00")
    with LedgerDatabase(tmp_path / "band-capacity.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-BAND-CAPACITY",
            content_uid="content-band-capacity",
            title="테스트 상품",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
        )
        outbox = OutboxRepository(db)
        listing = ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BAND,
            account_id="default",
            listed_price_krw=10_000,
        )
        job, _created = outbox.enqueue(
            idempotency_key="capacity-full-band-publish",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BAND,
            listing_id=listing.listing_id,
            payload={"price_krw": 10_000, "scheduled_for_kst": "2026-12-07T10:00:00+09:00"},
            now=now.isoformat(),
        )
        registry = ChannelRegistry()
        registry.register(_CapacityFullBandAdapter(ChannelCode.BAND))
        dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            _SleepGuard(),  # type: ignore[arg-type]
            clock=lambda: now,
        )

        report = dispatcher.drain(
            max_jobs=1,
            worker_id="capacity-test",
            job_types=(OutboxJobType.PUBLISH,),
            job_id=job.job_id,
        )

        deferred = outbox.get_job(job.job_id)
        assert report.deferred == (job.job_id,)
        assert report.quarantined == ()
        assert deferred is not None and deferred.status.value == "PENDING"
        assert deferred.payload["scheduled_for_kst"] == "2026-12-07T10:00:00+09:00"
        assert datetime.fromisoformat(deferred.available_at) == datetime.fromisoformat(
            "2026-12-07T09:50:00+09:00"
        )
        assert ListingRepository(db).get_listing(listing.listing_id).listing_status == (
            ListingStatus.DRAFT
        )  # type: ignore[union-attr]


@pytest.mark.parametrize("publish_succeeds", [True, False])
def test_band_staging_media_is_deleted_only_after_verified_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    publish_succeeds: bool,
) -> None:
    class _Staging:
        def __init__(self, storage: StorageConfig, _transport: object) -> None:
            self._root = storage.app_root / ".band_staging"

        def stage(self, *, sku_id: str, pid: str) -> tuple[Path, tuple[Path, ...]]:
            folder = self._root / pid
            folder.mkdir(parents=True)
            photos = tuple(folder / f"{index:02d}.jpg" for index in range(1, 4))
            for photo in photos:
                photo.write_bytes(b"staged")
            return folder, photos

        def cleanup(self, folder: Path) -> bool:
            import shutil

            shutil.rmtree(folder)
            return True

    class _BandResultAdapter(_PublishAdapter):
        def publish(self, request: PublishRequest) -> PublishOutcome:
            self.request = request
            if publish_succeeds:
                return PublishOutcome.verified_reserved(
                    remote_listing_id="reserved://default/2026-12-08T10:00:00+09:00/item",
                    channel_payload={"body_text": "M 테스트\n10.000"},
                )
            return PublishOutcome(
                succeeded=False,
                verified=False,
                listing_status=ListingStatus.DRAFT,
                error_detail="simulated publish failure",
                channel_payload={"submitted": False},
            )

    monkeypatch.setattr(
        "nnos.orchestrator.cross_channel_lock.BandStagingMedia", _Staging
    )
    storage = StorageConfig.load(app_root=tmp_path / "app")
    with LedgerDatabase(tmp_path / "band-staging.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = SkuRepository(db).create_sku(
            sku_code="BAND-STAGING",
            content_uid="content-band-staging",
            state=SkuState.LISTED,
            title="Staging 상품",
            brand="테스트",
            size="M",
            category="니트",
            base_list_price_krw=20_000,
            attributes={"bunjang_pid": "123456789"},
        )
        listing = ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BAND,
            listed_price_krw=10_000,
        )
        outbox = OutboxRepository(db)
        job, _created = outbox.enqueue(
            idempotency_key="band-staging-dispatch",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BAND,
            listing_id=listing.listing_id,
            payload={
                "price_krw": 10_000,
                "scheduled_for_kst": "2026-12-08T10:00:00+09:00",
            },
        )
        registry = ChannelRegistry()
        registry.register(_PublishAdapter(ChannelCode.BUNJANG))
        band_adapter = _BandResultAdapter(ChannelCode.BAND)
        registry.register(band_adapter)
        dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            _SleepGuard(),  # type: ignore[arg-type]
            storage=storage,
        )

        report = dispatcher.drain(
            max_jobs=1,
            worker_id="band-staging-test",
            job_types=(OutboxJobType.PUBLISH,),
            job_id=job.job_id,
        )

    stage_dir = storage.app_root / ".band_staging" / "123456789"
    assert band_adapter.request is not None
    assert len(band_adapter.request.media_paths) == 3
    if publish_succeeds:
        assert report.completed == (job.job_id,)
        assert not stage_dir.exists()
    else:
        assert report.failed == (job.job_id,)
        assert stage_dir.is_dir()


def test_bunjang_pre_submit_failure_is_failed_and_explicitly_retryable(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "bunjang-pre-submit.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-BUNJANG-RETRY",
            content_uid="content-bunjang-retry",
            title="재시도 상품",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="TEST_PHOTOGRAPHED",
            actor="test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="TEST_ANALYZED",
            actor="test",
        )
        listing = ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=25_000,
        )
        outbox = OutboxRepository(db)
        job, _created = outbox.enqueue(
            idempotency_key="bunjang-pre-submit-retry",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            listing_id=listing.listing_id,
            channel_code=ChannelCode.BUNJANG,
            payload={"price_krw": 25_000},
        )
        adapter = _PreSubmitFailBunjangAdapter(ChannelCode.BUNJANG)
        registry = ChannelRegistry()
        registry.register(adapter)
        dispatcher = OutboxDispatcher(uow, outbox, registry, _SleepGuard())  # type: ignore[arg-type]

        report = dispatcher.drain(
            max_jobs=1,
            worker_id="bunjang-retry-test",
            job_types=(OutboxJobType.PUBLISH,),
            job_id=job.job_id,
        )

        failed = outbox.get_job(job.job_id)
        assert report.failed == (job.job_id,)
        assert report.quarantined == ()
        assert failed is not None and failed.status == OutboxJobStatus.FAILED
        assert "RECONCILE_REQUIRED" not in failed.last_error
        saved_listing = ListingRepository(db).get_listing(listing.listing_id)
        assert saved_listing is not None
        assert saved_listing.listing_status == ListingStatus.DRAFT
        saved_sku = SkuRepository(db).get_sku(sku.sku_id)
        assert saved_sku is not None and saved_sku.state == SkuState.ANALYZED

        retried = outbox.retry_failed_job(job.job_id)
        assert retried.status == OutboxJobStatus.PENDING
        assert retried.attempt_count == 0


def test_studio_channel_action_dispatches_real_adapter_and_updates_ledger(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "studio-action.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-STUDIO-DISPATCH",
            content_uid="content-studio-dispatch",
            title="[M] 테스트 코트",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="TEST_PHOTOGRAPHED",
            actor="test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="TEST_ANALYZED",
            actor="test",
        )
        front = tmp_path / "studio-front.jpg"
        front.write_bytes(b"front")
        SkuRepository(db).add_media(
            sku_id=sku.sku_id,
            original_path=str(front),
            original_sha256="d" * 64,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.STUDIO_SHADOW,
            sort_order=0,
            is_primary=True,
        )
        adapter = _PublishAdapter(ChannelCode.BUNJANG)
        registry = ChannelRegistry()
        registry.register(adapter)
        outbox = OutboxRepository(db)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.outbox_dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            _SleepGuard(),  # type: ignore[arg-type]
        )

        message = runtime.prepare_channel_listing(sku.sku_id, "bunjang")

        assert "출고 완료" in message
        assert adapter.request is not None
        assert adapter.request.media_paths[0] == front
        saved_sku = SkuRepository(db).get_sku(sku.sku_id)
        assert saved_sku is not None and saved_sku.state == SkuState.LISTED
        listings = ListingRepository(db).list_for_sku(sku.sku_id)
        assert len(listings) == 1
        assert listings[0].listing_status == ListingStatus.ACTIVE
        assert listings[0].remote_listing_id == "bunjang-remote-1"
        assert listings[0].remote_url == "https://bunjang.example/item/1"


def test_publish_retry_cleans_legacy_reconcile_hold_and_dispatches_immediately(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "publish-retry-hold.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-BUNJANG-RECON-RETRY",
            content_uid="content-bunjang-recon-retry",
            title="재등록 상품",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
        )
        uow.transition_sku_state(
            sku.sku_id, SkuState.PHOTOGRAPHED, event_type="TEST_PHOTOGRAPHED", actor="test"
        )
        uow.transition_sku_state(
            sku.sku_id, SkuState.ANALYZED, event_type="TEST_ANALYZED", actor="test"
        )
        photo = tmp_path / "retry-front.jpg"
        photo.write_bytes(b"front")
        SkuRepository(db).add_media(
            sku_id=sku.sku_id,
            original_path=str(photo),
            original_sha256="e" * 64,
            shot_type=ShotType.FRONT,
            media_role=MediaRole.ORIGINAL,
            sort_order=0,
            is_primary=True,
        )
        listing_repo = ListingRepository(db)
        old_listing = listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            listed_price_krw=25_000,
        )
        listing_repo.transition_listing(
            old_listing.listing_id, ListingStatus.RECONCILE_REQUIRED,
            error_detail="legacy ambiguous publish",
        )
        outbox = OutboxRepository(db)
        old_job, _ = outbox.enqueue(
            idempotency_key="legacy-bunjang-reconcile",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            listing_id=old_listing.listing_id,
            channel_code=ChannelCode.BUNJANG,
            payload={"price_krw": 25_000},
        )
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE outbox_jobs SET status = 'RECONCILE_REQUIRED' WHERE job_id = ?;",
                (old_job.job_id,),
            )
        adapter = _PublishAdapter(ChannelCode.BUNJANG)
        registry = ChannelRegistry()
        registry.register(adapter)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.outbox_dispatcher = OutboxDispatcher(
            uow, outbox, registry, _SleepGuard()  # type: ignore[arg-type]
        )

        message = runtime.prepare_channel_listing(sku.sku_id, "bunjang")

        assert "출고 완료" in message
        assert outbox.get_job(old_job.job_id) is None
        updated_sku = SkuRepository(db).get_sku(sku.sku_id)
        assert updated_sku is not None and updated_sku.state == SkuState.LISTED
        active = [
            item for item in listing_repo.list_for_sku(sku.sku_id)
            if item.listing_status == ListingStatus.ACTIVE
        ]
        assert len(active) == 1 and active[0].remote_listing_id == "bunjang-remote-1"


def test_publish_bunjang_batch_calls_adapter_once_and_lists_only_verified_items(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "bunjang-batch.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        repository = SkuRepository(db)
        sku_ids: list[str] = []
        for index in range(2):
            sku = uow.register_sku(
                sku_code=f"NN-BATCH-{index}",
                content_uid=f"content-batch-{index}",
                title=f"배치 코트 {index}",
                brand="테스트",
                size="M",
                category="코트",
                gender_target=GenderTarget.UNISEX,
                base_list_price_krw=25_000 + index * 1_000,
            )
            uow.transition_sku_state(
                sku.sku_id, SkuState.PHOTOGRAPHED, event_type="TEST_PHOTOGRAPHED", actor="test"
            )
            uow.transition_sku_state(
                sku.sku_id, SkuState.ANALYZED, event_type="TEST_ANALYZED", actor="test"
            )
            photo = tmp_path / f"batch-{index}.jpg"
            photo.write_bytes(b"front")
            repository.add_media(
                sku_id=sku.sku_id,
                original_path=str(photo),
                original_sha256=str(index) * 64,
                shot_type=ShotType.FRONT,
                media_role=MediaRole.ORIGINAL,
                sort_order=0,
                is_primary=True,
            )
            sku_ids.append(sku.sku_id)
        first_sku = repository.get_sku(sku_ids[0])
        assert first_sku is not None
        first_attributes = dict(first_sku.attributes)
        first_attributes["price_review_required"] = True
        first_attributes["price_review_reason"] = "가격 급락 검토 안내"
        repository.update_sku(
            first_sku.sku_id,
            expected_lock_version=first_sku.lock_version,
            attributes=first_attributes,
        )
        adapter = _BatchBunjangAdapter()
        registry = ChannelRegistry()
        registry.register(adapter)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.channel_registry = registry

        message = runtime.publish_bunjang_batch(sku_ids)

        assert len(adapter.batch_calls) == 1
        assert [request.sku.sku_id for request in adapter.batch_calls[0]] == sku_ids
        first = repository.get_sku(sku_ids[0])
        second = repository.get_sku(sku_ids[1])
        assert first is not None and first.state == SkuState.LISTED
        assert first.attributes["price_review_required"] is False
        assert first.attributes["price_review_reason"] == ""
        assert first.sku_code == "bulk-remote-1"
        assert first.attributes["bunjang_remote_title"] == first.title
        assert second is not None and second.state == SkuState.ANALYZED
        saved = [ListingRepository(db).list_for_sku(sku_id) for sku_id in sku_ids]
        assert saved[0][0].listing_status == ListingStatus.ACTIVE
        assert saved[0][0].remote_listing_id == "bulk-remote-1"
        assert saved[1][0].listing_status == ListingStatus.DRAFT
        assert "성공 1벌" in message and "실패/미준비 1벌" in message


def test_publish_bunjang_batch_chunks_and_commits_each_chunk_success(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "bunjang-chunks.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku_ids = _create_analyzed_bunjang_skus(db, uow, tmp_path, 5)
        adapter = _ChunkSuccessBunjangAdapter()
        registry = ChannelRegistry()
        registry.register(adapter)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.channel_registry = registry
        progress: list[tuple[int, int, str]] = []

        message = runtime.publish_bunjang_batch(
            sku_ids,
            batch_size=2,
            progress_callback=lambda current, total, label: progress.append(
                (current, total, label)
            ),
        )

        assert [len(call) for call in adapter.batch_calls] == [2, 2, 1]
        assert [label for _current, _total, label in progress] == [
            "[배치 1/3] 2벌 등록 중...",
            "[배치 2/3] 2벌 등록 중...",
            "[배치 3/3] 1벌 등록 중...",
        ]
        repository = SkuRepository(db)
        for sku_id in sku_ids:
            sku = repository.get_sku(sku_id)
            assert sku is not None and sku.state == SkuState.LISTED
            listings = ListingRepository(db).list_for_sku(sku_id)
            assert len(listings) == 1
            assert listings[0].listing_status == ListingStatus.ACTIVE
            assert listings[0].remote_listing_id == sku.sku_code
            assert sku.attributes["bunjang_remote_title"] == sku.title
        assert "성공 5벌" in message and "배치 3개" in message


def test_publish_bunjang_batch_submit_false_prepares_without_changing_db_state(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "bunjang-prepare.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku_ids = _create_analyzed_bunjang_skus(db, uow, tmp_path, 2, prefix="PREP")
        adapter = _BatchBunjangAdapter()
        registry = ChannelRegistry()
        registry.register(adapter)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.channel_registry = registry

        message = runtime.publish_bunjang_batch(sku_ids, submit=False)

        assert adapter.batch_submit_flags == [False]
        assert len(adapter.batch_calls) == 1
        repository = SkuRepository(db)
        for sku_id in sku_ids:
            sku = repository.get_sku(sku_id)
            assert sku is not None and sku.state == SkuState.ANALYZED
            assert ListingRepository(db).list_for_sku(sku_id) == []
        assert "준비 테스트 완료" in message and "검수 통과 2벌" in message


def test_new_intake_screen_dispatches_its_created_publish_jobs(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "intake-dispatch.sqlite3") as db:
        uow = LedgerUnitOfWork(db)
        sku = uow.register_sku(
            sku_code="NN-INTAKE-DISPATCH",
            content_uid="content-intake-dispatch",
            title="[M] 테스트 코트",
            brand="테스트",
            size="M",
            category="코트",
            gender_target=GenderTarget.UNISEX,
            base_list_price_krw=25_000,
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.PHOTOGRAPHED,
            event_type="TEST_PHOTOGRAPHED",
            actor="test",
        )
        uow.transition_sku_state(
            sku.sku_id,
            SkuState.ANALYZED,
            event_type="TEST_ANALYZED",
            actor="test",
        )
        draft = ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            listed_price_krw=25_000,
        )
        outbox = OutboxRepository(db)
        job, _created = outbox.enqueue(
            idempotency_key=f"publish:{draft.listing_id}",
            job_type=OutboxJobType.PUBLISH,
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            listing_id=draft.listing_id,
            payload={"price_krw": 25_000, "extra_payload": {"dry_run": False}},
        )
        adapter = _PublishAdapter(ChannelCode.BUNJANG)
        registry = ChannelRegistry()
        registry.register(adapter)
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.unit_of_work = uow
        runtime.intake_pipeline = SimpleNamespace(
            ingest_garment_groups=lambda _groups, **_kwargs: IntakeResult(
                created_sku_ids=(sku.sku_id,),
                outbox_job_ids=(job.job_id,),
            )
        )
        runtime.outbox_dispatcher = OutboxDispatcher(
            uow,
            outbox,
            registry,
            _SleepGuard(),  # type: ignore[arg-type]
        )
        folder = tmp_path / "intake"
        folder.mkdir()
        Image.new("RGB", (32, 48), (40, 50, 60)).save(folder / "front.jpg")

        result = runtime.run_intake(
            {"photo_directory": folder, "target_channels": [ChannelCode.BUNJANG.value]}
        )

        assert result["intake"].created_sku_ids == (sku.sku_id,)
        assert result["dispatch_reports"][0].completed == (job.job_id,)
        saved = ListingRepository(db).get_listing(draft.listing_id)
        assert saved is not None and saved.listing_status == ListingStatus.ACTIVE
        assert saved.remote_listing_id == "bunjang-remote-1"
        assert SkuRepository(db).get_sku(sku.sku_id).state == SkuState.LISTED  # type: ignore[union-attr]

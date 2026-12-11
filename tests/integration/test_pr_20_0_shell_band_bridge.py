from __future__ import annotations

import importlib
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.channels.band.shell_band._profile_bridge import app_data_root
from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.config.paths import StorageConfig
from nnos.domain.enums import BandRotationStatus, ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_shell_band_modules_import_and_profile_root_is_os_isolated(
    monkeypatch: Any, tmp_path: Path
) -> None:
    module_names = (
        "band_accounts",
        "band_batch",
        "band_catalog",
        "band_inventory",
        "band_jobs",
        "band_publisher",
        "band_session",
        "band_sold_scanner",
    )
    for name in module_names:
        importlib.import_module(f"nnos.channels.band.shell_band.{name}")

    isolated_root = tmp_path / "nnos-app-data"
    monkeypatch.setenv("NNOS_APP_ROOT", str(isolated_root))
    assert app_data_root() == isolated_root.resolve()


def test_approved_sku_becomes_shell_job_and_verified_publish_updates_ledger(
    ledger_db: Any, tmp_path: Path
) -> None:
    uow = LedgerUnitOfWork(ledger_db)
    sku = uow.register_sku(
        sku_code="NN-PR20-BRIDGE",
        content_uid="pr20-shell-band-bridge-content",
        title="검증 밴드 처분 상품",
        brand="브랜드",
        size="M",
        category="니트",
        gender_target=GenderTarget.MEN,
        base_list_price_krw=30_000,
    )
    for state in (SkuState.PHOTOGRAPHED, SkuState.ANALYZED, SkuState.LISTED):
        uow.transition_sku_state(
            sku.sku_id,
            state,
            event_type=f"TEST_{state.value}",
            actor="pr20_shell_band_bridge_test",
        )
    current = SkuRepository(ledger_db).get_sku(sku.sku_id)
    assert current is not None
    SkuRepository(ledger_db).update_sku(
        sku.sku_id,
        expected_lock_version=current.lock_version,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )

    storage = StorageConfig.load(app_root=tmp_path / "app-data")
    stage_folder = storage.app_root / ".band_staging" / sku.sku_id
    stage_folder.mkdir(parents=True)
    for index in range(3):
        (stage_folder / f"{index + 1:02d}.jpg").write_bytes(b"jpg")

    publisher_calls: list[tuple[str, ...]] = []

    class MockPublisher:
        def __init__(self, _session: object) -> None:
            pass

        def run(self, jobs: list[Any], **kwargs: Any) -> dict[str, Any]:
            callback = kwargs["on_completed"]
            for job in jobs:
                job.validate()
                job.account_id = "default"
                job.post_key = "https://www.band.us/band/72376285/post/pr20-reserved"
                job.status = "완료"
                publisher_calls.append(tuple(job.photos))
                callback(job)
            return {"completed": len(jobs), "jobs": jobs, "submit": True}

    class MockBatch:
        def __init__(
            self,
            _accounts_store: object,
            _accounts: object,
            _journal: Path,
            *,
            publisher: Any,
            inventory_store: Any,
        ) -> None:
            self.publisher = publisher
            self.inventory = inventory_store

        def run(
            self,
            jobs: list[Any],
            *,
            submit: bool,
            progress_callback: Any = None,
            background: bool = False,
        ) -> dict[str, Any]:
            assert submit is True
            assert background is False
            for job in jobs:
                job.account_id = "default"
            self.publisher(object()).run(
                jobs,
                on_completed=lambda job: self.inventory.record_posted(
                    job, post_url_or_key=job.post_key
                ),
            )
            return {"jobs": jobs, "completed": len(jobs), "submit": True}

    registry = SimpleNamespace(
        get=lambda _channel, _account: SimpleNamespace(transport=object())
    )
    bridge = ShellBandBridge(
        storage,
        ledger_db,
        registry,
        batch_factory=MockBatch,
        publisher_factory=MockPublisher,
    )
    report = bridge.publish_disposal_batch({sku.sku_id: 8_000})

    assert report["queued_count"] == 1
    assert report["succeeded_sku_ids"] == (sku.sku_id,)
    assert len(publisher_calls) == 1
    assert len(publisher_calls[0]) == 3
    assert all(Path(path).parent == stage_folder for path in publisher_calls[0])

    band_listing = next(
        listing
        for listing in ListingRepository(ledger_db).list_for_sku(sku.sku_id)
        if listing.channel_code == ChannelCode.BAND
    )
    assert band_listing.listing_status == ListingStatus.RESERVED
    assert band_listing.listed_price_krw == 8_000
    assert band_listing.remote_listing_id == "https://www.band.us/band/72376285/post/pr20-reserved"
    assert band_listing.channel_payload["title"] == "검증 밴드 처분 상품"
    assert len(band_listing.channel_payload["media_paths"]) == 3

    rotation = BandRotationRepository(ledger_db).get_rotation(sku.sku_id)
    assert rotation is not None
    assert rotation.rotation_status == BandRotationStatus.SCHEDULED
    assert rotation.cooldown_until_kst is not None
    from datetime import datetime

    scheduled = datetime.fromisoformat(band_listing.channel_payload["scheduled_for_kst"])
    cooldown = datetime.fromisoformat(rotation.cooldown_until_kst)
    assert cooldown - scheduled == timedelta(days=14)
    assert not stage_folder.exists()

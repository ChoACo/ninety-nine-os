"""PR-60: Prevent pre-upload ghost SKUs and recover unpublished DRAFT SKUs in Studio."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.channels.band.shell_band.band_jobs import KST
from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.domain.enums import (
    ChannelCode,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.studio_workspace_repo import StudioWorkspaceRepository
from nnos.services.cashflow_models import CashflowPolicy
from nnos.services.cashflow_service import CashflowService


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr60.sqlite3")
    db.migrate()
    return db


def test_unlisted_workspace_recovers_unpublished_draft_and_orphan_reserved_skus(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    workspace = StudioWorkspaceRepository(db)

    draft_ghost = skus.create_sku(
        sku_code="NN-GHOST-DRAFT",
        content_uid="uid-ghost-draft",
        title="[L] 미업로드 초안 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=draft_ghost.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=ListingStatus.DRAFT,
    )

    orphan_reserved = skus.create_sku(
        sku_code="NN-GHOST-RES",
        content_uid="uid-ghost-res",
        title="[M] 미업로드 고아 예약 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=orphan_reserved.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5_000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id=None,
    )

    real_reserved = skus.create_sku(
        sku_code="NN-REAL-RES",
        content_uid="uid-real-res",
        title="[XL] 실제 밴드 예약 완료 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=real_reserved.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5_000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="https://band.us/band/12345/post/999",
    )

    real_active = skus.create_sku(
        sku_code="NN-REAL-ACTIVE",
        content_uid="uid-real-active",
        title="[95] 실제 번장 활성 상품",
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=real_active.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=25_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="458800001",
    )

    unlisted_ids = {sku.sku_id for sku in workspace.load_workspace("UNLISTED").skus}
    assert draft_ghost.sku_id in unlisted_ids
    assert orphan_reserved.sku_id not in unlisted_ids
    assert real_reserved.sku_id not in unlisted_ids
    assert real_active.sku_id not in unlisted_ids
    db.close()


def test_direct_shell_does_not_precreate_listings_and_commits_only_completed_uploads(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    workspace = StudioWorkspaceRepository(db)

    photo = tmp_path / "front.jpg"
    photo.write_bytes(b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xd9")

    sku_ok = skus.create_sku(
        sku_code="NN-BAND-OK",
        content_uid="uid-band-ok",
        title="[L] 실제 업로드 성공 패딩",
        category="아우터 > 패딩",
        size="L",
        state=SkuState.ANALYZED,
        base_list_price_krw=10_000,
        band_list_price_krw=10_000,
    )
    sku_stopped = skus.create_sku(
        sku_code="NN-BAND-STOP",
        content_uid="uid-band-stop",
        title="[M] 중지되어 미업로드된 맨투맨",
        category="상의 > 맨투맨",
        size="M",
        state=SkuState.ANALYZED,
        base_list_price_krw=5_000,
        band_list_price_krw=5_000,
    )
    for sku in (sku_ok, sku_stopped):
        for idx, shot in enumerate((ShotType.FRONT, ShotType.BACK, ShotType.DETAIL)):
            img = tmp_path / f"{sku.sku_code}_{idx}.jpg"
            img.write_bytes(photo.read_bytes())
            skus.add_media(
                sku_id=sku.sku_id,
                original_path=str(img),
                original_sha256=f"sha-{sku.sku_id}-{idx}",
                media_role=MediaRole.ORIGINAL,
                shot_type=shot,
                sort_order=idx,
                is_primary=(idx == 0),
            )

    plan = CashflowService(db).enqueue_band_channeling_reservations(
        [sku_ok.sku_id, sku_stopped.sku_id],
        policy=CashflowPolicy(exclude_new_sourcing=False),
        now_kst=datetime(2026, 12, 14, 9, 0, tzinfo=KST),
        direct_shell=True,
    )
    assert plan["queued_count"] == 2
    # Before actual upload: ZERO channel_listings rows created!
    assert listings.list_for_sku(sku_ok.sku_id) == []
    assert listings.list_for_sku(sku_stopped.sku_id) == []
    unlisted_before = {sku.sku_id for sku in workspace.load_workspace("UNLISTED").skus}
    assert {sku_ok.sku_id, sku_stopped.sku_id}.issubset(unlisted_before)

    # Simulate partial upload: only sku_ok completes; sku_stopped is aborted/failed
    class _PartialPublisher:
        def __init__(self, _session: Any) -> None:
            pass

        def run(self, jobs: list[Any], **kwargs: Any) -> dict[str, Any]:
            on_completed = kwargs.get("on_completed")
            for idx, job in enumerate(jobs):
                if idx == 0:
                    job.status = "완료"
                    job.account_id = "default"
                    job.post_key = "https://band.us/band/12345/post/7777"
                    if callable(on_completed):
                        on_completed(job)
                else:
                    job.status = "실패"
                    job.error = "사용자 강제 중지"
            return {"ok": False, "success_count": 1, "failed_count": 1}

    class _FakeBatch:
        def __init__(
            self,
            _store: Any,
            _accounts: Any,
            _journal: Path,
            *,
            publisher: Any,
            inventory_store: Any,
        ) -> None:
            self.publisher = publisher

        def run(self, jobs: list[Any], **kwargs: Any) -> dict[str, Any]:
            pub = self.publisher(object())
            pub.run(jobs, on_completed=lambda _j: None)
            return {"jobs": jobs, "completed": 1, "messages": []}

    bridge = ShellBandBridge(
        SimpleNamespace(app_root=tmp_path / "app-data"),
        db,
        channel_registry=None,
        accounts_store=SimpleNamespace(
            load=lambda: [SimpleNamespace(id="default", enabled=True)]
        ),
        batch_factory=_FakeBatch,
        publisher_factory=_PartialPublisher,
    )

    report = bridge.publish_cashflow_reservations(plan["queued"])
    assert report["queued_count"] == 1
    assert report["failed_count"] == 1
    assert report["succeeded_sku_ids"] == (sku_ok.sku_id,)

    # sku_ok has a real confirmed RESERVED listing; sku_stopped still has ZERO listings!
    ok_listings = listings.list_for_sku(sku_ok.sku_id)
    assert len(ok_listings) == 1
    assert ok_listings[0].listing_status is ListingStatus.RESERVED
    assert ok_listings[0].remote_listing_id == "https://band.us/band/12345/post/7777"
    assert listings.list_for_sku(sku_stopped.sku_id) == []

    # sku_stopped stays visible in UNLISTED ('작업 대기 (미등록)'); sku_ok moves out
    unlisted_after = {sku.sku_id for sku in workspace.load_workspace("UNLISTED").skus}
    assert sku_stopped.sku_id in unlisted_after
    assert sku_ok.sku_id not in unlisted_after
    db.close()

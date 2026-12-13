"""PR-58 tests: Band local media staging, live progress, and zero-silent-failure reporting."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from nnos.channels.band.shell_band.band_jobs import KST
from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    MediaRole,
    ShotType,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_service import CashflowServiceMixin


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    db.migrate()
    return db


def _create_sku_with_local_photos(
    db: LedgerDatabase,
    tmp_path: Path,
    sku_id: str,
    *,
    photo_count: int = 4,
    with_bunjang: bool = False,
) -> tuple[list[Path], str]:
    skus = SkuRepository(db)
    skus.create_sku(
        sku_id=sku_id,
        sku_code=f"CODE-{sku_id}",
        content_uid=f"uid-{sku_id}",
        title=f"[95] 테스트 상품 {sku_id}",
        brand="NIKE",
        category="상의/니트",
        size="95",
        gender_target=GenderTarget.MEN,
        state=SkuState.LISTED if with_bunjang else SkuState.READY,
        base_list_price_krw=25_000,
    )
    media_dir = tmp_path / "local_media" / sku_id
    media_dir.mkdir(parents=True, exist_ok=True)
    source_paths: list[Path] = []
    for idx in range(1, photo_count + 1):
        img_path = media_dir / f"photo_{idx:02d}.jpg"
        img_path.write_bytes(b"\xff\xd8\xff\xe0" + f"img-{sku_id}-{idx}".encode())
        source_paths.append(img_path)
        skus.add_media(
            sku_id=sku_id,
            original_path=str(img_path),
            original_sha256=f"sha-{sku_id}-{idx}",
            shot_type=ShotType.FRONT if idx == 1 else ShotType.DETAIL,
            media_role=MediaRole.ORIGINAL,
            sort_order=idx,
            is_primary=(idx == 1),
        )
    listing = ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5_000,
        listing_status=ListingStatus.DRAFT,
    )
    return source_paths, listing.listing_id


def test_local_sku_media_stages_without_bunjang_and_emits_live_progress(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    source_paths, listing_id = _create_sku_with_local_photos(
        db, tmp_path, "sku_unlisted_1", photo_count=4, with_bunjang=False
    )
    observed_photos: list[list[str]] = []

    class FakePublisher:
        def __init__(self, _session: Any) -> None:
            pass

        def run(self, jobs: list[Any], **kwargs: Any) -> dict[str, Any]:
            on_completed = kwargs.get("on_completed")
            for job in jobs:
                observed_photos.append(list(job.photos))
                job.status = "완료"
                job.account_id = "default"
                job.post_key = "https://band.us/band/72376285/post/999001"
                if callable(on_completed):
                    on_completed(job)
            return {"completed": len(jobs), "jobs": jobs}

    class FakeBatch:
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
            log_cb = kwargs.get("log_callback")
            prog_cb = kwargs.get("progress_callback")
            if callable(log_cb):
                log_cb("계정 1: 밴드 전용 크롬 연결 중 (1건)...")
            pub = self.publisher(object())
            pub.run(jobs, on_completed=lambda _j: None)
            if callable(prog_cb):
                prog_cb(100)
            return {"jobs": jobs, "completed": len(jobs), "messages": []}

    bridge = ShellBandBridge(
        SimpleNamespace(app_root=tmp_path / "app-data"),
        db,
        channel_registry=None,  # No Bunjang transport at all!
        accounts_store=SimpleNamespace(
            load=lambda: [SimpleNamespace(id="default", enabled=True)]
        ),
        batch_factory=FakeBatch,
        publisher_factory=FakePublisher,
    )
    scheduled = (datetime.now(KST) + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )
    progress_events: list[tuple[int, int, str]] = []

    report = bridge.publish_cashflow_reservations(
        [
            {
                "sku_id": "sku_unlisted_1",
                "listing_id": listing_id,
                "title": "[95] 테스트 상품 sku_unlisted_1",
                "body": "[95] 테스트 상품\n5,000",
                "price_krw": 5_000,
                "scheduled_for_kst": scheduled.isoformat(timespec="seconds"),
            }
        ],
        progress_callback=lambda cur, tot, msg: progress_events.append((cur, tot, msg)),
    )

    assert report["queued_count"] == 1
    assert report["failed_count"] == 0
    assert len(observed_photos) == 1
    assert len(observed_photos[0]) == 4
    assert all(".band_staging" in path for path in observed_photos[0])
    # Original local media files must remain untouched while staging folder is cleaned up
    assert all(path.is_file() for path in source_paths)
    assert not (tmp_path / "app-data" / ".band_staging" / "sku_unlisted_1").exists()
    # Progress callback must have reported staging, chrome connection, and publishing
    labels = [label for _, _, label in progress_events]
    assert any("밴드 사진 준비 중" in label for label in labels)
    assert any("밴드 전용 크롬 연결" in label for label in labels)
    assert any("밴드 예약 발행 중" in label for label in labels)


def test_unfinished_pending_jobs_after_batch_exception_are_reported_as_failed(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    _, listing_id = _create_sku_with_local_photos(
        db, tmp_path, "sku_stuck_1", photo_count=3
    )

    class FailingBatch:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def run(self, jobs: list[Any], **_kwargs: Any) -> dict[str, Any]:
            # Simulates BandBatch catching session.open() error and leaving jobs in "대기"
            return {
                "jobs": jobs,
                "completed": 0,
                "messages": ["계정 1: 전용 크롬 연결을 확인하지 못했습니다."],
            }

    bridge = ShellBandBridge(
        SimpleNamespace(app_root=tmp_path / "app-data"),
        db,
        channel_registry=None,
        accounts_store=SimpleNamespace(
            load=lambda: [
                SimpleNamespace(id="default", enabled=True),
                SimpleNamespace(id="slot2", enabled=True),
            ]
        ),
        batch_factory=FailingBatch,
    )
    scheduled = (datetime.now(KST) + timedelta(days=1)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )

    report = bridge.publish_cashflow_reservations(
        [
            {
                "sku_id": "sku_stuck_1",
                "listing_id": listing_id,
                "body": "[95] 테스트\n5,000",
                "price_krw": 5_000,
                "scheduled_for_kst": scheduled.isoformat(timespec="seconds"),
            }
        ]
    )

    assert report["queued_count"] == 0
    assert report["failed_count"] == 1
    assert report["failed"][0]["sku_id"] == "sku_stuck_1"
    assert "전용 크롬 연결" in report["failed"][0]["error"]


def test_mixin_updates_queued_count_to_actual_band_published_count(
    tmp_path: Path, monkeypatch: Any
) -> None:
    db = _make_db(tmp_path)
    _create_sku_with_local_photos(db, tmp_path, "sku_mix_1", photo_count=3)

    class StubBridge:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            self.accounts_store = SimpleNamespace(
                load=lambda: [SimpleNamespace(id="default", enabled=True)]
            )

        def publish_cashflow_reservations(
            self, reservations: Any, **_kwargs: Any
        ) -> dict[str, Any]:
            return {
                "queued_count": 0,
                "failed_count": len(reservations),
                "succeeded_sku_ids": (),
                "failed": [
                    {"sku_id": r["sku_id"], "error": "밴드 로그인이 필요합니다."}
                    for r in reservations
                ],
                "messages": ["계정 1: 밴드 로그인이 필요합니다."],
                "succeeded_accounts": (),
            }

    import nnos.channels.band.shell_bridge as shell_bridge_mod

    monkeypatch.setattr(shell_bridge_mod, "ShellBandBridge", StubBridge)

    class RuntimeHarness(CashflowServiceMixin):
        def __init__(self) -> None:
            self.db = db
            self.storage = SimpleNamespace(app_root=tmp_path / "app-data")
            self.channel_registry = None
            self.chrome_background_mode = False

    harness = RuntimeHarness()
    result = harness.enqueue_band_channeling_reservations(
        ["sku_mix_1"], allow_excluded=True, allow_below_floor=True
    )

    assert result["shell_band_direct"] is True
    assert result["planned_count"] == 1
    assert result["queued_count"] == 0
    assert result["failed_count"] == 1
    assert result["queued"] == []
    assert "밴드 로그인" in result["failed"][0]["error"]

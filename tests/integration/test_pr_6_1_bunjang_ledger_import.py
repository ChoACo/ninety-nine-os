from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from typing import cast

from PIL import Image

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import ChannelCode, ListingStatus, MediaRole, SkuState
from nnos.gpu._studio_types import (
    StudioAssetBundle,
    StudioRenderResult,
    VtonRenderOutcome,
)
from nnos.gpu.vram_orchestrator import GPUTier
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    InventoryMatrixFilters,
    InventoryMatrixRepository,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _runtime(db: LedgerDatabase) -> NnosRuntime:
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = db
    return runtime


def _write_image(path: Path, color: tuple[int, int, int] = (150, 90, 80)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path)
    return path


def _create_linked_listed_sku(
    db: LedgerDatabase, tmp_path: Path, suffix: str, *, synced: bool = False
) -> str:
    photo = _write_image(tmp_path / f"{suffix}.jpg")
    repository = SkuRepository(db)
    sku = repository.create_sku(
        sku_code=f"BJ-TEST-{suffix}",
        content_uid=f"bunjang-test-{suffix}",
        state=SkuState.LISTED,
        title=f"테스트 상품 {suffix}",
        description="기존 상품 상세 설명입니다.",
        base_list_price_krw=20_000,
        band_list_price_krw=20_000,
        attributes={
            "bunjang_pid": f"900{suffix[-1]}",
            "bunjang_hidden": True,
            "bunjang_sync_dirty": False,
            "bunjang_dirty_fields": [],
        },
    )
    repository.add_media(
        sku_id=sku.sku_id,
        original_path=str(photo),
        original_sha256=hashlib.sha256(photo.read_bytes()).hexdigest(),
        is_primary=True,
    )
    ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id=f"900{suffix[-1]}",
        remote_url=f"https://m.bunjang.co.kr/products/900{suffix[-1]}",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
        last_synced_at="2026-12-01T12:00:00+09:00" if synced else None,
    )
    return sku.sku_id


def test_recovery_folders_import_one_to_one_and_are_idempotent(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    root = tmp_path / "bunjang_photo_recovery"
    expected_pids = ("12345601", "12345602", "12345603")
    for index, pid in enumerate(expected_pids):
        folder = root / f"{pid}_상품 {index + 1}"
        for image_number in range(1, 4):
            _write_image(
                folder / f"{image_number:02d}.jpg",
                (50 + index * 60, image_number * 70, 40),
            )
        (folder / "metadata.json").write_text(
            json.dumps(
                {
                    "pid": pid,
                    "title": f"메타 상품 {index + 1}",
                    "price": 25_000 + index,
                    "description": f"상세 설명 {index + 1}",
                    "status": "hidden",
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

    runtime = _runtime(ledger_db)
    result = runtime.import_bunjang_recovery_folder(root)
    assert result["imported_count"] == 3
    assert result["skipped_existing"] == 0
    assert result["skipped_invalid"] == 0
    sku_ids = result["sku_ids"]
    assert isinstance(sku_ids, tuple) and len(sku_ids) == 3

    repository = SkuRepository(ledger_db)
    listings = ListingRepository(ledger_db)
    for index, (pid, sku_id) in enumerate(
        zip(expected_pids, sku_ids, strict=True), start=1
    ):
        sku = repository.get_sku(str(sku_id))
        assert sku is not None
        assert sku.state == SkuState.LISTED
        assert sku.sku_code == pid
        assert sku.attributes["bunjang_pid"] == pid
        assert sku.attributes["bunjang_remote_title"] == f"메타 상품 {index}"
        assert sku.attributes["bunjang_hidden"] is True
        assert sku.attributes["bunjang_sync_dirty"] is False
        matching = [
            listing
            for listing in listings.list_for_sku(sku.sku_id)
            if listing.channel_code == ChannelCode.BUNJANG
        ]
        assert len(matching) == 1
        assert matching[0].remote_listing_id == pid
        assert matching[0].listing_status == ListingStatus.ACTIVE
        media = repository.list_media(sku.sku_id)
        assert len(media) == 3
        assert all(
            Path(item.original_path).parent.name == "media_vault"
            and Path(item.original_path).is_file()
            for item in media
        )
        assert [item.sort_order for item in media] == [0, 1, 2]
        assert media[0].is_primary

    rerun = runtime.import_bunjang_recovery_folder(root)
    assert rerun["imported_count"] == 0
    assert rerun["skipped_existing"] == 3
    assert rerun["skipped_invalid"] == 0


def test_reconcile_bunjang_sku_codes_updates_only_without_pid_collision(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    linked_id = _create_linked_listed_sku(ledger_db, tmp_path, "SYNC-1")
    safe_linked_id = _create_linked_listed_sku(ledger_db, tmp_path, "SYNC-3")
    repository = SkuRepository(ledger_db)
    collision_owner = repository.create_sku(
        sku_code="9002",
        content_uid="bunjang-pid-collision-owner",
        title="Existing owner",
    )
    # A code already owned by another row remains unchanged instead of
    # violating the unique index.
    with ledger_db.write_transaction() as conn:
        conn.execute(
            "UPDATE channel_listings SET remote_listing_id = '9002' "
            "WHERE sku_id = ? AND channel_code = 'bunjang';",
            (linked_id,),
        )
    result = repository.reconcile_bunjang_sku_codes()
    linked = repository.get_sku(linked_id)
    safe_linked = repository.get_sku(safe_linked_id)
    assert linked is not None and linked.sku_code == "BJ-TEST-SYNC-1"
    assert safe_linked is not None and safe_linked.sku_code == "9003"
    assert repository.get_sku(collision_owner.sku_id).sku_code == "9002"  # type: ignore[union-attr]
    assert result["updated_count"] == 1
    assert result["conflict_count"] == 1


def test_legacy_bunjang_title_is_backfilled_from_media_metadata(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    media_dir = tmp_path / "456217261_recovered"
    image = _write_image(media_dir / "01.jpg")
    (media_dir / "metadata.json").write_text(
        json.dumps({"pid": "456217261", "title": "원래 번개장터 상품명"}, ensure_ascii=False),
        encoding="utf-8",
    )
    repository = SkuRepository(ledger_db)
    sku = repository.create_sku(
        sku_code="NN-LEGACY-TITLE",
        content_uid="legacy-title-content",
        state=SkuState.LISTED,
        title="편집된 마스터 상품명",
    )
    repository.add_media(
        sku_id=sku.sku_id,
        original_path=str(image),
        original_sha256=hashlib.sha256(image.read_bytes()).hexdigest(),
        is_primary=True,
    )
    runtime = _runtime(ledger_db)

    resolved_sku, search_title = runtime._resolve_bunjang_remote_title(
        sku, repository
    )

    saved = repository.get_sku(sku.sku_id)
    assert search_title == "원래 번개장터 상품명"
    assert resolved_sku.attributes["bunjang_remote_title"] == search_title
    assert saved is not None
    assert saved.attributes["bunjang_remote_title"] == search_title


def test_listed_bunjang_sku_stays_listed_and_tracks_studio_changes(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    sku_id = _create_linked_listed_sku(ledger_db, tmp_path, "DIRTY-1")
    runtime = _runtime(ledger_db)
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "renders")
    runtime.use_local_siglip = False

    class FakeStudioWorker:
        def render_studio_assets(
            self, current_sku_id: str, paths: object, spec: object, **_kwargs: object
        ) -> StudioAssetBundle:
            spec.output_dir.mkdir(parents=True, exist_ok=True)  # type: ignore[attr-defined]
            output = spec.output_dir / "cutout.jpg"  # type: ignore[attr-defined]
            _write_image(output, (20, 140, 60))
            return StudioAssetBundle(
                sku_id=current_sku_id,
                studio_results=(
                    StudioRenderResult(
                        output_image_path=output,
                        output_sha256=hashlib.sha256(output.read_bytes()).hexdigest(),
                        media_role=MediaRole.STUDIO_SHADOW,
                        plugin_id="test",
                        tier=GPUTier.TIER_B_STUDIO,
                    ),
                ),
                vton_outcome=VtonRenderOutcome(succeeded=False, skipped=True),
            )

    class FakeOpenRouter:
        def call_role(self, *_args: object, **_kwargs: object) -> SimpleNamespace:
            return SimpleNamespace(
                data={
                    "seo_title": "테스트 코트 M",
                    "brand": "테스트 브랜드",
                    "category": "코트",
                    "size": "M",
                    "gender_target": "UNISEX",
                    "condition": "사용감 적음",
                    "color": "검정",
                    "material": "울",
                    "description": "상태 좋은 테스트 코트입니다.",
                    "ai_suggested_price": 30_000,
                    "features": ["테스트"],
                },
                usage_id="test-usage",
            )

    runtime.gpu_worker = FakeStudioWorker()
    runtime.openrouter_client = FakeOpenRouter()

    class NoRetailPrice:
        def get_retail_price(
            self, *, brand: str, product: str, category: str = ""
        ) -> None:
            del brand, product, category
            return None

    runtime.retail_price_provider = NoRetailPrice()  # type: ignore[assignment]

    repository = SkuRepository(ledger_db)
    sku = repository.get_sku(sku_id)
    assert sku is not None
    runtime.save_studio_sku(
        sku_id,
        sku.lock_version,
        {"title": "수정된 테스트 상품", "base_list_price_krw": 31_000},
    )
    runtime.render_studio_sku(sku_id, "shadow")
    assert runtime.analyze_studio_skus((sku_id,)) == (sku_id,)

    updated = repository.get_sku(sku_id)
    assert updated is not None
    assert updated.state == SkuState.LISTED
    assert updated.attributes["bunjang_sync_dirty"] is True
    assert {
        "title",
        "price",
        "images",
        "description",
        "tags",
        "category",
        "brand",
    }.issubset(set(cast(list[str], updated.attributes["bunjang_dirty_fields"])))


def test_bunjang_dirty_filter_shows_only_dirty_linked_skus_in_inventory_matrix(
    qapp: object, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    dirty_id = _create_linked_listed_sku(ledger_db, tmp_path, "DIRTY-2")
    clean_id = _create_linked_listed_sku(ledger_db, tmp_path, "CLEAN-3", synced=True)
    SkuRepository(ledger_db).mark_bunjang_sync_dirty(dirty_id, ("title",))
    rows = InventoryMatrixRepository(ledger_db).list_rows(
        InventoryMatrixFilters(operating_status="DIRTY")
    )
    visible_ids = {row.sku_id for row in rows}
    assert visible_ids == {dirty_id}
    assert clean_id not in visible_ids
    _ = qapp

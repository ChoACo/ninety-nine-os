from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path

from PIL import Image

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.domain.enums import ChannelCode, MediaRole, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.media.working_master import (
    MediaVaultMaintenance,
    ingest_paths_to_vault_parallel,
    ingest_to_media_vault,
    safe_delete_managed_files,
)


def _write_image(path: Path, size: tuple[int, int] = (640, 480)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", size, (55, 110, 175)).save(path, format="JPEG")
    return path


def _add_sku_with_media(
    db: LedgerDatabase,
    sku_code: str,
    media_paths: tuple[Path, ...],
    *,
    state: SkuState = SkuState.SOURCED,
    sold_at: str | None = None,
) -> str:
    repository = SkuRepository(db)
    sku = repository.create_sku(
        sku_code=sku_code,
        content_uid=f"uid-{sku_code}",
        state=state,
        final_sold_price=12_345 if state == SkuState.SOLD else None,
        sold_channel=ChannelCode.BUNJANG if state == SkuState.SOLD else None,
    )
    for index, path in enumerate(media_paths):
        repository.add_media(
            sku_id=sku.sku_id,
            original_path=str(path),
            original_sha256=hashlib.sha256(
                f"{sku_code}-{index}".encode()
            ).hexdigest(),
            media_role=MediaRole.ORIGINAL,
            sort_order=index,
            is_primary=index == 0,
        )
    if sold_at is not None:
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET sold_at = ?, updated_at = ? WHERE sku_id = ?;",
                (sold_at, sold_at, sku.sku_id),
            )
    return sku.sku_id


def test_ingest_copies_small_jpeg_and_resizes_large_photo(tmp_path: Path) -> None:
    vault = tmp_path / "app" / "media_vault"
    large_source = _write_image(tmp_path / "camera" / "large.jpg", (3000, 4000))
    small_source = _write_image(tmp_path / "camera" / "small.jpg", (800, 600))
    rotated_source = tmp_path / "camera" / "rotated.jpg"
    rotated = Image.new("RGB", (400, 800), (20, 80, 140))
    exif = Image.Exif()
    exif[274] = 6
    rotated.save(rotated_source, format="JPEG", exif=exif)

    parallel = ingest_paths_to_vault_parallel(
        (large_source, small_source, rotated_source), vault
    )
    large_vault = parallel[large_source]
    small_vault = parallel[small_source]
    rotated_vault = parallel[rotated_source]
    assert ingest_to_media_vault(large_source, vault) == large_vault
    assert large_vault.parent == vault
    assert small_vault.parent == vault
    with Image.open(large_vault) as image:
        assert image.size == (900, 1200)
    with Image.open(small_vault) as image:
        assert image.size == (800, 600)
    with Image.open(rotated_vault) as image:
        assert image.size == (800, 400)

    large_source.unlink()
    small_source.unlink()
    rotated_source.unlink()
    with Image.open(large_vault) as image:
        image.verify()
    with Image.open(small_vault) as image:
        image.verify()
    with Image.open(rotated_vault) as image:
        image.verify()


def test_delete_paths_clean_only_unreferenced_managed_media(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    vault = app_root / "media_vault"
    external = _write_image(tmp_path / "user-source.jpg")
    internal = _write_image(vault / "managed.jpg")
    shared = _write_image(vault / "shared.jpg")
    with LedgerDatabase(app_root / "ledger" / "nnos.sqlite3") as db:
        db.managed_media_roots = (vault,)
        first_id = _add_sku_with_media(db, "DRAFT-1", (internal, external, shared))
        second_id = _add_sku_with_media(db, "DRAFT-2", (shared,))
        uow = LedgerUnitOfWork(db)

        assert uow.delete_or_liquidate_sku(
            first_id, actor="test", reason="test"
        ) == "deleted"
        assert not internal.exists()
        assert external.exists()
        assert shared.exists()  # another SKU still refers to it

        repository = SkuRepository(db)
        assert repository.hard_delete_skus((second_id,)) == 1
        assert not shared.exists()

        media_sku = _add_sku_with_media(db, "PHOTO-DELETE", (internal, external))
        kept = _write_image(vault / "kept.jpg")
        repository.add_media(
            sku_id=media_sku,
            original_path=str(kept),
            original_sha256="kept-media-hash",
            sort_order=2,
        )
        media = repository.list_media(media_sku)
        deleted_internal = Path(media[0].original_path)
        repository.delete_media_and_reorder(media_sku, media[0].media_id)
        assert not deleted_internal.exists()
        assert external.exists()
        assert kept.exists()

        liquidated_path = _write_image(vault / "liquidated.jpg")
        liquidated_id = _add_sku_with_media(
            db, "LIQUIDATED-1", (liquidated_path,), state=SkuState.LIQUIDATED
        )
        assert repository.hard_delete_skus((liquidated_id,)) == 1
        assert not liquidated_path.exists()

        storage = StorageConfig.load(
            app_root=app_root,
            ledger_db_path=db.db_path,
            hot_media_root=tmp_path / "hot_media",
        )
        studio_dir = storage.hot_media_root / "NN-STUDIO" / "studio"
        studio_file = _write_image(studio_dir / "cutout.jpg")
        reset_external = _write_image(tmp_path / "outside-reset.jpg")
        runtime = NnosRuntime.__new__(NnosRuntime)
        runtime.db = db
        runtime.storage = storage
        runtime.reset_inventory_ledger()
        assert not kept.exists()
        assert not studio_file.exists()
        assert reset_external.exists()
        assert external.exists()


def test_sold_vault_cleanup_retains_six_day_and_removes_seven_day_media(
    tmp_path: Path,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "app")
    vault = storage.media_vault_dir
    now = datetime(2026, 12, 5, tzinfo=UTC)
    six_day_file = _write_image(vault / "sold-6.jpg")
    seven_day_file = _write_image(vault / "sold-7.jpg")
    with LedgerDatabase(storage.ledger_db_path) as db:
        db.managed_media_roots = (vault,)
        six_day_id = _add_sku_with_media(
            db,
            "SOLD-6D",
            (six_day_file,),
            state=SkuState.SOLD,
            sold_at=(now - timedelta(days=6)).isoformat(),
        )
        seven_day_id = _add_sku_with_media(
            db,
            "SOLD-7D",
            (seven_day_file,),
            state=SkuState.SOLD,
            sold_at=(now - timedelta(days=7)).isoformat(),
        )

        result = MediaVaultMaintenance(db, storage).cleanup_sold_media_vault(now=now)
        repository = SkuRepository(db)
        assert result["skus"] == 1
        assert six_day_file.exists()
        assert not seven_day_file.exists()
        assert repository.get_sku(six_day_id).final_sold_price == 12_345
        assert repository.get_sku(seven_day_id).final_sold_price == 12_345
        assert repository.list_media(six_day_id)
        assert repository.list_media(seven_day_id) == []


def test_orphan_cleanup_removes_only_unreferenced_vault_files(tmp_path: Path) -> None:
    storage = StorageConfig.load(app_root=tmp_path / "app")
    vault = storage.media_vault_dir
    referenced = _write_image(vault / "referenced.jpg")
    orphan = _write_image(vault / "orphan.jpg")
    external = _write_image(tmp_path / "outside.jpg")
    with LedgerDatabase(storage.ledger_db_path) as db:
        db.managed_media_roots = (vault,)
        _add_sku_with_media(db, "ORPHAN-TEST", (referenced,))
        maintenance = MediaVaultMaintenance(db, storage)
        assert maintenance.cleanup_orphan_vault_files() == 1
        assert referenced.exists()
        assert not orphan.exists()
        assert external.exists()
        assert safe_delete_managed_files((external,), (vault,), db=db) == 0

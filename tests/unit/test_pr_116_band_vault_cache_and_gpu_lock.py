"""PR-116 unit tests: Band media_vault permanent caching, TorchBiRefNet lock, and HUD crash hook."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.domain.enums import ChannelCode
from nnos.ledger import LedgerDatabase, ListingRepository, SkuRepository


def _create_test_sku(db: LedgerDatabase) -> tuple[str, SkuRepository, ListingRepository]:
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    sku = skus.create_sku(
        sku_code="TEST-BAND-001",
        content_uid="uid-band-001",
        brand="NIKE",
        category="자켓",
        size="L",
        title="나이키 바람막이 테스트",
        attributes={"bunjang_pid": "123456789"},
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="123456789",
        listed_price_krw=35_000,
    )
    return sku.sku_id, skus, listings


def test_band_scraped_photos_persist_to_media_vault_and_avoid_redownload(tmp_path: Path) -> None:
    app_root = tmp_path / "app"
    app_root.mkdir(parents=True, exist_ok=True)
    db = LedgerDatabase(app_root / "ledger.sqlite3")
    sku_id, skus, listings = _create_test_sku(db)

    stage_calls: list[tuple[str, str]] = []

    class FakeStaging:
        def stage(self, *, sku_id: str, pid: str):
            stage_calls.append((sku_id, pid))
            folder = app_root / ".band_staging" / pid
            folder.mkdir(parents=True, exist_ok=True)
            paths: list[Path] = []
            for idx in range(1, 4):
                img = folder / f"{idx:02d}.jpg"
                img.write_bytes(f"fake-jpeg-payload-{idx}".encode())
                paths.append(img)
            return folder, tuple(paths)

        def cleanup(self, folder: Path) -> None:
            for child in folder.glob("*"):
                child.unlink(missing_ok=True)
            folder.rmdir()

    bridge = ShellBandBridge.__new__(ShellBandBridge)
    bridge.storage = SimpleNamespace(
        app_root=app_root,
        media_vault_dir=app_root / "media_vault",
        hot_media_root=app_root / "hot",
        cold_archive_root=app_root / "cold",
    )
    bridge.db = db

    staging = FakeStaging()
    sku = skus.get_sku(sku_id)
    assert sku is not None

    # 1st call: no local photos -> downloads via Bunjang staging & caches permanently in media_vault
    photos_1, folder_1 = bridge._photos_for_sku(sku_id, sku.attributes, listings, staging)
    assert len(photos_1) == 3
    assert len(stage_calls) == 1
    assert bridge._last_photo_source == "bunjang_cached"

    vault_files = list((app_root / "media_vault").glob("band_*.jpg"))
    assert len(vault_files) == 3
    media_rows = skus.list_media(sku_id)
    assert len(media_rows) == 3

    # Simulate cleanup after publish finishes (removing .band_staging/{pid})
    assert folder_1 is not None
    staging.cleanup(folder_1)
    assert not folder_1.exists()

    # 2nd call: local media_vault now has 3 registered photos -> zero Bunjang downloads!
    photos_2, _folder_2 = bridge._photos_for_sku(sku_id, sku.attributes, listings, staging)
    assert len(photos_2) == 3
    assert len(stage_calls) == 1, "Second run must reuse local media_vault without re-downloading"
    assert bridge._last_photo_source == "local"

    # Re-persisting the same files must not create duplicates in media_vault or sku_media
    saved_again = bridge._persist_staged_photos_to_vault(sku_id, photos_2, skus=skus)
    assert saved_again == 0
    assert len(list((app_root / "media_vault").glob("band_*.jpg"))) == 3
    assert len(skus.list_media(sku_id)) == 3


def test_torch_birefnet_and_hud_crash_hook_present() -> None:
    seg_path = Path("src/nnos/gpu/studio/segmenter_birefnet.py")
    seg_tree = ast.parse(seg_path.read_text(encoding="utf-8"))
    torch_cls = next(
        node
        for node in seg_tree.body
        if isinstance(node, ast.ClassDef) and node.name == "TorchBiRefNetCudaBackend"
    )
    methods = {
        node.name: ast.dump(node)
        for node in torch_cls.body
        if isinstance(node, ast.FunctionDef)
    }
    for name in ("load", "unload", "segment_rgba"):
        assert "PROCESS_GPU_LOCK" in methods[name], f"{name} must guard with PROCESS_GPU_LOCK"

    app_text = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    assert "_install_crash_diagnostics()" in app_text

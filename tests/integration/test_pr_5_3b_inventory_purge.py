from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from PIL import Image
from PyQt6.QtWidgets import QMessageBox

from nnos.bootstrap import NnosRuntime
from nnos.config.paths import StorageConfig
from nnos.domain.entities import LiquidateTransitionCommand
from nnos.domain.enums import ChannelCode, ListingStatus, OutboxJobType
from nnos.hud.views.settings_view import SettingsView
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.checkpoint_repo import CheckpointRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def _write_photo(path: Path) -> Path:
    Image.new("RGB", (32, 32), (70, 120, 180)).save(path, format="JPEG")
    return path


def test_liquidated_sku_hard_delete_allows_same_folder_reimport(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    folder = tmp_path / "shoot"
    folder.mkdir()
    source_photo = _write_photo(folder / "same-item.jpg")
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    runtime.unit_of_work = LedgerUnitOfWork(ledger_db)
    runtime.storage = SimpleNamespace(hot_media_root=tmp_path / "media")

    imported = runtime.import_studio_folder(folder)
    assert len(imported.created_sku_ids) == 1
    sku_id = imported.created_sku_ids[0]
    repository = SkuRepository(ledger_db)
    stored_photo = Path(repository.list_media(sku_id)[0].original_path)
    assert stored_photo.is_file()

    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=20_000,
        listing_status=ListingStatus.DRAFT,
    )
    OutboxRepository(ledger_db).enqueue(
        idempotency_key=f"purge-test:{listing.listing_id}",
        job_type=OutboxJobType.DELIST,
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        listing_id=listing.listing_id,
    )
    runtime.unit_of_work.liquidate_sku_and_delist_all(
        LiquidateTransitionCommand(
            sku_id=sku_id,
            actor="purge_test",
            reason="intentional_test_liquidation",
        )
    )
    assert runtime.unit_of_work.list_events(sku_id)

    assert repository.hard_delete_skus((sku_id, sku_id)) == 1
    assert repository.get_sku(sku_id) is None
    assert runtime.unit_of_work.list_events(sku_id) == []
    assert ListingRepository(ledger_db).list_for_sku(sku_id) == []
    assert OutboxRepository(ledger_db).list_jobs(sku_id=sku_id) == []
    assert not stored_photo.exists()
    assert source_photo.is_file()

    reimported = runtime.import_studio_folder(folder)
    assert len(reimported.created_sku_ids) == 1
    assert reimported.duplicate_count == 0
    assert reimported.liquidated_duplicate_count == 0
    assert reimported.errors == ()


def test_reset_inventory_ledger_preserves_credentials_profiles_budget_and_photos(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    uow = LedgerUnitOfWork(ledger_db)
    sku = uow.register_sku(
        sku_code="NN-RESET-1", content_uid="reset-content-1", title="Reset me"
    )
    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        listed_price_krw=12_000,
        listing_status=ListingStatus.RECONCILE_REQUIRED,
        error_detail="needs review",
    )
    OutboxRepository(ledger_db).enqueue(
        idempotency_key="reset-outbox-1",
        job_type=OutboxJobType.DELIST,
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        listing_id=listing.listing_id,
    )
    BandRotationRepository(ledger_db).create_rotation(sku.sku_id)
    CheckpointRepository(ledger_db).upsert_checkpoint("reset-test")

    photo = _write_photo(tmp_path / "original.jpg")
    secret_file = tmp_path / "security" / "secrets.json"
    secret_file.parent.mkdir()
    secret_contents = b'{"version":1,"values":{"test-key":"encrypted"}}'
    secret_file.write_bytes(secret_contents)
    profile_files = tuple(
        tmp_path / "profiles" / channel / account / "Default" / "Cookies"
        for channel, account in (
            ("bunjang", "default"),
            ("fruits", "default"),
            ("band", "default"),
            ("band", "slot2"),
        )
    )
    for index, profile_file in enumerate(profile_files):
        profile_file.parent.mkdir(parents=True)
        profile_file.write_bytes(f"chrome-session-{index}".encode())

    with ledger_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO api_usage_log (
                usage_id, week_key_kst, bucket, role, requested_model,
                budget_mode, settlement_status, actual_micro_usd, created_at
            ) VALUES ('usage-reset', '2026-W49', 'ops', 'writing', 'test/model',
                      'NORMAL', 'SETTLED', 1234, '2026-12-04T00:00:00+09:00');
            """
        )

    counts = runtime.reset_inventory_ledger()

    assert counts["skus"] == 1
    assert counts["channel_listings"] == 1
    assert counts["outbox_jobs"] == 1
    assert counts["band_rotation_state"] == 1
    assert counts["scheduler_checkpoints"] == 1
    with ledger_db.read_connection() as conn:
        for table in (
            "skus",
            "channel_listings",
            "outbox_jobs",
            "band_rotation_state",
            "sku_media",
            "sku_embeddings",
            "sku_events",
            "scheduler_checkpoints",
        ):
            assert conn.execute(f"SELECT COUNT(*) FROM {table};").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM api_usage_log;").fetchone()[0] == 1
    assert secret_file.read_bytes() == secret_contents
    assert [item.read_bytes() for item in profile_files] == [
        f"chrome-session-{index}".encode() for index in range(4)
    ]
    assert photo.is_file()


def test_settings_inventory_reset_confirmation_cancel_and_approve(
    qapp: object,
    tmp_path: Path,
    monkeypatch: object,
) -> None:
    storage = StorageConfig.load(app_root=tmp_path)
    calls: list[dict[str, int]] = []
    settings = SettingsView(
        storage,
        SimpleNamespace(get=lambda _key: ""),  # type: ignore[arg-type]
        reset_ledger_command=lambda: calls.append({"skus": 0}) or {"skus": 0},
    )
    confirmations: list[tuple[object, ...]] = []

    def answer_no(*args: object, **kwargs: object) -> QMessageBox.StandardButton:
        confirmations.append(args)
        assert kwargs == {}
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "question", answer_no)  # type: ignore[attr-defined]
    settings.reset_inventory_button.click()
    assert calls == []
    assert confirmations[0][-1] == QMessageBox.StandardButton.No

    monkeypatch.setattr(  # type: ignore[attr-defined]
        QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    emitted: list[object] = []
    settings.inventory_ledger_reset.connect(emitted.append)
    settings.reset_inventory_button.click()

    assert len(confirmations) == 1
    assert calls == [{"skus": 0}]
    assert emitted == [{"skus": 0}]
    settings.close()
    _ = qapp

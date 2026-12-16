"""Tests for Patch 27 G: Drive backup mirroring and 30-day cold media archival."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from PIL import Image

from nnos.gpu.shot_and_rag import EmbeddingRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.db import DatabaseRegistry
from nnos.v3_server.notifications import NotificationStore
from nnos.v3_server.scheduler import MaintenanceScheduler
from nnos.v3_server.security import AuthRateLimiter

KST = timezone(timedelta(hours=9))


def test_settings_env_override_for_gdrive_backup_and_archive(monkeypatch, tmp_path: Path) -> None:
    b_dir = tmp_path / "NNOS_Backups"
    a_dir = tmp_path / "NNOS_Archive"
    monkeypatch.setenv("NNOS_GDRIVE_BACKUP_DIR", str(b_dir))
    monkeypatch.setenv("NNOS_GDRIVE_ARCHIVE_DIR", str(a_dir))
    monkeypatch.setenv("NNOS_COLD_ARCHIVE_DAYS", "45")
    settings = ServerSettings.from_env()
    assert settings.backup_mirror_dir == b_dir
    assert settings.archive_mirror_dir == a_dir
    assert settings.cold_archive_after_days == 45


def test_scheduler_backup_mirror_and_cold_archive(tmp_path: Path) -> None:
    store_dir = tmp_path / "data_nn"
    backup_mirror = tmp_path / "G_Backups"
    archive_mirror = tmp_path / "G_Archive"
    (store_dir / "ledger").mkdir(parents=True)

    ledger = LedgerDatabase(store_dir / "ledger" / "nnos.sqlite3")
    sold_old = (datetime.now(KST) - timedelta(days=40)).isoformat(timespec="seconds")
    now_iso = datetime.now(KST).isoformat(timespec="seconds")
    hot_dir = store_dir / "hot_media" / "NN-OLD"
    hot_dir.mkdir(parents=True)
    orig_img = hot_dir / "front.jpg"
    Image.new("RGB", (64, 64), (10, 20, 30)).save(orig_img)

    with ledger.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, title, brand, category, state,
                base_list_price_krw, sourcing_cost_krw, final_sold_price, sold_channel,
                sold_at, attributes_json, sourced_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "sku-old",
                "NN-OLD",
                "uid-old",
                "Vintage Jacket",
                "NIKE",
                "OUTER",
                "SOLD",
                30000,
                5000,
                30000,
                "band",
                sold_old,
                "{}",
                sold_old,
                now_iso,
            ),
        )
        conn.execute(
            """
            INSERT INTO sku_media (
                media_id, sku_id, shot_type, media_role, is_primary,
                original_path, original_sha256, storage_tier, sort_order, created_at
            ) VALUES (?, ?, 'FRONT', 'ORIGINAL', 1, ?, ?, 'HOT_SSD', 0, ?);
            """,
            ("med-1", "sku-old", str(orig_img), "0" * 64, sold_old),
        )
    EmbeddingRepository(ledger).save_embedding(
        "sku-old",
        model_id="siglip_so400m",
        front_embedding_f16=b"\x00\x3c" * 4,
    )
    ledger.close()

    settings = ServerSettings(
        env="test",
        dry_run=False,
        backup_mirror_dir=backup_mirror,
        archive_mirror_dir=archive_mirror,
        cold_archive_after_days=30,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="나인티나인",
                data_dir=store_dir,
            )
        },
    )
    reg = DatabaseRegistry(settings.stores)
    sched = MaintenanceScheduler(
        settings,
        reg,
        AuthRateLimiter(),
        NotificationStore(tmp_path / "state" / "notif.json"),
    )

    backup_res = sched.run_all_backups_now()
    assert backup_res["ok"] is True
    mirrored = backup_res["stores"]["ninety_nine"]["mirrored_path"]
    assert mirrored and Path(mirrored).is_file()

    archive_res = sched.run_cold_archive_now()
    assert archive_res["ok"] is True
    assert archive_res["archived_total"] == 1
    assert list((archive_mirror / "ninety_nine").rglob("*.zip"))

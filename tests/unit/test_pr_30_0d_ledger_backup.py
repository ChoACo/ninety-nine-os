from __future__ import annotations

import gzip
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.config.paths import StorageConfig
from nnos.domain.entities import KST
from nnos.hud.views.settings_view import SettingsView
from nnos.ledger.backup_service import LedgerBackupService


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-0d-tests"])


class _MemorySecureStore:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    def get(self, key: str) -> str:
        return self.values.get(key, "")

    def set(self, key: str, value: str) -> None:
        if value:
            self.values[key] = value
        else:
            self.values.pop(key, None)


def _wal_database(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("CREATE TABLE ledger (id INTEGER PRIMARY KEY, title TEXT)")
        connection.executemany(
            "INSERT INTO ledger(title) VALUES (?)", [("원장 행 1",), ("원장 행 2",)]
        )


def test_online_wal_snapshot_is_gzipped_and_integrity_checked(tmp_path: Path) -> None:
    db_path = tmp_path / "nnos.sqlite3"
    _wal_database(db_path)
    target = tmp_path / "drive"

    result = LedgerBackupService.create_backup(
        db_path,
        store_id="ninety_nine",
        target_root=target,
        fallback_root=tmp_path / "fallback",
    )

    assert result.integrity_ok
    assert not result.used_fallback
    assert result.backup_path.parent == target / "ninety_nine"
    with gzip.open(result.backup_path, "rb") as compressed:
        snapshot = tmp_path / "restored.sqlite3"
        snapshot.write_bytes(compressed.read())
    with sqlite3.connect(snapshot) as connection:
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert connection.execute("SELECT title FROM ledger ORDER BY id").fetchall() == [
            ("원장 행 1",),
            ("원장 행 2",),
        ]
    assert result.size_bytes == result.backup_path.stat().st_size
    assert len(result.sha256) == 64


@pytest.mark.parametrize("configured", [None, "missing"])
def test_backup_uses_local_fallback_when_drive_is_not_available(
    tmp_path: Path, configured: str | None
) -> None:
    db_path = tmp_path / "nnos.sqlite3"
    _wal_database(db_path)
    fallback = tmp_path / "fallback"
    if configured:
        unavailable_parent = tmp_path / "not-a-directory"
        unavailable_parent.write_text("not a directory", encoding="utf-8")
        target = unavailable_parent / "drive"
    else:
        target = None

    result = LedgerBackupService.create_backup(
        db_path,
        store_id="damine",
        target_root=target,
        fallback_root=fallback,
    )

    assert result.used_fallback
    assert result.backup_path.parent == fallback / "damine"


def test_backup_prunes_only_old_files_for_same_store(tmp_path: Path) -> None:
    db_path = tmp_path / "nnos.sqlite3"
    _wal_database(db_path)
    target = tmp_path / "drive"
    store_dir = target / "ninety_nine"
    store_dir.mkdir(parents=True)
    old_paths = [
        store_dir / f"ninety_nine_nnos_2024010{index}_000000.sqlite3.gz"
        for index in range(1, 4)
    ]
    for index, path in enumerate(old_paths):
        path.write_bytes(b"old")
        os.utime(path, (1_700_000_000 + index, 1_700_000_000 + index))
    other_store_file = store_dir / "damine_nnos_20240101_000000.sqlite3.gz"
    other_store_file.write_bytes(b"preserve")

    result = LedgerBackupService.create_backup(
        db_path,
        store_id="ninety_nine",
        target_root=target,
        fallback_root=tmp_path / "fallback",
        retention_count=2,
    )

    assert result.pruned_count == 2
    remaining = list(store_dir.glob("ninety_nine_nnos_*.sqlite3.gz"))
    assert len(remaining) == 2
    assert result.backup_path in remaining
    assert other_store_file.read_bytes() == b"preserve"


def test_run_daily_if_due_skips_a_second_backup_on_same_kst_day(
    tmp_path: Path,
) -> None:
    db_path = tmp_path / "nnos.sqlite3"
    _wal_database(db_path)
    now = datetime.now(KST)
    arguments = {
        "store_id": "ninety_nine",
        "target_root": None,
        "fallback_root": tmp_path / "fallback",
        "now": now,
    }

    first = LedgerBackupService.run_daily_if_due(db_path, **arguments)
    second = LedgerBackupService.run_daily_if_due(db_path, **arguments)

    assert first is not None
    assert second is None


def test_settings_persist_backup_folder_and_request_immediate_backup(
    qapp: QApplication, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = _MemorySecureStore()
    settings = SettingsView(
        StorageConfig.load(app_root=tmp_path),
        store,  # type: ignore[arg-type]
        store_id="damine",
    )
    emitted: list[bool] = []
    settings.db_backup_requested.connect(emitted.append)
    monkeypatch.setattr(
        "nnos.hud.views.settings_view.QFileDialog.getExistingDirectory",
        lambda *_args: str(tmp_path / "Google Drive"),
    )

    settings.db_backup_browse_button.click()
    settings.db_backup_now_button.click()

    assert store.get("db_backup_dir") == str(tmp_path / "Google Drive")
    assert store.get("db_backup_enabled") != "false"
    assert emitted == [True]
    settings.close()
    _ = qapp

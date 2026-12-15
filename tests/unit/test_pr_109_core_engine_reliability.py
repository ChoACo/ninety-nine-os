"""Unit tests for PR-109: SQLite backup integrity verifier & structured exception visibility."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from nnos.ledger.backup_verifier import verify_sqlite_backup


def test_verify_sqlite_backup_passes_valid_database(tmp_path: Path) -> None:
    db_file = tmp_path / "nnos_20261215.sqlite3"
    conn = sqlite3.connect(str(db_file))
    conn.execute("CREATE TABLE skus (sku_id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO skus VALUES ('SKU-1'), ('SKU-2')")
    conn.execute("CREATE TABLE channel_listings (listing_id TEXT PRIMARY KEY)")
    conn.execute("INSERT INTO channel_listings VALUES ('L-1')")
    conn.commit()
    conn.close()

    res = verify_sqlite_backup(db_file)
    assert res["ok"] is True
    assert res["quick_check"] == "ok"
    assert res["tables"]["skus"] == 2
    assert res["tables"]["channel_listings"] == 1
    assert res["size_bytes"] > 0


def test_verify_sqlite_backup_rejects_corrupted_and_missing_files(tmp_path: Path) -> None:
    missing = verify_sqlite_backup(tmp_path / "missing.sqlite3")
    assert missing["ok"] is False
    assert missing["quick_check"] == "missing"

    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"NOT A VALID SQLITE DATABASE HEADER" * 100)
    res = verify_sqlite_backup(corrupt)
    assert res["ok"] is False

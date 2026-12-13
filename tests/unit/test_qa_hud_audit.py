"""Tests for the read-only HUD QA auditor."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication, QMainWindow, QPushButton, QTableWidget

from scripts.qa_hud_audit import (
    audit_database,
    create_snapshot,
    duplicate_buttons,
    inspect_widget_tree,
    write_reports,
)


def _make_audit_db(path: Path) -> None:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE skus (
            sku_id TEXT PRIMARY KEY, sku_code TEXT, title TEXT, brand TEXT,
            state TEXT, attributes_json TEXT DEFAULT '{}'
        );
        CREATE TABLE sku_media (media_id TEXT PRIMARY KEY, sku_id TEXT);
        CREATE TABLE channel_listings (
            listing_id TEXT PRIMARY KEY, sku_id TEXT, channel_code TEXT,
            listing_status TEXT, remote_listing_id TEXT, last_synced_at TEXT,
            error_detail TEXT DEFAULT '', channel_payload_json TEXT DEFAULT '{}',
            updated_at TEXT DEFAULT ''
        );
        CREATE TABLE band_market_posts (
            post_uid TEXT PRIMARY KEY, is_own_post INTEGER, posted_at TEXT,
            brand TEXT, body_text TEXT
        );
        CREATE TABLE band_rotation_state (
            sku_id TEXT PRIMARY KEY, rotation_status TEXT, last_posted_at TEXT,
            highest_bid_krw INTEGER
        );
        CREATE TABLE outbox_jobs (
            job_id TEXT PRIMARY KEY, sku_id TEXT, listing_id TEXT, channel_code TEXT,
            job_type TEXT, status TEXT, last_error TEXT
        );
        INSERT INTO skus VALUES ('s1', 'PID-1', 'Coat', 'BrandA', 'SOLD', '{}');
        INSERT INTO skus VALUES ('s2', 'PID-2', 'Jacket', 'BrandB', 'LISTED', '{}');
        INSERT INTO skus VALUES ('s3', 'PID-3', 'No Photo', 'BrandC', 'ANALYZED', '{}');
        INSERT INTO sku_media VALUES ('m1', 's1');
        INSERT INTO channel_listings VALUES
            ('l1', 's1', 'bunjang', 'ACTIVE', 'remote-1', NULL, '', '{}', '');
        INSERT INTO band_market_posts VALUES
            ('p1', 1, '2026-12-01T12:00:00+00:00', 'BrandA', 'PID-1 Coat');
        INSERT INTO band_rotation_state VALUES ('s2', 'SCHEDULED', '2026-01-01', NULL);
        """
    )
    connection.commit()
    connection.close()


def test_audit_database_reports_ledger_and_channeling_issues(tmp_path: Path) -> None:
    database = tmp_path / "ledger.sqlite3"
    _make_audit_db(database)

    report = audit_database(database, now=datetime(2026, 12, 13, tzinfo=UTC))

    assert report["sku_state_counts"] == {"ANALYZED": 1, "LISTED": 1, "SOLD": 1}
    assert report["inventory_sold_mixed_in_count"] == 1
    assert report["missing_photo_sku_count"] == 2
    assert report["bunjang"]["listed_without_active"] == 1
    assert report["bunjang"]["sold_with_active_double_sale_risk"] == 1
    assert report["band"]["own_posts"]["total"] == 1
    assert report["band"]["unlinked_own_posts"] == 1
    assert report["exceptions"]["unprocessed_count"] == 0
    assert report["integrity"]["quick_check"] == "ok"


def test_snapshot_uses_backup_without_modifying_source(tmp_path: Path) -> None:
    source = tmp_path / "source.sqlite3"
    destination = tmp_path / "copy" / "snapshot.sqlite3"
    _make_audit_db(source)
    before = hashlib.sha256(source.read_bytes()).hexdigest()

    create_snapshot(source, destination)

    after = hashlib.sha256(source.read_bytes()).hexdigest()
    assert before == after
    assert audit_database(destination)["sku_total"] == 3


def test_widget_tree_finds_duplicate_labels_and_truncation() -> None:
    app = QApplication.instance() or QApplication(["test-qa-audit"])
    first = QMainWindow()
    button = QPushButton("同名 버튼")
    button.setFixedWidth(12)
    first.setCentralWidget(button)
    first.resize(80, 40)
    first.show()
    app.processEvents()
    first_result = inspect_widget_tree(first)

    second = QMainWindow()
    table = QTableWidget(1, 2)
    table.setHorizontalHeaderLabels(["상품명", "판매상태"])
    table.setColumnWidth(0, 8)
    table.setColumnWidth(1, 8)
    second.setCentralWidget(table)
    second.resize(100, 80)
    second.show()
    app.processEvents()
    second_result = inspect_widget_tree(second)

    duplicates = duplicate_buttons(
        {"one": first_result, "two": {**second_result, "visible_buttons": ["同名 버튼"]}}
    )
    assert duplicates["同名 버튼"] == ["one", "two"]
    assert first_result["truncated_controls"]
    assert second_result["tables"][0]["headers"] == ["상품명", "판매상태"]
    assert second_result["tables"][0]["truncated_columns"]
    first.close()
    second.close()


def test_report_and_summary_are_written(tmp_path: Path) -> None:
    report = {
        "store": "ninety_nine",
        "generated_at": "2026-12-13T00:00:00+00:00",
        "performance": {
            "bootstrap_ms": 10,
            "window_init_ms": 20,
            "shutdown_ms": 3,
            "screenshot_count": 0,
        },
        "views": {},
        "database": {
            "sku_total": 0,
            "missing_photo_sku_count": 0,
            "exceptions": {"unprocessed_count": 0},
        },
        "summary": {
            "criteria": [{"criterion": "테스트", "status": "PASS"}],
            "priority_issues": [],
            "fail_count": 0,
        },
    }

    json_path, markdown_path = write_reports(report, tmp_path / "reports")

    loaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert loaded["store"] == "ninety_nine"
    assert "| 테스트 | **PASS** |" in markdown_path.read_text(encoding="utf-8")

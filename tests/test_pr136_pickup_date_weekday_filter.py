"""PR-136 tests: Pickup 30d period, exact target_date query, and Date/Weekday Strip UI."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from nnos.ledger.mobile_pickup_repo import list_sold_pickup_items, resolve_period_start_date

REPO_ROOT = Path(__file__).resolve().parents[1]
KST = timezone(timedelta(hours=9))


class _MiniPickupDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        with self.write_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE skus (
                    sku_id TEXT PRIMARY KEY,
                    sku_code TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    size TEXT NOT NULL DEFAULT 'Free',
                    status TEXT NOT NULL DEFAULT 'SOLD',
                    sold_channel TEXT NOT NULL DEFAULT 'band',
                    sold_reference_url TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE sku_media (
                    media_id TEXT PRIMARY KEY,
                    sku_id TEXT NOT NULL,
                    studio_path TEXT NOT NULL DEFAULT '',
                    original_path TEXT NOT NULL DEFAULT '',
                    is_primary INTEGER NOT NULL DEFAULT 1,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE cross_channel_links (
                    sku_id TEXT NOT NULL,
                    channel_code TEXT NOT NULL,
                    remote_pid TEXT NOT NULL
                );
                CREATE TABLE sale_outcomes (
                    sku_id TEXT NOT NULL,
                    channel_code TEXT NOT NULL DEFAULT 'band',
                    final_sold_price_krw INTEGER NOT NULL DEFAULT 0,
                    sold_at TEXT NOT NULL DEFAULT '',
                    notes TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    size TEXT NOT NULL DEFAULT 'Free'
                );
                CREATE TABLE band_ledger_posts (
                    band_pid TEXT PRIMARY KEY,
                    post_url TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    size TEXT NOT NULL DEFAULT 'Free',
                    list_price_krw INTEGER NOT NULL DEFAULT 0,
                    sold_price_krw INTEGER,
                    post_status TEXT NOT NULL DEFAULT 'SOLD',
                    buyer_name TEXT NOT NULL DEFAULT '',
                    winning_comment TEXT NOT NULL DEFAULT '',
                    comments_summary TEXT NOT NULL DEFAULT '',
                    thumbnail_path TEXT NOT NULL DEFAULT '',
                    photo_urls_json TEXT NOT NULL DEFAULT '[]',
                    posted_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE mobile_pickup_marks (
                    channel_code TEXT NOT NULL,
                    item_key TEXT NOT NULL,
                    picked_up INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (channel_code, item_key)
                );
                """
            )

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_connection(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def test_30d_period_and_exact_target_date_query(tmp_path: Path) -> None:
    now = datetime(2026, 12, 15, 23, 30, tzinfo=KST)
    assert resolve_period_start_date("30d", now) == "2026-11-16"

    db = _MiniPickupDb(tmp_path / "pickup.db")
    with db.write_connection() as conn:
        conn.executemany(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_url, title, sold_price_krw, post_status, posted_at, updated_at
            ) VALUES (?, ?, ?, 10000, 'SOLD', ?, ?);
            """,
            [
                (
                    "p_dec15",
                    "https://band.us/1",
                    "12월15일 상품",
                    "2026-12-15T12:00:00+09:00",
                    "2026-12-15T12:00:00+09:00",
                ),
                (
                    "p_dec12",
                    "https://band.us/2",
                    "12월12일 상품",
                    "2026-12-12T12:00:00+09:00",
                    "2026-12-15T12:00:00+09:00",
                ),
                (
                    "p_nov20",
                    "https://band.us/3",
                    "11월20일 상품",
                    "2026-11-20T12:00:00+09:00",
                    "2026-12-15T12:00:00+09:00",
                ),
            ],
        )

    res_30d = list_sold_pickup_items(
        db, store_id="damine", channel="band", period="30d", captured_at=now
    )
    assert len(res_30d["items"]) == 3

    res_exact = list_sold_pickup_items(
        db,
        store_id="damine",
        channel="band",
        period="7d",
        target_date="2026-12-12",
        captured_at=now,
    )
    assert [it["item_key"] for it in res_exact["items"]] == ["p_dec12"]

    with pytest.raises(ValueError):
        list_sold_pickup_items(db, store_id="damine", target_date="not-a-date", captured_at=now)


def test_pickup_date_weekday_strip_assets_wired() -> None:
    html = (REPO_ROOT / "src/nnos/hub/web/pickup/index.html").read_text(encoding="utf-8")
    assert 'id="dateStripCard"' in html

    js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    assert "function renderDateStrip()" in js
    assert "function getDateScopedItems()" in js
    assert "KO_WEEKDAYS" in js
    assert 'id="customDateInput"' in js

    css = (REPO_ROOT / "src/nnos/hub/web/shared/layout.css").read_text(encoding="utf-8")
    assert ".date-strip-card" in css
    assert ".date-pill.active" in css
    assert ".date-pill.is-sat" in css
    assert ".date-pill.is-sun" in css

    sw = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-k";' in sw

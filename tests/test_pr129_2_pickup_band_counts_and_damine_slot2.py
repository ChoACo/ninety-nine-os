"""PR-129.2 tests: Band pickup updated_at inclusion, exact COUNT(*), Damine slot2 & HUD progress."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nnos.ledger.mobile_band_repo import read_band_monitor_snapshot
from nnos.ledger.mobile_pickup_repo import list_sold_pickup_items

KST = timezone(timedelta(hours=9))
REPO_ROOT = Path(__file__).resolve().parents[1]


class _TempDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        with self.write_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE skus (
                    sku_id TEXT PRIMARY KEY,
                    sku_code TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    brand TEXT DEFAULT '',
                    size TEXT DEFAULT 'Free',
                    sold_channel TEXT DEFAULT '',
                    sold_reference_url TEXT DEFAULT ''
                );
                CREATE TABLE sku_media (
                    sku_id TEXT,
                    studio_path TEXT DEFAULT '',
                    original_path TEXT DEFAULT '',
                    is_primary INTEGER DEFAULT 0,
                    sort_order INTEGER DEFAULT 0,
                    created_at TEXT DEFAULT ''
                );
                CREATE TABLE cross_channel_links (
                    link_id TEXT PRIMARY KEY,
                    sku_id TEXT,
                    channel_code TEXT,
                    remote_pid TEXT
                );
                CREATE TABLE sale_outcomes (
                    sku_id TEXT,
                    channel_code TEXT,
                    final_sold_price_krw INTEGER,
                    sold_at TEXT,
                    notes TEXT DEFAULT '',
                    brand TEXT DEFAULT '',
                    size TEXT DEFAULT 'Free'
                );
                CREATE TABLE band_ledger_posts (
                    band_pid TEXT PRIMARY KEY,
                    post_url TEXT DEFAULT '',
                    account_id TEXT DEFAULT 'default',
                    title TEXT DEFAULT '',
                    brand TEXT DEFAULT '',
                    size TEXT DEFAULT 'Free',
                    list_price_krw INTEGER DEFAULT 0,
                    sold_price_krw INTEGER,
                    post_status TEXT DEFAULT 'ACTIVE',
                    comment_count INTEGER DEFAULT 0,
                    winning_comment TEXT DEFAULT '',
                    buyer_name TEXT DEFAULT '',
                    comments_summary TEXT DEFAULT '',
                    thumbnail_path TEXT DEFAULT '',
                    photo_urls_json TEXT DEFAULT '[]',
                    posted_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                );
                CREATE TABLE channel_listings (
                    listing_id TEXT PRIMARY KEY,
                    sku_id TEXT,
                    channel_code TEXT,
                    account_id TEXT DEFAULT 'default',
                    listing_status TEXT DEFAULT 'ACTIVE',
                    listed_price_krw INTEGER DEFAULT 0,
                    remote_url TEXT DEFAULT '',
                    channel_payload_json TEXT DEFAULT '{}',
                    published_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
                );
                CREATE TABLE band_rotation_state (
                    sku_id TEXT PRIMARY KEY,
                    rotation_status TEXT DEFAULT ''
                );
                CREATE TABLE scheduler_checkpoints (
                    task_key TEXT PRIMARY KEY,
                    last_status TEXT DEFAULT '',
                    last_summary TEXT DEFAULT '',
                    last_succeeded_at TEXT DEFAULT '',
                    updated_at TEXT DEFAULT ''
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


def test_pickup_includes_old_band_post_sold_today(tmp_path: Path) -> None:
    db = _TempDb(tmp_path / "test.db")
    with db.write_connection() as conn:
        conn.execute(
            "INSERT INTO skus (sku_id, sku_code, title) VALUES ('sku-1', '1001', '폴로 니트');"
        )
        conn.execute(
            "INSERT INTO cross_channel_links (link_id, sku_id, channel_code, remote_pid) "
            "VALUES ('l1', 'sku-1', 'BAND', 'bp-old-1');"
        )
        conn.execute(
            "INSERT INTO sale_outcomes (sku_id, channel_code, final_sold_price_krw, sold_at) "
            "VALUES ('sku-1', 'band', 12000, '2026-12-15T21:51:00+09:00');"
        )
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_url, title, sold_price_krw, post_status,
                buyer_name, posted_at, updated_at
            ) VALUES (?, ?, ?, ?, 'SOLD', ?, ?, ?);
            """,
            (
                "bp-old-1",
                "https://band.us/band/1/post/1",
                "15일전 올린 오늘 팔린 상품",
                12000,
                "루이",
                "2026-11-30T10:00:00+09:00",
                "2026-12-15T21:51:00+09:00",
            ),
        )
        # Old post touched by today's 30-day scan (updated_at=today, no sale_outcomes)
        # must NOT leak into "today" or "7d" filters!
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_url, title, sold_price_krw, post_status,
                buyer_name, posted_at, updated_at
            ) VALUES (?, ?, ?, ?, 'SOLD', ?, ?, ?);
            """,
            (
                "bp-old-rescanned",
                "https://band.us/band/1/post/2",
                "15일전 판매 스캔갱신 상품",
                15000,
                "케인",
                "2026-11-30T10:00:00+09:00",
                "2026-12-15T22:00:00+09:00",
            ),
        )

    now = datetime(2026, 12, 15, 22, 0, tzinfo=KST)
    res_7d = list_sold_pickup_items(
        db, store_id="damine", channel="band", period="7d", captured_at=now
    )
    assert res_7d["total_count"] == 1
    assert res_7d["items"][0]["item_key"] == "bp-old-1"
    assert res_7d["items"][0]["buyer_nickname"] == "루이"

    res_today = list_sold_pickup_items(
        db, store_id="damine", channel="band", period="today", captured_at=now
    )
    assert res_today["total_count"] == 1
    assert res_today["items"][0]["item_key"] == "bp-old-1"


def test_band_overview_counts_are_not_truncated_by_limit(tmp_path: Path) -> None:
    db = _TempDb(tmp_path / "band_counts.db")
    with db.write_connection() as conn:
        for i in range(55):
            conn.execute(
                """
                INSERT INTO band_ledger_posts (band_pid, title, post_status, posted_at, updated_at)
                VALUES (?, ?, 'ACTIVE', '2026-12-14T10:00:00+09:00', '2026-12-14T10:00:00+09:00');
                """,
                (f"act-{i}", f"활성 {i}"),
            )
        for i in range(52):
            conn.execute(
                """
                INSERT INTO band_ledger_posts (
                    band_pid, title, sold_price_krw, post_status, posted_at, updated_at
                ) VALUES (
                    ?, ?, 5000, 'SOLD', '2026-11-25T10:00:00+09:00', '2026-12-15T21:50:00+09:00'
                );
                """,
                (f"sold-{i}", f"판매 {i}"),
            )

    now = datetime(2026, 12, 15, 22, 0, tzinfo=KST)
    snap = read_band_monitor_snapshot(
        db, store_id="ninety_nine", limit_per_bucket=40, captured_at=now
    )
    assert len(snap["active_posts"]) == 40
    assert len(snap["sold_posts"]) == 40
    assert snap["counts"]["active"] == 55
    assert snap["counts"]["sold_14d"] == 52


def test_damine_slot2_and_hud_progress_and_arch_doc() -> None:
    daemon_py = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    arch_md = (REPO_ROOT / "ARCHITECTURE.md").read_text(encoding="utf-8")

    assert '("default",) if store_id == "damine"' not in daemon_py
    assert 'if resolved_sid == "damine"' not in daemon_py
    assert "progress_current" in admin_js
    assert "다미네 계정 1 (단일)" not in admin_js
    assert "cleanup_band_sold_bunjang_after_grace" in arch_md

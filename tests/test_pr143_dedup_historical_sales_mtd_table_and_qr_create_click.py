"""PR-143 tests: historical sales dedup, MTD daily sales table, and Naver QR create click."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from nnos.hub.band_remote_login import BandRemoteLoginManager
from nnos.ledger.dashboard_telemetry_repo import read_daily_platform_sales
from nnos.ledger.hub_sync_repo import (
    cleanup_ghost_bunjang_sold_skus,
    deduplicate_historical_sale_records,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeDB:
    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def write_transaction(self):
        conn = self._conn

        class _Ctx:
            def __enter__(self):
                return conn

            def __exit__(self, exc_type, exc, tb):
                if exc_type is None:
                    conn.commit()
                else:
                    conn.rollback()
                return False

        return _Ctx()


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.executescript(
        """
        CREATE TABLE skus (
            sku_id TEXT PRIMARY KEY,
            state TEXT,
            sold_channel TEXT,
            title TEXT,
            brand TEXT,
            category TEXT,
            size TEXT,
            final_sold_price INTEGER DEFAULT 0,
            base_list_price_krw INTEGER DEFAULT 0,
            sold_at TEXT,
            attributes_json TEXT DEFAULT '{}',
            updated_at TEXT
        );
        CREATE TABLE channel_listings (
            listing_id TEXT PRIMARY KEY,
            sku_id TEXT,
            channel_code TEXT,
            remote_listing_id TEXT,
            remote_status TEXT,
            channel_payload_json TEXT DEFAULT '{}',
            updated_at TEXT
        );
        CREATE TABLE sku_media (
            media_id TEXT PRIMARY KEY,
            sku_id TEXT
        );
        CREATE TABLE cross_channel_links (
            link_id TEXT PRIMARY KEY,
            sku_id TEXT
        );
        CREATE TABLE sale_outcomes (
            outcome_id TEXT PRIMARY KEY,
            sku_id TEXT,
            channel_code TEXT,
            final_sold_price_krw INTEGER,
            sold_at TEXT,
            source TEXT
        );
        CREATE TABLE historical_sale_records (
            record_id TEXT PRIMARY KEY,
            external_order_id TEXT NOT NULL,
            remote_listing_id TEXT,
            channel_code TEXT NOT NULL,
            raw_title TEXT,
            brand TEXT,
            category TEXT,
            size TEXT,
            market_tier TEXT,
            garment_season TEXT,
            sold_price_krw INTEGER NOT NULL,
            sold_at TEXT NOT NULL,
            sold_month INTEGER,
            source TEXT NOT NULL,
            imported_at TEXT NOT NULL,
            UNIQUE(channel_code, external_order_id)
        );
        CREATE TABLE band_ledger_posts (
            band_post_id TEXT PRIMARY KEY,
            status TEXT,
            price_krw INTEGER,
            posted_at TEXT,
            updated_at TEXT
        );
        """
    )


def test_deduplicate_historical_sale_records_removes_exact_bunjang_sync_migrated_dups() -> None:
    conn = sqlite3.connect(":memory:")
    _init_schema(conn)
    db = _FakeDB(conn)

    seed_src = "BUNJANG_SETTLEMENT_AND_SHOP_HISTORY_SEED"
    shop_src = "BUNJANG_SHOP_HISTORY_SEED"
    mig_src = "BUNJANG_SYNC_MIGRATED"
    seed_rows = [
        ("r1", "seed-451925476", "451925476", "유니클로", 7000, "2026-12-01", seed_src),
        ("r2", "ghost-pid-451925476", "451925476", "유니클로", 7000, "2026-12-01", mig_src),
        ("r3", "seed-455918701", "455918701", "내셔널", 11000, "2026-12-02", seed_src),
        ("r4", "ghost-pid-455918701", "455918701", "내셔널", 11000, "2026-12-02", mig_src),
        ("r5", "seed-455891410", "455891410", "노스페이스", 96000, "2026-12-02", seed_src),
        ("r6", "ghost-pid-455891410", "455891410", "노스페이스", 96000, "2026-12-02", mig_src),
        ("r7", "seed-456817963", "456817963", "럭키슈에뜨", 35000, "2026-12-04", shop_src),
        ("r8", "ghost-pid-456817963", "456817963", "럭키슈에뜨", 35000, "2026-12-04", mig_src),
        ("r9", "seed-430604659", "430604659", "파렌하이트", 60000, "2026-12-04", seed_src),
        ("r10", "ghost-pid-430604659", "430604659", "파렌하이트", 60000, "2026-12-04", mig_src),
        ("r11", "ghost-pid-448117152", "448117152", "데상트", 5000, "2026-12-09", mig_src),
        ("r12", "ghost-pid-458185833", "458185833", "스파이더", 68000, "2026-12-12", mig_src),
    ]
    for rec_id, ext, pid, title, price, sold_day, src in seed_rows:
        sold_at = f"{sold_day}T10:00:00"
        conn.execute(
            """
            INSERT INTO historical_sale_records (
                record_id, external_order_id, remote_listing_id, channel_code,
                raw_title, brand, category, size, market_tier, garment_season,
                sold_price_krw, sold_at, sold_month, source, imported_at
            ) VALUES (?, ?, ?, 'BUNJANG', ?, '', '', '', 'MAINSTREAM', 'ALL_SEASON',
                      ?, ?, 12, ?, ?)
            """,
            (rec_id, ext, pid, title, price, sold_at, src, sold_at),
        )
    conn.execute(
        """
        INSERT INTO sale_outcomes (
            outcome_id, sku_id, channel_code, final_sold_price_krw, sold_at, source
        ) VALUES (
            'out1', 'sku_thyren', 'BUNJANG', 60000, '2026-12-14T15:00:00', 'MANUAL_CONFIRM'
        )
        """
    )
    conn.commit()

    removed = deduplicate_historical_sale_records(db)
    assert removed == 5

    # Idempotent on second run
    assert deduplicate_historical_sale_records(db) == 0

    rows = conn.execute(
        """
        SELECT remote_listing_id, sold_price_krw, source
        FROM historical_sale_records
        ORDER BY sold_at, remote_listing_id
        """
    ).fetchall()
    assert len(rows) == 7
    assert sum(int(r["sold_price_krw"]) for r in rows) == 282000

    # Original seed rows preserved over BUNJANG_SYNC_MIGRATED for all 5 duplicate PIDs
    by_pid = {str(r["remote_listing_id"]): str(r["source"]) for r in rows}
    assert by_pid["451925476"] == seed_src
    assert by_pid["455918701"] == seed_src
    assert by_pid["455891410"] == seed_src
    assert by_pid["456817963"] == shop_src
    assert by_pid["430604659"] == seed_src
    assert by_pid["448117152"] == mig_src
    assert by_pid["458185833"] == mig_src

    # MTD daily sales table (12/01 ~ 12/16) sums to exact 8건 · ₩342,000
    captured_at = datetime(2026, 12, 16, 1, 0, 0)
    daily = read_daily_platform_sales(conn, captured_at, days=captured_at.day)
    assert sum(d.bunjang_count for d in daily) == 8
    assert sum(d.bunjang_revenue_krw for d in daily) == 342000
    assert any(d.sale_date == "2026-12-01" for d in daily)


def test_cleanup_ghost_bunjang_sold_skus_skips_insert_when_pid_already_in_historical() -> None:
    conn = sqlite3.connect(":memory:")
    _init_schema(conn)
    db = _FakeDB(conn)

    conn.execute(
        """
        INSERT INTO historical_sale_records (
            record_id, external_order_id, remote_listing_id, channel_code,
            raw_title, brand, category, size, market_tier, garment_season,
            sold_price_krw, sold_at, sold_month, source, imported_at
        ) VALUES (
            'r1', 'seed-451925476', '451925476', 'BUNJANG',
            '유니클로', 'UNIQLO', '티셔츠', 'L', 'MAINSTREAM', 'ALL_SEASON',
            7000, '2026-12-01T10:00:00', 12,
            'BUNJANG_SETTLEMENT_AND_SHOP_HISTORY_SEED', '2026-12-01T10:00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO skus (
            sku_id, state, sold_channel, title, brand, category, size,
            final_sold_price, base_list_price_krw, sold_at, attributes_json, updated_at
        ) VALUES (
            'sku_ghost_1', 'SOLD', 'bunjang', '유니클로', 'UNIQLO', '티셔츠', 'L',
            7000, 7000, '2026-12-01T10:00:00', '{}', '2026-12-01T10:00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO channel_listings (
            listing_id, sku_id, channel_code, remote_listing_id,
            remote_status, channel_payload_json, updated_at
        ) VALUES (
            'cl_1', 'sku_ghost_1', 'bunjang', '451925476',
            'SOLD', '{}', '2026-12-01T10:00:00'
        )
        """
    )
    conn.execute(
        """
        INSERT INTO sale_outcomes (
            outcome_id, sku_id, channel_code, final_sold_price_krw, sold_at, source
        ) VALUES (
            'out_g1', 'sku_ghost_1', 'BUNJANG', 7000, '2026-12-01T10:00:00', 'BUNJANG_SYNC'
        )
        """
    )
    conn.commit()

    cleaned = cleanup_ghost_bunjang_sold_skus(db)
    assert cleaned == 1

    cnt = conn.execute(
        "SELECT COUNT(*) FROM historical_sale_records WHERE remote_listing_id = '451925476'"
    ).fetchone()[0]
    assert cnt == 1


def test_try_click_qr_create_button_clicks_naver_green_button() -> None:
    clicked: list[str] = []

    class _FakeLocator:
        def __init__(self, sel: str) -> None:
            self.sel = sel
            self.first = self

        def count(self) -> int:
            return 1 if self.sel == "button:has-text('QR 코드 만들기')" else 0

        def is_visible(self, timeout: int = 500) -> bool:
            return self.sel == "button:has-text('QR 코드 만들기')"

        def click(self, timeout: int = 1500) -> None:
            clicked.append(self.sel)

    class _FakePage:
        def locator(self, sel: str) -> _FakeLocator:
            return _FakeLocator(sel)

        def wait_for_timeout(self, ms: int) -> None:
            return None

    assert BandRemoteLoginManager._try_click_qr_create_button(_FakePage()) is True
    assert clicked == ["button:has-text('QR 코드 만들기')"]


def test_pr143_wiring_in_bootstrap_daemon_mission_control_and_dashboard() -> None:
    bootstrap_src = (REPO_ROOT / "src/nnos/bootstrap.py").read_text(encoding="utf-8")
    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    mc_src = (REPO_ROOT / "src/nnos/ledger/mission_control_repo.py").read_text(encoding="utf-8")
    dash_src = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(encoding="utf-8")
    login_src = (REPO_ROOT / "src/nnos/hub/band_remote_login.py").read_text(encoding="utf-8")

    assert "deduplicate_historical_sale_records(db)" in bootstrap_src
    assert "deduplicate_historical_sale_records(_rt.db)" in daemon_src
    assert "read_daily_platform_sales(conn, now, days=now.day)" in daemon_src
    assert "days=captured_at.day" in mc_src
    assert "📅 날짜별 플랫폼별 판매 · 실매출 (이번 달)" in dash_src
    assert "이번 달 {total_cnt:,}건 · ₩{total_rev:,}" in dash_src
    assert "def _try_click_qr_create_button(" in login_src

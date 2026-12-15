"""PR-141: Bunjang/Band sold separation, ghost SKU migration, Band QR auth & Main PC SSE link."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.hub_sync_repo import cleanup_ghost_bunjang_sold_skus

REPO_ROOT = Path(__file__).resolve().parents[1]


class _TestDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE skus (
                sku_id TEXT PRIMARY KEY,
                title TEXT,
                brand TEXT,
                category TEXT,
                size TEXT,
                state TEXT,
                sold_channel TEXT,
                final_sold_price INTEGER,
                base_list_price_krw INTEGER,
                sold_at TEXT,
                attributes_json TEXT DEFAULT '{}'
            );
            CREATE TABLE channel_listings (
                listing_id TEXT PRIMARY KEY,
                sku_id TEXT,
                channel_code TEXT,
                remote_listing_id TEXT,
                listing_status TEXT,
                channel_payload_json TEXT DEFAULT '{}'
            );
            CREATE TABLE sku_media (
                media_id TEXT PRIMARY KEY,
                sku_id TEXT,
                file_path TEXT
            );
            CREATE TABLE sale_outcomes (
                sku_id TEXT PRIMARY KEY,
                channel_code TEXT,
                final_sold_price_krw INTEGER,
                sold_at TEXT,
                source TEXT
            );
            CREATE TABLE cross_channel_links (
                sku_id TEXT,
                channel_code TEXT,
                remote_pid TEXT
            );
            CREATE TABLE historical_sale_records (
                record_id TEXT PRIMARY KEY,
                external_order_id TEXT NOT NULL,
                remote_listing_id TEXT NOT NULL DEFAULT '',
                channel_code TEXT NOT NULL DEFAULT 'BUNJANG',
                raw_title TEXT NOT NULL,
                brand TEXT NOT NULL DEFAULT '',
                category TEXT NOT NULL DEFAULT '',
                size TEXT NOT NULL DEFAULT '',
                market_tier TEXT NOT NULL DEFAULT 'MAINSTREAM',
                garment_season TEXT NOT NULL DEFAULT 'ALL_SEASON',
                sold_price_krw INTEGER NOT NULL,
                sold_at TEXT NOT NULL,
                sold_month INTEGER NOT NULL,
                source TEXT NOT NULL DEFAULT 'BUNJANG_HISTORY_SEED',
                imported_at TEXT NOT NULL,
                UNIQUE(channel_code, external_order_id, raw_title)
            );
            """
        )
        conn.commit()
        conn.close()

    @contextmanager
    def write_transaction(self):
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


def test_cleanup_ghost_bunjang_sold_skus_migrates_only_ghosts(tmp_path: Path) -> None:
    db = _TestDb(tmp_path / "ledger.db")
    with db.write_transaction() as conn:
        # 1. Ghost BUNJANG_SYNC SKU (no photo, no bunjang_registered_at) -> MUST be migrated
        conn.execute(
            "INSERT INTO skus VALUES "
            "('sku-ghost', '[M] 노르디스크 조거 팬츠', '', '팬츠', 'M', 'SOLD', 'bunjang', "
            "30000, 30000, '2026-10-12T12:00:00+09:00', '{}');"
        )
        conn.execute(
            "INSERT INTO channel_listings VALUES "
            "('lst-ghost', 'sku-ghost', 'bunjang', '428662400', 'SOLD_HERE', '{}');"
        )
        conn.execute(
            "INSERT INTO sale_outcomes VALUES "
            "('sku-ghost', 'bunjang', 30000, '2026-10-12T12:00:00+09:00', 'BUNJANG_SYNC');"
        )

        # 2. Real Bunjang-sold SKU (has photo + registered_at) -> MUST stay untouched
        conn.execute(
            "INSERT INTO skus VALUES "
            "('sku-real-bj', '[L] 나이키 후드', '나이키', '후드', 'L', 'SOLD', 'bunjang', "
            "35000, 35000, '2026-12-10T12:00:00+09:00', "
            "'{\"bunjang_registered_at\":\"2026-12-01\"}');"
        )
        conn.execute(
            "INSERT INTO channel_listings VALUES "
            "('lst-real-bj', 'sku-real-bj', 'bunjang', '455000001', 'SOLD_HERE', '{}');"
        )
        conn.execute(
            "INSERT INTO sku_media VALUES ('m-1', 'sku-real-bj', '/tmp/real.jpg');"
        )
        conn.execute(
            "INSERT INTO sale_outcomes VALUES "
            "('sku-real-bj', 'bunjang', 35000, '2026-12-10T12:00:00+09:00', 'BUNJANG_SYNC');"
        )

        # 3. Band-sold SKU with hidden Bunjang listing -> MUST stay untouched
        conn.execute(
            "INSERT INTO skus VALUES "
            "('sku-band', '[XL] 스파이더 후드티', 'SPYDER', '후드', 'XL', 'SOLD', 'band', "
            "6000, 41000, '2026-12-14T15:00:00+09:00', '{\"bunjang_hidden\":true}');"
        )
        conn.execute(
            "INSERT INTO channel_listings VALUES "
            "('lst-band', 'sku-band', 'bunjang', '455895900', 'DELISTED', '{}');"
        )

    cleaned = cleanup_ghost_bunjang_sold_skus(db)
    assert cleaned == 1

    with db.read_connection() as conn:
        sku_ids = {r["sku_id"] for r in conn.execute("SELECT sku_id FROM skus;").fetchall()}
        assert sku_ids == {"sku-real-bj", "sku-band"}
        hist = conn.execute(
            "SELECT remote_listing_id, sold_price_krw, sold_month FROM historical_sale_records;"
        ).fetchall()
        assert len(hist) == 1
        assert hist[0]["remote_listing_id"] == "428662400"
        assert hist[0]["sold_price_krw"] == 30000
        assert hist[0]["sold_month"] == 10


def test_workstation_persistent_sse_keeps_os_connected(tmp_path: Path) -> None:
    db = _TestDb(tmp_path / "ledger.db")
    runtime = SimpleNamespace(
        db=db,
        storage=SimpleNamespace(app_root=tmp_path),
        open_channel_login=lambda _ch, _act: "로그인됨",
    )
    stub_engine = SimpleNamespace(
        telemetry_status=lambda: {
            "state": "IDLE",
            "active_label": "",
            "last_summary": "",
            "paused": False,
        },
        recent_activity=lambda limit=12: [],
    )
    d = HeadlessHubDaemon(runtimes={"ninety_nine": runtime}, engines={"ninety_nine": stub_engine})
    assert d.get_live_ops_status("ninety_nine")["workstation"]["connected"] is False

    d.set_workstation_sse_delta(+1)
    # Simulate 500 seconds passing without any delta poll while SSE stays open
    d._workstation_state["last_seen_mono"] -= 500.0
    snap = d.get_live_ops_status("ninety_nine")
    assert snap["workstation"]["connected"] is True
    assert "상시 연결됨" in snap["workstation"]["mode_label"]

    d.set_workstation_sse_delta(-1)
    snap2 = d.get_live_ops_status("ninety_nine")
    assert snap2["workstation"]["connected"] is False


def test_source_wiring_for_bunjang_sold_separation_and_sse_header() -> None:
    inv_src = (REPO_ROOT / "src" / "nnos" / "ledger" / "inventory_matrix_repo.py").read_text(
        encoding="utf-8"
    )
    assert "LOWER(COALESCE(s.sold_channel, '')) = 'bunjang'" in inv_src

    sync_src = (REPO_ROOT / "src" / "nnos" / "services" / "bunjang" / "sync_mixin.py").read_text(
        encoding="utf-8"
    )
    assert "INSERT OR IGNORE INTO historical_sale_records" in sync_src
    assert "if current_sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:" in sync_src

    api_src = (REPO_ROOT / "src" / "nnos" / "hub" / "api_server.py").read_text(encoding="utf-8")
    assert "set_workstation_sse_delta" in api_src
    assert "touch_workstation_heartbeat" in api_src

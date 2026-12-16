"""PR-202 tests: Server-First Web inventory, Karrot remote sale confirm, and delta sync."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.hub_sync_repo import apply_sync_delta, read_sync_delta

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_sync_db(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE skus (
            sku_id TEXT PRIMARY KEY,
            sku_code TEXT,
            content_uid TEXT DEFAULT '',
            state TEXT DEFAULT 'ANALYZED',
            title TEXT DEFAULT '',
            seo_title TEXT DEFAULT '',
            brand TEXT DEFAULT '',
            size TEXT DEFAULT 'Free',
            category TEXT DEFAULT '',
            gender_target TEXT DEFAULT 'UNISEX',
            color TEXT DEFAULT '',
            material TEXT DEFAULT '',
            condition_grade TEXT DEFAULT '',
            condition_notes TEXT DEFAULT '',
            description TEXT DEFAULT '',
            measurements_json TEXT DEFAULT '{}',
            attributes_json TEXT DEFAULT '{}',
            sourcing_cost_krw INTEGER DEFAULT 0,
            base_list_price_krw INTEGER DEFAULT 0,
            band_list_price_krw INTEGER DEFAULT 0,
            final_sold_price INTEGER,
            sold_channel TEXT,
            sold_account_id TEXT,
            sold_reference_url TEXT,
            sourced_at TEXT DEFAULT '',
            first_listed_at TEXT,
            sold_at TEXT,
            liquidated_at TEXT,
            lock_version INTEGER DEFAULT 1,
            updated_at TEXT DEFAULT ''
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE channel_listings (
            listing_id TEXT PRIMARY KEY,
            sku_id TEXT,
            channel_code TEXT,
            account_id TEXT,
            remote_listing_id TEXT,
            remote_url TEXT,
            listed_price_krw INTEGER,
            listing_status TEXT,
            view_count INTEGER DEFAULT 0,
            like_count INTEGER DEFAULT 0,
            channel_payload_json TEXT DEFAULT '{}',
            last_synced_at TEXT,
            published_at TEXT,
            delisted_at TEXT,
            error_detail TEXT DEFAULT '',
            updated_at TEXT DEFAULT ''
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE sku_media (
            media_id TEXT PRIMARY KEY,
            sku_id TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE sale_outcomes (
            outcome_id TEXT PRIMARY KEY,
            sku_id TEXT NOT NULL UNIQUE,
            channel_code TEXT NOT NULL,
            brand TEXT NOT NULL DEFAULT '',
            category TEXT NOT NULL DEFAULT '',
            size TEXT NOT NULL DEFAULT '',
            gender_target TEXT NOT NULL DEFAULT '',
            market_tier TEXT NOT NULL DEFAULT 'MAINSTREAM',
            visual_condition_grade TEXT NOT NULL DEFAULT 'A',
            garment_season TEXT NOT NULL DEFAULT 'ALL_SEASON',
            initial_list_price_krw INTEGER NOT NULL,
            final_sold_price_krw INTEGER NOT NULL,
            days_to_sell INTEGER,
            views_at_sale INTEGER,
            likes_at_sale INTEGER,
            sold_at TEXT NOT NULL,
            source TEXT NOT NULL,
            notes TEXT NOT NULL DEFAULT ''
        );
        """
    )
    conn.commit()
    conn.close()


class _MiniDB:
    def __init__(self, path: Path) -> None:
        self.path = path

    def read_connection(self):
        c = sqlite3.connect(str(self.path))
        c.row_factory = sqlite3.Row
        return c

    def write_connection(self):
        c = sqlite3.connect(str(self.path))
        c.row_factory = sqlite3.Row
        return c


def test_inventory_catalog_and_remote_karrot_sale_confirm(tmp_path: Path) -> None:
    db_file = tmp_path / "server.sqlite3"
    _init_sync_db(db_file)
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        INSERT INTO skus (sku_id, sku_code, title, brand, size, category, base_list_price_krw,
                          state, updated_at)
        VALUES ('sku-1', 'NN-001', '폴로 옥스포드 셔츠', '폴로', 'L', '셔츠', 25000,
                'LISTED', '2026-12-16T10:00:00+09:00'),
               ('sku-2', 'NN-002', '나이키 바람막이', '나이키', 'XL', '아우터', 39000,
                'SOLD', '2026-12-16T09:00:00+09:00');
        """
    )
    conn.execute(
        "UPDATE skus SET sold_channel='karrot', final_sold_price=35000 WHERE sku_id='sku-2';"
    )
    conn.commit()
    conn.close()

    recorded: list[tuple[str, int, str]] = []
    hidden: list[list[str]] = []
    events: list[str] = []

    runtime = SimpleNamespace(
        db=_MiniDB(db_file),
        record_manual_sale_outcome=lambda sid, final_sold_price_krw, channel_code: (
            recorded.append((sid, final_sold_price_krw, channel_code)) or True
        ),
        hide_bunjang_skus=lambda ids: hidden.append(list(ids)) or {"hidden": len(ids)},
    )
    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    daemon._lock = threading.RLock()
    daemon._runtimes = {"ninety_nine": runtime}
    daemon._event_bus = SimpleNamespace(publish=lambda ev, sid, payload: events.append(ev))

    cat = daemon.get_inventory_catalog("ninety_nine", query="폴로", state="ACTIVE")
    assert cat["counts"] == {"total": 2, "active": 1, "sold": 1, "karrot_sold": 1}
    assert len(cat["items"]) == 1
    assert cat["items"][0]["sku_id"] == "sku-1"

    res = daemon.confirm_remote_sale(
        "ninety_nine",
        sku_id="sku-1",
        sold_price_krw=0,  # defaults to base_list_price_krw (25000)
        channel_code="karrot",
        hide_bunjang=True,
    )
    assert res["sold_price_krw"] == 25000
    assert res["channel_code"] == "karrot"
    assert recorded == [("sku-1", 25000, "KARROT")]
    assert hidden == [["sku-1"]]
    assert "sale_confirmed" in events


def test_server_to_main_delta_sync_propagates_sale_outcomes(tmp_path: Path) -> None:
    server_db = _MiniDB(tmp_path / "server.sqlite3")
    main_db = _MiniDB(tmp_path / "main.sqlite3")
    _init_sync_db(server_db.path)
    _init_sync_db(main_db.path)

    with server_db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO skus (sku_id, sku_code, title, state, sold_channel, final_sold_price,
                              sold_at, updated_at)
            VALUES ('sku-99', 'NN-099', '당근 코트', 'SOLD', 'karrot', 55000,
                    '2026-12-16T10:15:00+09:00', '2026-12-16T10:15:00+09:00');
            """
        )
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code, brand, category, size,
                initial_list_price_krw, final_sold_price_krw, sold_at, source, notes
            ) VALUES (
                'out-99', 'sku-99', 'KARROT', 'COS', '코트', 'L',
                60000, 55000, '2026-12-16T10:15:00+09:00', 'MANUAL_CONFIRM', '웹 당근 판매'
            );
            """
        )
        conn.commit()

    delta = read_sync_delta(server_db, since_iso="2026-12-16T00:00:00+09:00")
    assert len(delta["sale_outcomes"]) == 1

    applied = apply_sync_delta(main_db, delta)
    assert applied["skus"] == 1
    assert applied["sale_outcomes"] == 1

    with main_db.read_connection() as conn:
        row = conn.execute(
            "SELECT channel_code, final_sold_price_krw FROM sale_outcomes WHERE sku_id='sku-99';"
        ).fetchone()
    assert row is not None
    assert (row["channel_code"], row["final_sold_price_krw"]) == ("KARROT", 55000)

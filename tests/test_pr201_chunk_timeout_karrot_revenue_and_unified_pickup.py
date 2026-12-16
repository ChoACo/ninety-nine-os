"""PR-201 tests: Bunjang chunk timeout fix, Karrot revenue, and unified 4-tab pickup."""

from __future__ import annotations

import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from nnos.ledger.dashboard_telemetry_repo import (
    read_karrot_month_sales,
    read_other_channel_month_sales,
)
from nnos.ledger.mobile_pickup_repo import (
    list_sold_pickup_items,
    set_pickup_mark,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _setup_db(db_file: Path) -> None:
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        """
        CREATE TABLE skus (
            sku_id TEXT PRIMARY KEY,
            sku_code TEXT,
            title TEXT,
            brand TEXT,
            size TEXT,
            state TEXT,
            sold_channel TEXT,
            final_sold_price INTEGER,
            base_list_price_krw INTEGER,
            sold_at TEXT,
            updated_at TEXT,
            sold_reference_url TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE sale_outcomes (
            sku_id TEXT PRIMARY KEY,
            channel_code TEXT,
            final_sold_price_krw INTEGER,
            brand TEXT,
            size TEXT,
            sold_at TEXT,
            notes TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE historical_sale_records (
            record_id TEXT PRIMARY KEY,
            channel_code TEXT,
            title TEXT,
            brand TEXT,
            size TEXT,
            sold_price_krw INTEGER,
            sold_at TEXT,
            source_url TEXT
        );
        """
    )
    conn.execute(
        'CREATE TABLE cross_channel_links (sku_id TEXT, channel_code TEXT, remote_pid TEXT);'
    )
    conn.execute('CREATE TABLE band_ledger_posts (band_pid TEXT PRIMARY KEY, post_status TEXT);')
    conn.execute(
        """
        CREATE TABLE sku_media (
            media_id TEXT PRIMARY KEY,
            sku_id TEXT,
            sort_order INTEGER,
            media_role TEXT,
            original_path TEXT,
            studio_path TEXT,
            is_primary INTEGER DEFAULT 0,
            created_at TEXT DEFAULT ''
        );
        """
    )
    # Old 2-channel CHECK constraint to verify safe migration to 3-channel
    conn.execute(
        """
        CREATE TABLE mobile_pickup_marks (
            channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang')),
            item_key     TEXT NOT NULL,
            picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (channel_code, item_key)
        );
        """
    )
    conn.execute(
        "INSERT INTO mobile_pickup_marks VALUES "
        "('band', 'existing-1', 1, '2026-12-15T10:00:00+09:00');"
    )
    # Karrot SKU with sale_outcomes + Karrot SKU only in skus (fallback)
    conn.execute(
        """
        INSERT INTO skus VALUES
        ('k1', 'NN-K1', '당근 자켓', '나이키', 'L', 'SOLD', 'karrot', 35000, 35000,
         '2026-12-16T09:00:00+09:00', '2026-12-16T09:00:00+09:00', ''),
        ('k2', 'NN-K2', '당근 니트', '폴로', 'M', 'SOLD', 'karrot', 25000, 25000,
         '2026-12-16T09:30:00+09:00', '2026-12-16T09:30:00+09:00', '');
        """
    )
    conn.execute(
        """
        INSERT INTO sale_outcomes VALUES
        ('k1', 'KARROT', 35000, '나이키', 'L', '2026-12-16T09:00:00+09:00', '');
        """
    )
    # Bunjang historical_sale_records (collected 30d order without SKU)
    conn.execute(
        """
        INSERT INTO historical_sale_records VALUES
        ('bj-hist-1', 'BUNJANG', '번장 패딩', '노스페이스', 'XL', 45000,
         '2026-12-15T15:00:00+09:00', 'https://m.bunjang.co.kr/products/1');
        """
    )
    conn.commit()
    conn.close()


def test_karrot_revenue_and_unified_pickup_with_safe_migration(tmp_path: Path) -> None:
    db_file = tmp_path / "test.sqlite3"
    _setup_db(db_file)

    class _MiniDB:
        def read_connection(self):
            c = sqlite3.connect(str(db_file))
            c.row_factory = sqlite3.Row
            return c

        def write_connection(self):
            c = sqlite3.connect(str(db_file))
            c.row_factory = sqlite3.Row
            return c

    db = _MiniDB()
    with db.read_connection() as conn:
        k_cnt, k_rev = read_karrot_month_sales(conn, "2026-12-16")
        o_cnt, o_rev = read_other_channel_month_sales(conn, "2026-12-16")
    assert (k_cnt, k_rev) == (2, 60000)
    assert (o_cnt, o_rev) == (2, 60000)

    # Safe CHECK migration allows karrot mark AND preserves existing band mark
    res = set_pickup_mark(db, channel_code="karrot", item_key="k1", picked_up=True)
    assert res["picked_up"] is True
    with db.read_connection() as conn:
        preserved = conn.execute(
            "SELECT picked_up FROM mobile_pickup_marks "
            "WHERE channel_code='band' AND item_key='existing-1';"
        ).fetchone()
    assert preserved is not None and preserved[0] == 1

    now = datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
    bj = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="bunjang", period="30d", captured_at=now
    )
    assert bj["total_count"] == 1
    assert bj["items"][0]["item_key"] == "hist:bj-hist-1"

    kr = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="karrot", period="30d", captured_at=now
    )
    assert kr["total_count"] == 2
    assert kr["picked_up_count"] == 1

    all_res = list_sold_pickup_items(
        db, store_id="ninety_nine", channel="all", period="30d", captured_at=now
    )
    assert all_res["total_count"] == 3


def test_bunjang_chunk_upload_uses_extended_timeout_and_smaller_chunks() -> None:
    src = (REPO_ROOT / "src/nnos/channels/bunjang/bulk_upload.py").read_text(encoding="utf-8")
    assert "18 * 1024 * 1024" in src
    assert "max(120_000, int(self._image_upload_timeout_ms))" in src
    assert "timeout=set_files_timeout_ms" in src

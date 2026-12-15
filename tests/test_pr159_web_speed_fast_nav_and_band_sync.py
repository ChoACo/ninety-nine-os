"""PR-159: Web speed (Gzip, AbortController, SWR nav, SSE debounce) & band sync parity."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from nnos.ledger.hub_sync_repo import (
    read_local_outbound_changes,
    read_sync_delta,
    upsert_band_posts_from_workstation,
)

ROOT = Path(__file__).resolve().parents[1]
API_PY = ROOT / "src" / "nnos" / "hub" / "api_server.py"
API_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "api.js"
ADMIN_JS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js"
PICKUP_JS = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "app.js"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


class _MiniSyncDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        with self.write_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE skus (sku_id TEXT PRIMARY KEY, sku_code TEXT, updated_at TEXT);
                CREATE TABLE channel_listings (
                    listing_id TEXT PRIMARY KEY, sku_id TEXT, updated_at TEXT
                );
                CREATE TABLE sku_media (
                    media_id TEXT PRIMARY KEY, sku_id TEXT, sort_order INTEGER,
                    shot_type TEXT, media_role TEXT, original_path TEXT,
                    studio_path TEXT, is_primary INTEGER, created_at TEXT
                );
                CREATE TABLE mobile_pickup_marks (
                    channel_code TEXT, item_key TEXT, picked_up INTEGER, updated_at TEXT
                );
                CREATE TABLE band_ledger_posts (
                    band_pid TEXT PRIMARY KEY,
                    post_uid TEXT, post_url TEXT, account_id TEXT,
                    title TEXT, brand TEXT, size TEXT,
                    list_price_krw INTEGER, sold_price_krw INTEGER,
                    post_status TEXT, comment_count INTEGER,
                    buyer_name TEXT, winning_comment TEXT, comments_summary TEXT,
                    thumbnail_path TEXT, photo_urls_json TEXT,
                    posted_at TEXT, last_synced_at TEXT, updated_at TEXT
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


def test_pr159_band_posts_outbound_push_and_lww_upsert(tmp_path: Path) -> None:
    main_db = _MiniSyncDb(tmp_path / "main.sqlite3")
    hub_db = _MiniSyncDb(tmp_path / "hub.sqlite3")

    with main_db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_uid, post_url, account_id, title, brand, size,
                list_price_krw, sold_price_krw, post_status, comment_count,
                buyer_name, winning_comment, comments_summary,
                thumbnail_path, photo_urls_json, posted_at, last_synced_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "pid-800k",
                "uid-1",
                "https://band.us/band/1/post/1",
                "acct1",
                "다미네 테스트 상품",
                "ZARA",
                "M",
                25000,
                25000,
                "SOLD",
                2,
                "김다미",
                "저요",
                "",
                "",
                "[]",
                "2026-12-15T10:00:00+09:00",
                "2026-12-15T10:05:00+09:00",
                "2026-12-15T10:05:00+09:00",
            ),
        )

    outbound = read_local_outbound_changes(main_db, since_iso="")
    assert len(outbound["band_posts"]) == 1
    assert outbound["band_posts"][0]["band_pid"] == "pid-800k"

    res = upsert_band_posts_from_workstation(hub_db, outbound["band_posts"])
    assert res["applied"] == 1

    delta = read_sync_delta(hub_db, since_iso="", limit=10)
    assert "has_more" in delta
    assert "next_cursor" in delta
    assert len(delta["band_posts"]) == 1
    assert delta["band_posts"][0]["sold_price_krw"] == 25000


def test_pr159_server_gzip_and_band_posts_sync_route() -> None:
    text = API_PY.read_text(encoding="utf-8")
    assert "import gzip" in text
    assert 'self.send_header("Content-Encoding", "gzip")' in text
    assert 'self.send_header("Vary", "Accept-Encoding")' in text
    assert 'and parts[3:] == ["sync", "band-posts"]' in text


def test_pr159_web_fast_navigation_abort_and_debounce() -> None:
    api_js = API_JS.read_text(encoding="utf-8")
    assert 'if (err?.name === "AbortError" || options.signal?.aborted)' in api_js

    admin_js = ADMIN_JS.read_text(encoding="utf-8")
    ctrl_start = admin_js.index("async function renderControlView(signal)")
    ctrl_head = admin_js[ctrl_start : ctrl_start + 700]
    assert "/mission-control" in ctrl_head
    assert "/exceptions" not in ctrl_head
    assert "/clockwork?limit=12" not in ctrl_head
    assert "new AbortController()" in admin_js
    assert "function scheduleSseRefresh(" in admin_js
    assert "state.tabRenderedStore[tab]" in admin_js

    pickup_js = PICKUP_JS.read_text(encoding="utf-8")
    assert "function schedulePickupReload(" in pickup_js
    assert "pickupLoadAbort = ac;" in pickup_js
    assert "pickupSearchTimer = window.setTimeout(" in pickup_js

    sw_js = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-z"' in sw_js

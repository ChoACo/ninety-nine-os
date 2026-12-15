"""PR-135 tests: remote login sheet, Band sync thumbs, SKU photo fallback & notice filter."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nnos.ledger.hub_sync_repo import apply_sync_delta, read_sync_delta
from nnos.ledger.mobile_band_repo import read_band_monitor_snapshot
from nnos.ledger.mobile_pickup_repo import is_non_product_band_notice

REPO_ROOT = Path(__file__).resolve().parents[1]
KST = timezone(timedelta(hours=9))


class _MiniDb:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._init_schema()

    def _init_schema(self) -> None:
        with self.write_connection() as conn:
            conn.executescript(
                """
                CREATE TABLE skus (
                    sku_id TEXT PRIMARY KEY,
                    sku_code TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT '',
                    size TEXT NOT NULL DEFAULT 'Free',
                    status TEXT NOT NULL DEFAULT 'ACTIVE',
                    sold_channel TEXT NOT NULL DEFAULT '',
                    price_krw INTEGER NOT NULL DEFAULT 0,
                    cost_krw INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT ''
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
                    sold_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE band_ledger_posts (
                    band_pid TEXT PRIMARY KEY,
                    post_uid TEXT NOT NULL DEFAULT '',
                    post_url TEXT NOT NULL DEFAULT '',
                    account_id TEXT NOT NULL DEFAULT 'default',
                    title TEXT NOT NULL DEFAULT '',
                    brand TEXT NOT NULL DEFAULT '',
                    size TEXT NOT NULL DEFAULT 'Free',
                    list_price_krw INTEGER NOT NULL DEFAULT 0,
                    sold_price_krw INTEGER,
                    post_status TEXT NOT NULL DEFAULT 'ACTIVE',
                    comment_count INTEGER NOT NULL DEFAULT 0,
                    buyer_name TEXT NOT NULL DEFAULT '',
                    winning_comment TEXT NOT NULL DEFAULT '',
                    comments_summary TEXT NOT NULL DEFAULT '',
                    thumbnail_path TEXT NOT NULL DEFAULT '',
                    photo_urls_json TEXT NOT NULL DEFAULT '[]',
                    posted_at TEXT NOT NULL DEFAULT '',
                    last_synced_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE channel_listings (
                    listing_id TEXT PRIMARY KEY,
                    sku_id TEXT NOT NULL,
                    channel_code TEXT NOT NULL DEFAULT 'band',
                    account_id TEXT NOT NULL DEFAULT 'default',
                    listed_price_krw INTEGER NOT NULL DEFAULT 0,
                    remote_url TEXT NOT NULL DEFAULT '',
                    channel_payload_json TEXT NOT NULL DEFAULT '{}',
                    listing_status TEXT NOT NULL DEFAULT 'RESERVED',
                    published_at TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE band_rotation_state (
                    sku_id TEXT PRIMARY KEY,
                    rotation_status TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE scheduler_checkpoints (
                    task_key TEXT PRIMARY KEY,
                    last_planned_for_date TEXT NOT NULL DEFAULT '',
                    last_started_at TEXT NOT NULL DEFAULT '',
                    last_succeeded_at TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'IDLE',
                    detail_json TEXT NOT NULL DEFAULT '{}',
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


def test_admin_app_uses_sheet_open_not_undefined_open_sheet() -> None:
    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert "openSheet(" not in admin_js
    assert "sheet.open({" in admin_js
    assert 'bodyEl.querySelector("#rlSubmitOtpBtn")' in admin_js

    sw_js = (REPO_ROOT / "src/nnos/hub/web/sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-j";' in sw_js


def test_non_product_band_notice_filter() -> None:
    for notice_title in (
        "마감했습니다 ~~^^",
        "잠시뒤 9시 마감합니다 ~~^^",
        "고맙습니다 ~~^^",
        "잠시뒤 1시 20분 추가 업뎃합니다 ~~^^.",
        "오전. 오후 업뎃했습니다 ~~",
        "오늘 오후 1시 추가 2차 업뎃합니다 ~^^",
    ):
        assert is_non_product_band_notice(notice_title, list_price_krw=0) is True

    # Real priced products are never filtered even if title contains a keyword
    assert is_non_product_band_notice("마감 세일 폴로 니트 100호", list_price_krw=10000) is False
    # Linked SKU is never filtered
    assert is_non_product_band_notice("공지", list_price_krw=0, linked_sku_id="sku_1") is False
    # Unpriced real garment title is kept
    assert is_non_product_band_notice("남 100호 폴로 랄프로렌", list_price_krw=0) is False


def test_hub_sync_roundtrips_band_thumbnails_without_clobbering(tmp_path: Path) -> None:
    src_db = _MiniDb(tmp_path / "src.db")
    dst_db = _MiniDb(tmp_path / "dst.db")

    with src_db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_url, title, list_price_krw, post_status,
                thumbnail_path, photo_urls_json, posted_at, updated_at
            ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?);
            """,
            (
                "bp_thumb_1",
                "https://band.us/band/1/post/1",
                "남 100호 폴로",
                10000,
                "https://coresos-phinf.pstatic.net/thumb1.jpg",
                json.dumps(["https://coresos-phinf.pstatic.net/thumb1.jpg"]),
                "2026-12-15T10:24:00+09:00",
                "2026-12-15T10:25:00+09:00",
            ),
        )

    delta = read_sync_delta(src_db, since_iso="")
    assert delta["band_posts"][0]["thumbnail_path"] == "https://coresos-phinf.pstatic.net/thumb1.jpg"
    apply_sync_delta(dst_db, delta)

    # Subsequent update with empty thumbnail must NOT wipe existing thumbnail
    empty_delta = {
        "band_posts": [
            {
                "band_pid": "bp_thumb_1",
                "post_url": "https://band.us/band/1/post/1",
                "title": "남 100호 폴로",
                "list_price_krw": 10000,
                "post_status": "ACTIVE",
                "thumbnail_path": "",
                "photo_urls_json": "[]",
                "updated_at": "2026-12-15T11:00:00+09:00",
            }
        ]
    }
    apply_sync_delta(dst_db, empty_delta)

    with dst_db.read_connection() as conn:
        row = conn.execute(
            "SELECT thumbnail_path, photo_urls_json FROM band_ledger_posts "
            "WHERE band_pid='bp_thumb_1';"
        ).fetchone()
    assert row["thumbnail_path"] == "https://coresos-phinf.pstatic.net/thumb1.jpg"
    assert "thumb1.jpg" in row["photo_urls_json"]


def test_band_monitor_filters_notices_and_resolves_category_prefixed_sku_photos(
    tmp_path: Path,
) -> None:
    db = _MiniDb(tmp_path / "band.db")
    now = datetime(2026, 12, 15, 23, 30, tzinfo=KST)

    with db.write_connection() as conn:
        conn.execute(
            "INSERT INTO skus (sku_id, sku_code, title, status) "
            "VALUES ('sku_sj', 'SJ01', '[100] SAINT JAMES 생제임스 나발 단가라', 'ACTIVE');"
        )
        conn.execute(
            "INSERT INTO sku_media (media_id, sku_id, studio_path) "
            "VALUES ('m1', 'sku_sj', 'C:/OS/data/studio/sj.jpg');"
        )
        conn.executemany(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_url, title, list_price_krw, post_status, posted_at, updated_at
            ) VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?);
            """,
            [
                (
                    "bp_notice",
                    "https://band.us/1",
                    "마감했습니다 ~~^^",
                    0,
                    "2026-12-15T21:24:00+09:00",
                    "2026-12-15T21:24:00+09:00",
                ),
                (
                    "bp_real",
                    "https://band.us/2",
                    "여성상의>긴팔티셔츠 [100] SAINT JAMES 생제임스 나발 단가라",
                    5000,
                    "2026-12-15T13:23:00+09:00",
                    "2026-12-15T13:23:00+09:00",
                ),
            ],
        )

    snap = read_band_monitor_snapshot(db, store_id="ninety_nine", captured_at=now)
    assert snap["counts"]["active"] == 1
    assert [p["band_pid"] for p in snap["active_posts"]] == ["bp_real"]
    assert snap["active_posts"][0]["photo_count"] == 1
    assert "/media/sku/sku_sj/0" in snap["active_posts"][0]["thumbnail_url"]

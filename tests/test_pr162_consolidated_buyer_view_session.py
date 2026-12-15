"""PR-162: Dedicated Consolidated Buyer View session, stealth isolation, and 2-stage pickup sync."""

from __future__ import annotations

import json
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from nnos.hub.api_server import HubApiServer
from nnos.hub.auth_tokens import (
    ROLE_PICKUP,
    HubTokenRegistry,
)
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.event_bus import HubEventBus
from nnos.hub.web import load_web_asset
from nnos.ledger.mobile_pickup_repo import is_band_item_picked_up


class _MiniStoreDb:
    """Minimal SQLite wrapper compatible with mobile_pickup_repo read/write connections."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        conn = sqlite3.connect(str(db_path))
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE band_ledger_posts (
                band_pid TEXT PRIMARY KEY,
                post_url TEXT DEFAULT '',
                title TEXT DEFAULT '',
                brand TEXT DEFAULT '',
                size TEXT DEFAULT '',
                sold_price_krw INTEGER DEFAULT 0,
                list_price_krw INTEGER DEFAULT 0,
                buyer_name TEXT DEFAULT '',
                winning_comment TEXT DEFAULT '',
                comments_summary TEXT DEFAULT '',
                thumbnail_path TEXT DEFAULT '',
                photo_urls_json TEXT DEFAULT '[]',
                post_status TEXT DEFAULT 'SOLD',
                posted_at TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE cross_channel_links (
                sku_id TEXT,
                remote_pid TEXT,
                channel_code TEXT
            );
            CREATE TABLE skus (
                sku_id TEXT PRIMARY KEY,
                sku_code TEXT DEFAULT '',
                title TEXT DEFAULT '',
                brand TEXT DEFAULT '',
                size TEXT DEFAULT '',
                status TEXT DEFAULT 'SOLD',
                list_price_krw INTEGER DEFAULT 0,
                sold_reference_url TEXT DEFAULT '',
                sold_channel TEXT DEFAULT '',
                updated_at TEXT DEFAULT ''
            );
            CREATE TABLE sale_outcomes (
                outcome_id TEXT PRIMARY KEY,
                sku_id TEXT DEFAULT '',
                channel_code TEXT DEFAULT 'BAND',
                remote_pid TEXT DEFAULT '',
                final_sold_price_krw INTEGER DEFAULT 0,
                sold_at TEXT DEFAULT '',
                brand TEXT DEFAULT '',
                size TEXT DEFAULT '',
                notes TEXT DEFAULT ''
            );
            CREATE TABLE sales_orders (
                order_id TEXT PRIMARY KEY,
                sku_id TEXT DEFAULT '',
                channel_code TEXT DEFAULT 'BAND',
                remote_pid TEXT DEFAULT '',
                sold_price_krw INTEGER DEFAULT 0,
                sold_at TEXT DEFAULT '',
                buyer_name TEXT DEFAULT ''
            );
            CREATE TABLE sku_media_assets (
                sku_id TEXT,
                file_path TEXT,
                sort_order INTEGER DEFAULT 0
            );
            """
        )
        conn.commit()
        conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def read_connection(self) -> Any:
        class _Ctx:
            def __init__(self, outer: _MiniStoreDb) -> None:
                self._outer = outer
                self._conn: sqlite3.Connection | None = None

            def __enter__(self) -> sqlite3.Connection:
                self._conn = self._outer._connect()
                return self._conn

            def __exit__(self, *args: Any) -> None:
                if self._conn is not None:
                    self._conn.close()

        return _Ctx(self)

    def write_connection(self) -> Any:
        class _Ctx:
            def __init__(self, outer: _MiniStoreDb) -> None:
                self._outer = outer
                self._conn: sqlite3.Connection | None = None

            def __enter__(self) -> sqlite3.Connection:
                self._conn = self._outer._connect()
                return self._conn

            def __exit__(self, exc_type: Any, *args: Any) -> None:
                if self._conn is not None:
                    if exc_type is None:
                        self._conn.commit()
                    else:
                        self._conn.rollback()
                    self._conn.close()

        return _Ctx(self)


def _seed_band_sale(
    db: _MiniStoreDb,
    *,
    band_pid: str,
    title: str,
    buyer: str,
    price: int,
    sold_at: str,
    thumb_path: str = "",
) -> None:
    with db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO band_ledger_posts
                (band_pid, title, brand, size, sold_price_krw, list_price_krw,
                 buyer_name, thumbnail_path, post_status, posted_at, updated_at)
            VALUES (?, ?, '폴로', 'L', ?, ?, ?, ?, 'SOLD', ?, ?);
            """,
            (band_pid, title, price, price, buyer, thumb_path, sold_at, sold_at),
        )


def _seed_bunjang_sale(
    db: _MiniStoreDb,
    *,
    sku_id: str,
    title: str,
    price: int,
    sold_at: str,
) -> None:
    with db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO skus
                (sku_id, sku_code, title, brand, size, status, list_price_krw, updated_at)
            VALUES (?, ?, ?, '나이키', 'M', 'SOLD', ?, ?);
            """,
            (sku_id, sku_id, title, price, sold_at),
        )
        conn.execute(
            """
            INSERT INTO sales_orders
                (order_id, sku_id, channel_code, sold_price_krw, sold_at, buyer_name)
            VALUES (?, ?, 'BUNJANG', ?, ?, '번장구매자');
            """,
            (f"ord_{sku_id}", sku_id, price, sold_at),
        )


def _http_json(
    url: str,
    *,
    token: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        raw = err.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except Exception:
            parsed = {"raw": raw}
        return err.code, parsed


def _http_bytes(url: str, *, token: str) -> tuple[int, bytes, str]:
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, resp.read(), str(resp.headers.get("Content-Type") or "")
    except urllib.error.HTTPError as err:
        return err.code, err.read(), str(err.headers.get("Content-Type") or "")


@pytest.fixture()
def hub_env(tmp_path: Path):
    damine_db = _MiniStoreDb(tmp_path / "damine.db")
    nn_db = _MiniStoreDb(tmp_path / "ninety_nine.db")

    # Seed sample photo for ninety_nine item so cross-store photo access is tested end-to-end
    nn_img = tmp_path / "nn_jacket.png"
    nn_img.write_bytes(
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
        b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
    )

    from datetime import datetime, timedelta, timezone

    now_str = datetime.now(timezone(timedelta(hours=9))).isoformat(timespec="seconds")

    _seed_band_sale(
        damine_db,
        band_pid="dm_p1",
        title="다미네 캐시미어 니트",
        buyer="민수맘",
        price=35000,
        sold_at=now_str,
    )
    _seed_bunjang_sale(
        damine_db,
        sku_id="BJ_DM_1",
        title="번장 전용 상품 (통합 제외 대상)",
        price=50000,
        sold_at=now_str,
    )
    _seed_band_sale(
        nn_db,
        band_pid="nn_p1",
        title="나인티나인 폴로 자켓",
        buyer="민수맘",
        price=65000,
        sold_at=now_str,
        thumb_path=str(nn_img),
    )

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    import threading

    daemon._lock = threading.RLock()
    daemon._event_bus = HubEventBus()
    daemon._runtimes = {
        "damine": SimpleNamespace(db=damine_db, storage=SimpleNamespace(app_root=tmp_path)),
        "ninety_nine": SimpleNamespace(db=nn_db, storage=SimpleNamespace(app_root=tmp_path)),
    }
    daemon._media_cache_dir = tmp_path / "media_cache"
    daemon._media_cache_dir.mkdir(exist_ok=True)
    daemon._media_fetch_sem = threading.Semaphore(4)
    daemon._workstation_media_callback = None
    daemon._media_telemetry = {}
    daemon._live_feed = {}

    registry = HubTokenRegistry(
        storage_path=tmp_path / "tokens.json",
        master_token="admin-master-token",
    )
    damine_issued = registry.create_token(
        role=ROLE_PICKUP,
        store_scope="damine",
        label="다미네 픽업",
    )
    nn_issued = registry.create_token(
        role=ROLE_PICKUP,
        store_scope="ninety_nine",
        label="나인티 픽업",
    )

    server = HubApiServer(
        daemon,
        host="127.0.0.1",
        port=0,
        api_token="admin-master-token",
        token_registry=registry,
    )
    _, port = server.start()
    try:
        base_url = f"http://127.0.0.1:{port}"
        yield {
            "base_url": base_url,
            "daemon": daemon,
            "damine_db": damine_db,
            "nn_db": nn_db,
            "admin_token": "admin-master-token",
            "damine_token": damine_issued["token"],
            "nn_token": nn_issued["token"],
        }
    finally:
        server.stop()


def test_stealth_isolation_for_ninety_nine_token(hub_env: dict[str, Any]) -> None:
    base = hub_env["base_url"]

    # 1. whoami visibility
    st_adm, who_adm = _http_json(f"{base}/api/auth/whoami", token=hub_env["admin_token"])
    assert st_adm == 200 and who_adm.get("can_access_consolidated") is True

    st_dm, who_dm = _http_json(f"{base}/api/auth/whoami", token=hub_env["damine_token"])
    assert st_dm == 200 and who_dm.get("can_access_consolidated") is True

    st_nn, who_nn = _http_json(f"{base}/api/auth/whoami", token=hub_env["nn_token"])
    assert st_nn == 200
    assert "can_access_consolidated" not in who_nn

    # 2. Stealth 404 on all consolidated endpoints for ninety_nine token
    st_get, _ = _http_json(f"{base}/api/consolidated/buyer-view", token=hub_env["nn_token"])
    assert st_get == 404

    st_post, _ = _http_json(
        f"{base}/api/consolidated/toggle",
        token=hub_env["nn_token"],
        method="POST",
        body={"source_store": "damine", "item_key": "band:dm_p1", "picked_up": True},
    )
    assert st_post == 404

    st_media, _, _ = _http_bytes(
        f"{base}/api/consolidated/media/ninety_nine/band/nn_p1/0",
        token=hub_env["nn_token"],
    )
    assert st_media == 404


def test_consolidated_merge_2stage_handoff_and_cross_store_photo(hub_env: dict[str, Any]) -> None:
    base = hub_env["base_url"]
    dm_tok = hub_env["damine_token"]
    adm_tok = hub_env["admin_token"]

    # 1. Initial view: Band-only merge across damine + ninety_nine (bunjang excluded)
    st, data = _http_json(f"{base}/api/consolidated/buyer-view?period=7d", token=dm_tok)
    assert st == 200
    assert data["channel"] == "band"
    assert data["total_count"] == 2
    assert data["buyer_count"] == 1
    assert data["ready_count"] == 1
    assert data["waiting_nn_count"] == 1
    assert data["done_count"] == 0

    group = data["buyer_groups"][0]
    assert group["buyer_nickname"] == "민수맘"
    assert group["damine_count"] == 1
    assert group["nn_count"] == 1
    assert group["subtotal_krw"] == 100000

    by_store = {it["source_store"]: it for it in group["items"]}
    assert by_store["damine"]["display_stage"] == "ready"
    assert by_store["damine"]["can_toggle"] is True
    assert by_store["ninety_nine"]["display_stage"] == "waiting_nn"
    assert by_store["ninety_nine"]["can_toggle"] is False
    assert by_store["ninety_nine"]["thumbnail_url"].startswith(
        "/api/consolidated/media/ninety_nine/"
    )

    # 2. Cross-store photo access: damine token can view ninety_nine item photo!
    media_url = base + by_store["ninety_nine"]["thumbnail_url"]
    st_img, raw_img, ctype = _http_bytes(media_url, token=dm_tok)
    assert st_img == 200
    assert len(raw_img) > 0
    assert ctype.startswith("image/")

    # 3. Locked ninety_nine item returns 409 Conflict before ninety_nine picks it up
    nn_key = by_store["ninety_nine"]["item_key"]
    st_lock, err_lock = _http_json(
        f"{base}/api/consolidated/toggle",
        token=dm_tok,
        method="POST",
        body={"source_store": "ninety_nine", "item_key": nn_key, "picked_up": True},
    )
    assert st_lock == 409
    assert err_lock.get("code") == "waiting_ninety_nine_pickup"

    # 4. Damine pickup sync: marking damine item picked up in /pickup reflects in consolidated view
    dm_key = by_store["damine"]["item_key"]
    hub_env["daemon"].toggle_pickup_mark(
        "damine", channel_code="band", item_key=dm_key, picked_up=True
    )
    st2, data2 = _http_json(f"{base}/api/consolidated/buyer-view?period=7d", token=dm_tok)
    assert st2 == 200
    assert data2["done_count"] == 1
    dm_item2 = next(it for it in data2["items"] if it["source_store"] == "damine")
    assert dm_item2["display_stage"] == "done"

    # 5. Ninety-Nine picks up its item -> unlocks in Consolidated View (ready, NOT yet done)
    hub_env["daemon"].toggle_pickup_mark(
        "ninety_nine", channel_code="band", item_key=nn_key, picked_up=True
    )
    st3, data3 = _http_json(f"{base}/api/consolidated/buyer-view?period=7d", token=adm_tok)
    assert st3 == 200
    assert data3["waiting_nn_count"] == 0
    assert data3["ready_count"] == 1
    nn_item3 = next(it for it in data3["items"] if it["source_store"] == "ninety_nine")
    assert nn_item3["nn_picked_up"] is True
    assert nn_item3["display_stage"] == "ready"
    assert nn_item3["can_toggle"] is True

    # 6. Admin/Damine performs 2nd-stage pickup completion in Consolidated View
    st4, res4 = _http_json(
        f"{base}/api/consolidated/toggle",
        token=dm_tok,
        method="POST",
        body={"source_store": "ninety_nine", "item_key": nn_key, "picked_up": True},
    )
    assert st4 == 200
    assert res4["display_stage"] == "done"

    # Undo 2nd-stage mark must NOT unpick ninety_nine's own DB mark
    st5, res5 = _http_json(
        f"{base}/api/consolidated/toggle",
        token=dm_tok,
        method="POST",
        body={"source_store": "ninety_nine", "item_key": nn_key, "picked_up": False},
    )
    assert st5 == 200
    assert res5["display_stage"] == "ready"
    assert is_band_item_picked_up(hub_env["nn_db"], item_key=nn_key) is True


def test_ui_assets_wiring_and_buyer_group_removed() -> None:
    pickup_html = load_web_asset("/pickup/index.html")
    assert pickup_html is not None
    p_html = pickup_html[0].decode("utf-8")
    assert "buyerGroupToggle" not in p_html
    assert "구매자별 합포장" not in p_html
    # Zero static consolidated hint in pickup HTML for ninety_nine tokens
    assert "consolidated" not in p_html.lower()

    pickup_js = load_web_asset("/pickup/app.js")
    assert pickup_js is not None
    p_js = pickup_js[0].decode("utf-8")
    assert "buyerGroupToggle" not in p_js
    assert "can_access_consolidated" in p_js

    admin_html = load_web_asset("/admin/index.html")
    assert admin_html is not None
    a_html = admin_html[0].decode("utf-8")
    assert 'data-tab="consolidated"' in a_html
    assert 'id="view-consolidated"' in a_html

    cv_js = load_web_asset("/shared/consolidated_view.js")
    assert cv_js is not None
    cv_txt = cv_js[0].decode("utf-8")
    assert "나인티 픽업 대기중" in cv_txt
    assert "/api/consolidated/toggle" in cv_txt

    sw_js = load_web_asset("/sw.js")
    assert sw_js is not None
    sw_txt = sw_js[0].decode("utf-8")
    assert "nnos-shell-v4-" in sw_txt
    assert "/shared/consolidated_view.js" in sw_txt

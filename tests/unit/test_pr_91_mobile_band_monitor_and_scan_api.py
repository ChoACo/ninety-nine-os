"""Unit & API tests for PR-91: Mobile Band Monitor, Damine 9pm Closing & One-Click Scan."""

from __future__ import annotations

import json
import sqlite3
import time as time_mod
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from urllib.request import Request, urlopen

import pytest

from nnos.hub.web import load_web_asset
from nnos.ledger.mobile_band_repo import is_damine_lockout_now, read_band_monitor_snapshot

KST = timezone(timedelta(hours=9))
MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "src" / "nnos" / "ledger" / "migrations"


class _MiniDb:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        conn = sqlite3.connect(str(db_path))
        try:
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                conn.executescript(sql_file.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()


def _seed_band_db(tmp_path: Path, now: datetime) -> _MiniDb:
    db = _MiniDb(tmp_path / "nnos.sqlite3")
    with db.write_connection() as conn:
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, sourced_at, updated_at
            ) VALUES
                ('sku-a', 'DM-010', 'uid-a', 'LISTED', '나이키 윈드러너', 'Nike', 'XL',
                 10000, 42000, ?, ?),
                ('sku-r', 'DM-011', 'uid-r', 'ROTATING', '파타고니아 플리스', 'Patagonia', 'L',
                 12000, 55000, ?, ?);
            """,
            (now.isoformat(), now.isoformat(), now.isoformat(), now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO band_ledger_posts (
                band_pid, post_uid, post_url, account_id, title, brand, size,
                list_price_krw, sold_price_krw, post_status, comment_count,
                buyer_name, comments_summary, posted_at, updated_at
            ) VALUES
                ('bp-act', 'u-act', 'https://band.us/p/act', 'default', '나이키 윈드러너',
                 'Nike', 'XL', 42000, NULL, 'BIDDING', 4, '', '@손님 42,000', ?, ?),
                ('bp-sold', 'u-sold', 'https://band.us/p/sold', 'default', '폴로 니트',
                 'Polo', 'M', 38000, 35000, 'SOLD', 3, '지민', '@지민 35,000', ?, ?);
            """,
            (now.isoformat(), now.isoformat(), now.isoformat(), now.isoformat()),
        )
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, verified_at
            ) VALUES ('lnk-a', 'sku-a', 'band', 'bp-act', ?);
            """,
            (now.isoformat(),),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listed_price_krw, listing_status, channel_payload_json, updated_at
            ) VALUES (
                'lst-r', 'sku-r', 'band', 'slot2', 'res-001',
                55000, 'RESERVED', '{"scheduled_at": "2026-04-15T19:00:00+09:00"}', ?
            );
            """,
            (now.isoformat(),),
        )
        conn.execute(
            """
            INSERT INTO scheduler_checkpoints (
                task_key, last_planned_for_date, last_succeeded_at, status, detail_json, updated_at
            ) VALUES (
                'band_daily_sync_2130', ?, ?, 'SUCCEEDED', '{"sold": 3}', ?
            );
            """,
            (now.date().isoformat(), now.isoformat(), now.isoformat()),
        )
    return db


def test_band_monitor_snapshot_and_damine_lockout(tmp_path: Path) -> None:
    lockout_dt = datetime(2026, 4, 15, 20, 59, 0, tzinfo=KST)
    normal_dt = datetime(2026, 4, 15, 15, 0, 0, tzinfo=KST)

    assert is_damine_lockout_now("damine", lockout_dt) is True
    assert is_damine_lockout_now("ninety_nine", lockout_dt) is False
    assert is_damine_lockout_now("damine", normal_dt) is False

    db = _seed_band_db(tmp_path, lockout_dt)
    snap = read_band_monitor_snapshot(db, store_id="damine", captured_at=lockout_dt)

    assert snap["counts"]["active"] == 1
    assert snap["counts"]["bidding"] == 1
    assert snap["counts"]["scheduled"] == 1
    assert snap["counts"]["sold_14d"] == 1
    assert snap["counts"]["sold_14d_revenue_krw"] == 35_000
    assert snap["damine_closing"]["lockout_active"] is True
    assert snap["damine_closing"]["last_status"] == "SUCCEEDED"
    assert snap["active_posts"][0]["sku_code"] == "DM-010"
    assert snap["scheduled_queue"][0]["scheduled_at"] == "2026-04-15T19:00:00+09:00"
    assert snap["sold_posts"][0]["buyer_nickname"] == "지민"


def test_mobile_pwa_contains_band_monitor_and_scan_progress_ui() -> None:
    asset = load_web_asset("/")
    assert asset is not None
    html = asset[0].decode("utf-8")
    for marker in (
        'id="viewBand"',
        'id="bandAccountRow"',
        'id="damineClosingBox"',
        'id="bandScanQuickBtn"',
        'id="bandProgressFill"',
        "/band/overview",
        "/band/scan/start",
        "band_scan_progress",
        "band_scan_finished",
    ):
        assert marker in html


def test_hub_api_band_overview_and_async_scan_progress(tmp_path: Path) -> None:
    try:
        from nnos.domain.entities import kst_now
        from nnos.hub.api_server import HubApiServer
        from nnos.hub.daemon import HeadlessHubDaemon
    except SyntaxError:
        pytest.skip("Python 3.12 syntax in transitive channel imports requires Python 3.12")

    db = _seed_band_db(tmp_path, kst_now())

    def _fake_import_band(days: int = 3, background: bool = True, progress_callback=None):
        if progress_callback:
            progress_callback(1, 2, "밴드 피드 수집 중")
            progress_callback(2, 2, "SKU 매칭 완료")
        return {"total_posts": 12, "matched_skus": 5, "band_sold_synced": 2}

    runtime = SimpleNamespace(
        db=db,
        storage=SimpleNamespace(app_root=tmp_path),
        open_channel_login=lambda ch, acc: "로그인됨 · 전용 Chrome 실행 중",
        import_band_incremental_ledger=_fake_import_band,
    )
    fake_engine = SimpleNamespace(
        telemetry_status=lambda: {"state": "IDLE"},
        recent_activity=lambda limit=20: [],
        _gears=(),
    )
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": fake_engine},
    )
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="band-tok")
    host, port = server.start()
    base = f"http://{host}:{port}"
    headers = {"Authorization": "Bearer band-tok"}
    try:
        # 1. GET /band/overview
        with urlopen(
            Request(f"{base}/api/stores/ninety_nine/band/overview", headers=headers),
            timeout=5,
        ) as resp:
            ov = json.loads(resp.read().decode("utf-8"))
        assert ov["counts"]["active"] == 1
        assert ov["counts"]["scheduled"] == 1
        assert ov["counts"]["sold_14d"] == 1
        assert ov["accounts"][0]["connected"] is True

        # 2. POST /band/scan/start + subscribe SSE
        with daemon.event_bus.subscribe() as sub_q:
            start_req = Request(
                f"{base}/api/stores/ninety_nine/band/scan/start",
                data=json.dumps({"mode": "incremental", "days": 3}).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(start_req, timeout=5) as resp:
                started = json.loads(resp.read().decode("utf-8"))
            assert started["status"] in {"RUNNING", "COMPLETED"}

            # Poll until COMPLETED (max 3s)
            final_status = {}
            for _ in range(30):
                with urlopen(
                    Request(f"{base}/api/stores/ninety_nine/band/scan/status", headers=headers),
                    timeout=5,
                ) as resp:
                    final_status = json.loads(resp.read().decode("utf-8"))
                if final_status.get("status") == "COMPLETED":
                    break
                time_mod.sleep(0.1)

            assert final_status["status"] == "COMPLETED"
            assert final_status["progress_pct"] == 100
            assert "12건" in final_status["result_summary"]

            events = []
            while not sub_q.empty():
                events.append(sub_q.get_nowait().event_type)
            assert "band_scan_progress" in events
            assert "band_scan_finished" in events
    finally:
        server.stop()

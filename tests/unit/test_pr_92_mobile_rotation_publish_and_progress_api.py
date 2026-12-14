"""Unit & API tests for PR-92: Mobile Bunjang -> Band Rotation & CDP Publish Progress."""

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
from nnos.ledger.mobile_rotation_repo import (
    list_bunjang_rotation_candidates,
    update_skus_band_start_price,
)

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


def _seed_rotation_db(tmp_path: Path, now: datetime) -> _MiniDb:
    db = _MiniDb(tmp_path / "nnos.sqlite3")
    with db.write_connection() as conn:
        # 1. Old stale Bunjang item (35 days, never exposed to Band -> high AI score)
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, band_list_price_krw,
                sourced_at, first_listed_at, updated_at
            ) VALUES (
                'sku-old', 'NN-101', 'uid-old', 'LISTED', '칼하트 디트로이트 자켓',
                'Carhartt', 'XL', 15000, 38000, 0, ?, ?, ?
            );
            """,
            (
                (now - timedelta(days=36)).isoformat(),
                (now - timedelta(days=35)).isoformat(),
                now.isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listed_price_krw, listing_status, channel_payload_json, updated_at
            ) VALUES (
                'cl-old', 'sku-old', 'bunjang', 'default', 'bj-101',
                38000, 'ACTIVE', '{"views": 6, "likes": 0}', ?
            );
            """,
            (now.isoformat(),),
        )

        # 2. Fresh Bunjang item (2 days, high likes -> lower AI score)
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, band_list_price_krw,
                sourced_at, first_listed_at, updated_at
            ) VALUES (
                'sku-new', 'NN-102', 'uid-new', 'LISTED', '스투시 후드티',
                'Stussy', 'L', 20000, 75000, 25000, ?, ?, ?
            );
            """,
            (
                (now - timedelta(days=2)).isoformat(),
                (now - timedelta(days=2)).isoformat(),
                now.isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listed_price_krw, listing_status, channel_payload_json, updated_at
            ) VALUES (
                'cl-new', 'sku-new', 'bunjang', 'default', 'bj-102',
                75000, 'ACTIVE', '{"views": 120, "likes": 9}', ?
            );
            """,
            (now.isoformat(),),
        )

        # 3. Already RESERVED on Band -> must be excluded
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, title, brand, size,
                sourcing_cost_krw, base_list_price_krw, sourced_at, first_listed_at, updated_at
            ) VALUES (
                'sku-res', 'NN-103', 'uid-res', 'ROTATING', '이미 예약된 셔츠',
                'Polo', 'M', 8000, 32000, ?, ?, ?
            );
            """,
            (
                (now - timedelta(days=20)).isoformat(),
                (now - timedelta(days=20)).isoformat(),
                now.isoformat(),
            ),
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listed_price_krw, listing_status, updated_at
            ) VALUES
                ('cl-res-bj', 'sku-res', 'bunjang', 'default', 'bj-103', 32000, 'ACTIVE', ?),
                ('cl-res-bd', 'sku-res', 'band', 'default', 'bd-103', 15000, 'RESERVED', ?);
            """,
            (now.isoformat(), now.isoformat()),
        )
    return db


def test_rotation_candidates_sorting_exclusion_and_price_override(tmp_path: Path) -> None:
    now = datetime(2026, 4, 15, 14, 0, 0, tzinfo=KST)
    db = _seed_rotation_db(tmp_path, now)

    res = list_bunjang_rotation_candidates(
        db, store_id="ninety_nine", sort_by="ai", captured_at=now
    )
    assert res["total_count"] == 2
    ids = [it["sku_id"] for it in res["items"]]
    assert ids == ["sku-old", "sku-new"]
    assert res["items"][0]["age_days"] == 35
    assert res["items"][0]["ai_recommend_score"] > res["items"][1]["ai_recommend_score"]
    assert res["items"][0]["suggested_band_price_krw"] == 19_000
    assert res["items"][1]["suggested_band_price_krw"] == 25_000

    # Search filter
    filtered = list_bunjang_rotation_candidates(
        db, store_id="ninety_nine", sort_by="age", search="스투시", captured_at=now
    )
    assert [it["sku_id"] for it in filtered["items"]] == ["sku-new"]

    # Price override persistence
    updated = update_skus_band_start_price(db, ["sku-old"], 12_000)
    assert updated == 1
    after = list_bunjang_rotation_candidates(
        db, store_id="ninety_nine", sort_by="ai", captured_at=now
    )
    old_item = next(it for it in after["items"] if it["sku_id"] == "sku-old")
    assert old_item["suggested_band_price_krw"] == 12_000


def test_mobile_pwa_contains_rotation_ui_and_sse_hooks() -> None:
    asset = load_web_asset("/")
    assert asset is not None
    html = asset[0].decode("utf-8")
    for marker in (
        'id="viewRotation"',
        'id="rotDate"',
        'id="rotInterval"',
        'id="rotAccount"',
        'id="rotStartPrice"',
        'id="rotPublishBtn"',
        'id="rotProgressFill"',
        "/rotation/candidates",
        "/rotation/publish/start",
        "band_rotation_progress",
        "band_rotation_finished",
    ):
        assert marker in html


def test_hub_api_rotation_candidates_and_async_publish(tmp_path: Path) -> None:
    try:
        from nnos.domain.entities import kst_now
        from nnos.hub.api_server import HubApiServer
        from nnos.hub.daemon import HeadlessHubDaemon
    except SyntaxError:
        pytest.skip("Python 3.12 syntax in transitive channel imports requires Python 3.12")

    db = _seed_rotation_db(tmp_path, kst_now())
    captured_calls: list[dict] = []

    def _fake_enqueue(items, *, policy=None, direct_shell=True, allow_excluded=True,
                      progress_callback=None):
        captured_calls.append({"items": list(items), "policy": policy})
        if progress_callback:
            progress_callback(1, len(items), "계정 1 예약 등록 중 (1/2)")
            progress_callback(len(items), len(items), "예약 등록 완료")
        return {"queued_count": len(items), "failed_count": 0}

    runtime = SimpleNamespace(
        db=db,
        storage=SimpleNamespace(app_root=tmp_path),
        enqueue_band_channeling_reservations=_fake_enqueue,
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
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="rot-tok")
    host, port = server.start()
    base = f"http://{host}:{port}"
    headers = {"Authorization": "Bearer rot-tok"}
    try:
        # 1. GET /rotation/candidates
        with urlopen(
            Request(f"{base}/api/stores/ninety_nine/rotation/candidates?sort=ai", headers=headers),
            timeout=5,
        ) as resp:
            cand = json.loads(resp.read().decode("utf-8"))
        assert cand["total_count"] == 2
        assert cand["items"][0]["sku_id"] == "sku-old"

        # 2. POST /rotation/publish/start + verify SSE & status
        with daemon.event_bus.subscribe() as sub_q:
            req = Request(
                f"{base}/api/stores/ninety_nine/rotation/publish/start",
                data=json.dumps(
                    {
                        "sku_ids": ["sku-old", "sku-new"],
                        "schedule_date": "2026-04-16",
                        "start_time": "10:30",
                        "interval_minutes": 20,
                        "start_price_krw": 12000,
                        "account_mode": "both",
                    }
                ).encode("utf-8"),
                headers={**headers, "Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(req, timeout=5) as resp:
                started = json.loads(resp.read().decode("utf-8"))
            assert started["status"] in {"RUNNING", "COMPLETED"}

            final_status = {}
            for _ in range(30):
                with urlopen(
                    Request(
                        f"{base}/api/stores/ninety_nine/rotation/publish/status",
                        headers=headers,
                    ),
                    timeout=5,
                ) as resp:
                    final_status = json.loads(resp.read().decode("utf-8"))
                if final_status.get("status") == "COMPLETED":
                    break
                time_mod.sleep(0.1)

            assert final_status["status"] == "COMPLETED"
            assert final_status["queued_count"] == 2
            assert final_status["progress_pct"] == 100
            assert len(captured_calls) == 1
            assert captured_calls[0]["items"] == ["sku-old", "sku-new"]

            events = []
            while not sub_q.empty():
                events.append(sub_q.get_nowait().event_type)
            assert "band_rotation_progress" in events
            assert "band_rotation_finished" in events
    finally:
        server.stop()

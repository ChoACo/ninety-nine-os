"""Core verification suite for Ninety-Nine OS v3 FastAPI Server."""

from __future__ import annotations

import sqlite3
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.hub.event_bus import HubEventBus
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.job_queue import (
    PRIORITY_LOCKOUT,
    PRIORITY_NORMAL,
    SerialJobQueue,
    is_damine_lockout_window,
)
from nnos.v3_server.security import AuthRateLimiter

KST = timezone(timedelta(hours=9))


def _make_settings(tmp_path: Path, *, auth_token: str = "") -> ServerSettings:
    main_db = tmp_path / "data" / "ledger" / "nnos.sqlite3"
    damine_db = tmp_path / "data_damine" / "ledger" / "nnos.sqlite3"
    for p in (main_db, damine_db):
        p.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(p)) as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("CREATE TABLE skus (id INTEGER PRIMARY KEY, code TEXT);")
            conn.execute("INSERT INTO skus (code) VALUES ('TEST-001');")
            conn.commit()
    return ServerSettings(
        env="test",
        dry_run=True,
        host="127.0.0.1",
        port=8800,
        auth_token=auth_token,
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )


def test_health_and_stores(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        res = client.get("/api/v3/health")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["dry_run"] is True
        assert res.headers["X-Content-Type-Options"] == "nosniff"

        stores_res = client.get("/api/v3/stores")
        assert stores_res.status_code == 200
        stores = stores_res.json()["stores"]
        assert len(stores) == 2
        assert all(s["db_exists"] and s["tables"]["skus"] == 1 for s in stores)


def test_job_queue_and_damine_lockout() -> None:
    lockout_time = datetime(2026, 12, 16, 20, 58, 0, tzinfo=KST)
    normal_time = datetime(2026, 12, 16, 15, 0, 0, tzinfo=KST)
    assert is_damine_lockout_window(lockout_time) is True
    assert is_damine_lockout_window(normal_time) is False

    bus = HubEventBus()
    jq = SerialJobQueue(bus, dry_run=True, now_fn=lambda: lockout_time)
    try:
        jq.enqueue(store_id="ninety_nine", job_type="band_scan", priority=PRIORITY_NORMAL)
        raise AssertionError("Expected lockout rejection")
    except RuntimeError:
        pass

    lockout_job = jq.enqueue(
        store_id="damine", job_type="damine_2100_close", priority=PRIORITY_LOCKOUT
    )
    assert lockout_job.status == "queued"


def test_job_execution_and_ingest_auth(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, auth_token="secret-v3"))
    with TestClient(app) as client:
        unauth = client.post("/api/v3/jobs", json={"store_id": "ninety_nine", "job_type": "ping"})
        assert unauth.status_code == 401

        headers = {"Authorization": "Bearer secret-v3"}
        enq = client.post(
            "/api/v3/jobs",
            json={"store_id": "ninety_nine", "job_type": "band_scan"},
            headers=headers,
        )
        assert enq.status_code == 200
        job_id = enq.json()["job"]["job_id"]

        st = ""
        for _ in range(20):
            st = client.get(f"/api/v3/jobs/{job_id}", headers=headers).json()["job"]["status"]
            if st == "completed":
                break
            time.sleep(0.05)
        assert st == "completed"

        ing = client.post(
            "/api/v3/ingest/sku",
            json={
                "store_id": "damine",
                "sku_code": "DM-100",
                "title": "폴로 니트 M",
                "price_krw": 39000,
            },
            headers=headers,
        )
        assert ing.status_code == 200
        assert ing.json()["mode"] == "dry_run"


def test_rate_limiter_prunes_expired_blocks() -> None:
    limiter = AuthRateLimiter(max_failures=2, window_sec=10.0, block_sec=30.0)
    assert limiter.record_failure("1.2.3.4", now=100.0) is False
    assert limiter.record_failure("1.2.3.4", now=101.0) is True
    assert limiter.is_blocked("1.2.3.4", now=110.0) is True
    removed = limiter.prune(now=135.0)
    assert removed >= 1
    assert limiter.is_blocked("1.2.3.4", now=135.0) is False


def test_pwa_routes_served(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path))
    with TestClient(app) as client:
        assert client.get("/admin").status_code == 200
        assert client.get("/pickup").status_code == 200
        assert client.get("/sw.js").status_code == 200

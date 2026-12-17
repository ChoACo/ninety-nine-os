"""Regression tests verifying SWR cache invalidation never returns 'warming' fallback."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

from fastapi.testclient import TestClient
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import TtlCache, get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig


def test_invalidate_store_preserves_swr_stale_fallback_and_forces_sync_refresh() -> None:
    cache = TtlCache()
    calls = {"mc": 0, "inv": 0}

    def _compute_mc() -> dict[str, object]:
        calls["mc"] += 1
        return {"status": "ready", "version": calls["mc"]}

    # 1. Cold prime synchronously
    first = cache.get_or_set("mc:damine", 30.0, _compute_mc)
    assert first == {"status": "ready", "version": 1}

    # 2. Store mutation invalidates cache softly (must mark stale, NOT delete!)
    cache.invalidate_store("damine")

    # 3. Direct get_or_set with stale_ttl_sec=0.0 must recompute immediately (SSOT accuracy).
    synced = cache.get_or_set("mc:damine", 30.0, _compute_mc)
    assert synced == {"status": "ready", "version": 2}

    # 4. Invalidate again, then query asynchronously with SWR fallback:
    #    must serve stale snapshot {"version": 2}, NEVER {"status": "warming"}!
    cache.invalidate_store("damine")

    def _compute_mc_slow() -> dict[str, object]:
        calls["mc"] += 1
        time.sleep(0.05)
        return {"status": "ready", "version": calls["mc"]}

    swr_res = cache.get_or_set_swr_async(
        "mc:damine",
        30.0,
        300.0,
        _compute_mc_slow,
        fallback={"status": "warming"},
    )
    assert swr_res["status"] == "ready"
    assert swr_res["version"] == 2
    assert swr_res.get("status") != "warming"

    # Wait briefly for background refresh thread to populate version 3
    deadline = time.monotonic() + 2.0
    after = swr_res
    while time.monotonic() < deadline:
        after = cache.get_or_set("mc:damine", 30.0, _compute_mc)
        if after["version"] >= 3:
            break
        time.sleep(0.03)
    assert after["version"] >= 3


def test_health_readiness_fields(tmp_path: Path) -> None:
    main_db = tmp_path / "data" / "ledger" / "nnos.sqlite3"
    damine_db = tmp_path / "data_damine" / "ledger" / "nnos.sqlite3"
    for p in (main_db, damine_db):
        p.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(p)) as conn:
            conn.execute("CREATE TABLE skus (id INTEGER PRIMARY KEY);")
            conn.commit()

    get_hub_cache().get_or_set("mc:damine", 60.0, lambda: {"ok": True})
    settings = ServerSettings(
        env="test",
        dry_run=True,
        host="127.0.0.1",
        port=8802,
        auth_token="",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        res = client.get("/api/v3/health")
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["daemon_attached"] is False
        assert body["stores_ready"] is True
        assert body["cache_warmed"] is True
        assert body["cache_entries"] >= 1
        assert body["damine_2100_ready"] is True

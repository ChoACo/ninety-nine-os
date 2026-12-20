"""Cross-surface Single-Brain coherence tests (EventBus -> Cache, Pickup, Ingest, DAG)."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_app(tmp_path: Path) -> tuple[TestClient, object]:
    store_dir = tmp_path / "ninety_nine"
    store_dir.mkdir(parents=True, exist_ok=True)
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="admin-tok",
        state_dir=tmp_path / "state",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", store_dir, False)},
    )
    app = create_app(settings)
    return TestClient(app), app


def test_event_bus_mutation_auto_invalidates_store_cache_without_loop(tmp_path: Path) -> None:
    client, app = _make_app(tmp_path)
    cache = get_hub_cache()
    with client:
        cache.get_or_set_swr("mc:ninety_nine", 60.0, 600.0, lambda: {"v": 1})
        cache.get_or_set_swr("band:ninety_nine:500", 60.0, 600.0, lambda: {"v": 1})
        cache.get_or_set_swr("consolidated:7d:", 60.0, 600.0, lambda: {"v": 1})

        # Non-mutating refresh event must NOT wipe cache (prevents feedback loops)
        app.state.event_bus.publish("cache_warmed", "ninety_nine", {"ok": True})
        time.sleep(0.15)
        assert "mc:ninety_nine" in cache._entries

        # Real daemon mutation event MUST hard-invalidate store caches automatically
        app.state.event_bus.publish("band_sold_detected", "ninety_nine", {"sku_id": "s1"})
        deadline = time.monotonic() + 2.0
        while "mc:ninety_nine" in cache._entries and time.monotonic() < deadline:
            time.sleep(0.05)

        assert "mc:ninety_nine" not in cache._entries
        assert "band:ninety_nine:500" not in cache._entries
        assert "consolidated:7d:" not in cache._entries


def test_pickup_cancel_sale_daemon_path_hard_invalidates_cache(tmp_path: Path) -> None:
    client, app = _make_app(tmp_path)
    cache = get_hub_cache()

    class _StubDaemon:
        def cancel_pickup_sale(self, store_id: str, **_kwargs: object) -> dict[str, object]:
            return {"ok": True, "store_id": store_id, "cancelled": True}

    app.state.daemon_bridge = SimpleNamespace(
        is_attached=True,
        daemon=_StubDaemon(),
        status_snapshot=lambda: {"attached": True},
    )
    headers = {"Authorization": "Bearer admin-tok"}
    with client:
        cache.get_or_set_swr("pickup:ninety_nine:band:7d:", 60.0, 600.0, lambda: {"v": 1})
        cache.get_or_set_swr("mc:ninety_nine", 60.0, 600.0, lambda: {"v": 1})

        res = client.post(
            "/api/stores/ninety_nine/pickup/cancel-sale",
            json={"channel_code": "band", "item_key": "bp1", "sku_id": "s1", "reason": "노쇼"},
            headers=headers,
        )
        assert res.status_code == 200
        assert "pickup:ninety_nine:band:7d:" not in cache._entries
        assert "mc:ninety_nine" not in cache._entries


def test_single_brain_static_invariants() -> None:
    bridge_py = (REPO_ROOT / "src/nnos/v3_server/daemon_bridge.py").read_text(encoding="utf-8")
    ingest_py = (REPO_ROOT / "src/nnos/v3_server/routers/ingest.py").read_text(encoding="utf-8")
    pickup_repo = (REPO_ROOT / "src/nnos/ledger/mobile_pickup_repo.py").read_text(encoding="utf-8")
    pickup_js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")

    assert 'f"band:{sid}:500"' in bridge_py
    assert 'f"band:{sid}:40"' not in bridge_py
    assert "invalidate_store(body.store_id, hard=True)" in ingest_py
    assert "from nnos.domain.band_nickname import extract_winner_nickname" in pickup_repo
    assert (
        "from nnos.services.band_settlement_service import extract_winner_nickname"
        not in pickup_repo
    )
    assert "onAuthError:" in pickup_js
    assert 'client.setToken("")' in pickup_js

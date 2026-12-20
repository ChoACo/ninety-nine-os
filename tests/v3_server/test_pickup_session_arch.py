"""Architecture and regression tests for Store Pickup Session (/pickup)."""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.ledger import mobile_pickup_repo
from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_band_backup_dir_scandir_cache_avoids_redundant_os_scans(
    tmp_path: Path, monkeypatch
) -> None:
    folder = tmp_path / "band_backup" / "2026-12-20" / "pid123"
    folder.mkdir(parents=True, exist_ok=True)
    f0 = folder / "00_main.jpg"
    f1 = folder / "01_sub.jpg"
    f0.write_bytes(b"img0")
    f1.write_bytes(b"img1")

    mobile_pickup_repo._BAND_DIR_SCAN_CACHE.clear()
    scan_calls = {"n": 0}
    orig_scandir = os.scandir

    def _counting_scandir(path):
        scan_calls["n"] += 1
        return orig_scandir(path)

    monkeypatch.setattr(mobile_pickup_repo.os, "scandir", _counting_scandir)

    local_paths, _remote = mobile_pickup_repo._split_band_paths(
        str(f0), [str(f0), str(f1)]
    )
    assert len(local_paths) == 2
    assert local_paths[0].endswith("00_main.jpg")
    assert scan_calls["n"] == 1

    # Second call within TTL hits in-memory scandir cache
    local_paths2, _ = mobile_pickup_repo._split_band_paths(str(f0), [str(f1)])
    assert len(local_paths2) == 2
    assert scan_calls["n"] == 1


def test_consolidated_buyer_view_uses_swr_cache_and_invalidates_on_toggle(
    tmp_path: Path,
) -> None:
    store_dir = tmp_path / "damine"
    store_dir.mkdir(parents=True, exist_ok=True)
    settings = ServerSettings(
        env="prod",
        dry_run=True,
        auth_token="admin-tok",
        state_dir=tmp_path / "state",
        stores={"damine": StoreConfig("damine", "다미네옷가게", store_dir, True)},
    )
    app = create_app(settings)
    calls = {"view": 0}

    class _StubDaemon:
        def get_consolidated_buyer_view(self, **_kwargs: object) -> dict[str, object]:
            calls["view"] += 1
            return {"ok": True, "buyers": [], "call_seq": calls["view"]}

        def toggle_consolidated_pickup(self, **_kwargs: object) -> dict[str, object]:
            return {"ok": True, "toggled": True}

    app.state.daemon_bridge = SimpleNamespace(
        is_attached=True,
        daemon=_StubDaemon(),
        status_snapshot=lambda: {"attached": True},
        start=lambda: None,
        stop=lambda: None,
    )
    cache = get_hub_cache()
    cache.invalidate("consolidated:", hard=True)
    headers = {"Authorization": "Bearer admin-tok"}
    with TestClient(app) as client:
        r1 = client.get("/api/consolidated/buyer-view?period=7d", headers=headers)
        r2 = client.get("/api/consolidated/buyer-view?period=7d", headers=headers)
        assert r1.status_code == 200 and r2.status_code == 200
        assert calls["view"] == 1

        rt = client.post(
            "/api/consolidated/toggle",
            json={"source_store": "damine", "item_key": "k1", "picked_up": True},
            headers=headers,
        )
        assert rt.status_code == 200

        r3 = client.get("/api/consolidated/buyer-view?period=7d", headers=headers)
        assert r3.status_code == 200
        assert calls["view"] == 2


def test_pickup_session_frontend_static_invariants() -> None:
    idx_html = (REPO_ROOT / "src/nnos/hub/web/pickup/index.html").read_text(encoding="utf-8")
    app_js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    oq_js = (REPO_ROOT / "src/nnos/hub/web/pickup/modules/offline_queue.js").read_text(
        encoding="utf-8"
    )
    act_js = (REPO_ROOT / "src/nnos/hub/web/pickup/modules/pickup_actions.js").read_text(
        encoding="utf-8"
    )
    sess_js = (REPO_ROOT / "src/nnos/hub/web/pickup/modules/sessions.js").read_text(
        encoding="utf-8"
    )

    assert 'id="refreshBtn"' in idx_html
    assert 'id="logoutBtn"' in idx_html
    assert "nnos_handoff_store" in app_js
    assert "teardownConsolidatedSession()" in app_js
    assert "hooks.refreshActiveSessionOrPickup" in app_js

    assert "flushInFlight" in oq_js
    assert "err?.status === 401" in oq_js
    assert "client.invalidateCache" in oq_js

    assert ', "error")' not in act_js
    assert "hooks.refreshActiveSessionOrPickup" in act_js
    assert "state.sse?.close()" in act_js

    assert "cacheMs:" not in sess_js
    assert "apiFetchCached" in sess_js

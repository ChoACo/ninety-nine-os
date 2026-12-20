"""Architecture and regression tests for Admin System Tab (tokens/diagnostics/ops)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.config import ServerSettings, StoreConfig

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_app(tmp_path: Path, *, env: str = "test") -> tuple[TestClient, dict[str, int]]:
    store_dir = tmp_path / "ninety_nine"
    store_dir.mkdir(parents=True, exist_ok=True)
    settings = ServerSettings(
        env=env,
        dry_run=True,
        auth_token="admin-tok",
        state_dir=tmp_path / "state",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", store_dir, False)},
    )
    app = create_app(settings)
    calls = {"health_snapshot": 0, "cleanup": 0}

    class _StubDaemon:
        def health_snapshot(self) -> dict[str, object]:
            calls["health_snapshot"] += 1
            return {
                "stores": {"ninety_nine": {"band_connected": 2, "band_total": 2}},
                "band_session_alerts": [
                    {"store_id": "ninety_nine", "account_id": "slot2", "reason": "세션 만료"}
                ],
            }

        def run_storage_cleanup(self, *, dry_run: bool = False) -> dict[str, object]:
            calls["cleanup"] += 1
            return {"ok": True, "dry_run": dry_run, "removed_files": 2, "freed_mb": 1.5}

    app.state.daemon_bridge = SimpleNamespace(
        is_attached=True,
        daemon=_StubDaemon(),
        status_snapshot=lambda: {"attached": True},
    )
    return TestClient(app), calls


def test_diagnostics_calls_health_snapshot_once_and_accurate_fk_ok(tmp_path: Path) -> None:
    client, calls = _make_app(tmp_path)
    headers = {"Authorization": "Bearer admin-tok"}
    with client:
        # Seed a backup file without fk_ok in scheduler summary
        bk_dir = tmp_path / "ninety_nine" / "backups_v3"
        bk_dir.mkdir(parents=True, exist_ok=True)
        (bk_dir / "ninety_nine_20261220.sqlite3").write_bytes(b"sqlite")

        res = client.get("/api/hub/diagnostics", headers=headers)
        assert res.status_code == 200
        body = res.json()
        assert calls["health_snapshot"] == 1
        sh = body["store_health"]["ninety_nine"]
        assert sh["backup_ok"] is True
        assert sh["backup_fk_ok"] is False
        assert sh["band_connected"] == 2
        assert len(body["band_session_alerts"]) == 1


def test_storage_cleanup_and_configure_reboot_hard_invalidate_caches(tmp_path: Path) -> None:
    client, _calls = _make_app(tmp_path)
    headers = {"Authorization": "Bearer admin-tok"}
    cache = get_hub_cache()
    with client:
        cache.get_or_set_swr("hub:storage", 60.0, 600.0, lambda: {"stale": True})
        cache.get_or_set_swr("diag:hub", 60.0, 600.0, lambda: {"stale": True})

        r1 = client.post("/api/hub/storage/cleanup", json={"dry_run": True}, headers=headers)
        assert r1.status_code == 200
        assert "hub:storage" not in cache._entries
        assert "diag:hub" not in cache._entries

        cache.get_or_set_swr("diag:hub", 60.0, 600.0, lambda: {"stale": True})
        r2 = client.post("/api/hub/system/configure-reboot", headers=headers)
        assert r2.status_code == 200
        assert "diag:hub" not in cache._entries


def test_system_frontend_static_invariants() -> None:
    sys_js = (REPO_ROOT / "src/nnos/hub/web/admin/tabs/system.js").read_text(encoding="utf-8")
    ops_js = (REPO_ROOT / "src/nnos/hub/web/admin/tabs/system_ops.js").read_text(encoding="utf-8")
    qr_js = (REPO_ROOT / "src/nnos/hub/web/admin/core/qr_modal.js").read_text(encoding="utf-8")
    hud_js = (REPO_ROOT / "src/nnos/hub/web/shared/hud.js").read_text(encoding="utf-8")

    assert "hubChromeCleanupBtn" in sys_js
    assert "hubSessionWatchdogBtn" in sys_js
    assert "sysRetryTokensBtn" in sys_js
    assert "sysRetryDiagBtn" in sys_js
    assert "band_session_alerts" in sys_js

    assert ', "error")' not in ops_js
    assert "window.confirm" in ops_js
    assert "/api/hub/chrome/cleanup" in ops_js
    assert "/api/hub/sessions/watchdog" in ops_js
    assert "로그 불러오기 실패" in ops_js

    assert "showToast(toastHost, state.qrUrl)" not in qr_js
    assert "21:30 열기" not in hud_js
    assert "22:00 비상 열기" in hud_js

"""Tests for v3 system metrics, CPU/RAM overload guard, and remote reboot."""

from __future__ import annotations

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig
from nnos.v3_server.system_guard import SystemOverloadGuard, get_system_metrics


def test_get_system_metrics_shape() -> None:
    m = get_system_metrics()
    assert "cpu_pct" in m
    assert "ram_used_pct" in m
    assert "ram_used_gb" in m
    assert "ram_total_gb" in m
    assert "os_uptime_sec" in m


def test_overload_guard_triggers_after_three_high_ticks_and_respects_cooldown() -> None:
    guard = SystemOverloadGuard(
        cpu_threshold=88.0,
        ram_threshold=90.0,
        sustained_ticks=3,
        cooldown_sec=600.0,
        enabled=False,
    )
    high = {"cpu_pct": 95.0, "ram_used_pct": 70.0}
    assert guard.evaluate_sample(high, now_mono=100.0) is False
    assert guard.evaluate_sample(high, now_mono=160.0) is False
    assert guard.evaluate_sample(high, now_mono=220.0) is True
    assert guard.status()["total_interventions"] == 1
    # Still within 600s cooldown -> should not fire again
    assert guard.evaluate_sample(high, now_mono=280.0) is False
    # After cooldown -> fires again
    assert guard.evaluate_sample(high, now_mono=900.0) is True
    assert guard.status()["total_interventions"] == 2


def test_diagnostics_and_reboot_endpoints(tmp_path) -> None:
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="test-admin-tok",
        stores={"ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False)},
    )
    app = create_app(settings)
    headers = {"Authorization": "Bearer test-admin-tok"}
    with TestClient(app) as client:
        diag = client.get("/api/hub/diagnostics", headers=headers)
        assert diag.status_code == 200
        body = diag.json()
        assert "cpu_pct" in body
        assert "ram_used_pct" in body
        assert "os_uptime_sec" in body
        assert "system_metrics" in body

        reb = client.post("/api/hub/system/reboot", headers=headers, json={"force": True})
        assert reb.status_code == 200
        assert reb.json()["ok"] is True
        assert reb.json().get("dry_run") is True

        cfg = client.post("/api/hub/system/configure-reboot", headers=headers, json={})
        assert cfg.status_code == 200
        assert cfg.json()["ok"] is True

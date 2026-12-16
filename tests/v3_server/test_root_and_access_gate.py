"""Tests for killing root test page (/) and local-IP vs external web access gate."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


def test_root_test_page_returns_404_and_access_gate_checks_ip(tmp_path: Path) -> None:
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="test-admin-tok",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
        },
    )
    app = create_app(settings)
    with TestClient(app) as client:
        r_root = client.get("/")
        assert r_root.status_code == 404
        assert "404 Not Found" in r_root.text

        r_idx = client.get("/index.html")
        assert r_idx.status_code == 404

        r_local = client.get("/api/client/access-check")
        assert r_local.status_code == 200
        assert r_local.json()["web_allowed"] is True

        r_lan = client.get(
            "/api/client/access-check",
            headers={"X-Forwarded-For": "192.168.0.25"},
        )
        assert r_lan.status_code == 200
        assert r_lan.json()["web_allowed"] is True

        r_ext = client.get(
            "/api/client/access-check",
            headers={"CF-Connecting-IP": "8.8.8.8"},
        )
        assert r_ext.status_code == 200
        assert r_ext.json()["web_allowed"] is False

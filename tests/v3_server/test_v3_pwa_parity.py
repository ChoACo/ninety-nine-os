"""Regression tests for PWA v4 wire-format parity on v3 server."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


def _build_settings(tmp_path: Path) -> ServerSettings:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    nn_dir.mkdir(parents=True, exist_ok=True)
    dm_dir.mkdir(parents=True, exist_ok=True)
    return ServerSettings(
        env="test",
        host="127.0.0.1",
        port=8800,
        auth_token="admin-secret-token",
        attach_daemon=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig(
                store_id="ninety_nine",
                display_name="Ninety-Nine Vintage",
                data_dir=nn_dir,
            ),
            "damine": StoreConfig(
                store_id="damine",
                display_name="Damine",
                data_dir=dm_dir,
            ),
        },
    )


def test_api_stores_returns_string_list_and_access_check(tmp_path: Path) -> None:
    app = create_app(_build_settings(tmp_path))
    with TestClient(app) as client:
        ac = client.get("/api/client/access-check")
        assert ac.status_code == 200
        assert ac.json()["allowed"] is True

        res = client.get(
            "/api/stores",
            headers={"Authorization": "Bearer admin-secret-token"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["stores"] == ["ninety_nine", "damine"]
        assert all(isinstance(s, str) for s in body["stores"])
        assert len(body["store_details"]) == 2


def test_self_update_dry_run(tmp_path: Path) -> None:
    app = create_app(_build_settings(tmp_path))
    with TestClient(app) as client:
        res = client.post(
            "/api/hub/self-update",
            json={"branch": "v3"},
            headers={"Authorization": "Bearer admin-secret-token"},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["ok"] is True
        assert body["dry_run"] is True

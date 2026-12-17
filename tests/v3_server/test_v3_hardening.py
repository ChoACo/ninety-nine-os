"""Verification suite for 24/7 server hardening: logs, backups+mirror, alerts, RBAC tokens."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


def _make_hardening_settings(tmp_path: Path) -> ServerSettings:
    for folder in ("data", "data_damine"):
        db_file = tmp_path / folder / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(db_file)) as conn:
            conn.execute("CREATE TABLE skus (sku_id TEXT PRIMARY KEY);")
            conn.commit()
    return ServerSettings(
        env="test",
        dry_run=True,
        auth_token="master-tok-99",
        backup_mirror_dir=tmp_path / "gdrive_mirror",
        state_dir=tmp_path / "v3_state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )


def test_backup_mirror_notifications_and_diagnostics(tmp_path: Path) -> None:
    app = create_app(_make_hardening_settings(tmp_path))
    headers = {"Authorization": "Bearer master-tok-99"}
    with TestClient(app) as client:
        b = client.post("/api/v3/ops/backup-all", headers=headers)
        assert b.status_code == 200
        body = b.json()
        assert body["ok"] is True
        assert Path(body["stores"]["ninety_nine"]["mirrored_path"]).is_file()
        assert Path(body["stores"]["damine"]["mirrored_path"]).is_file()

        noti = client.get("/api/v3/notifications", headers=headers).json()
        assert noti["unread_count"] >= 1
        assert noti["items"][0]["category"] == "backup"

        marked = client.post("/api/v3/notifications/read", json={}, headers=headers).json()
        assert marked["unread_count"] == 0

        diag = client.get("/api/v3/diagnostics", headers=headers).json()
        assert diag["ok"] is True
        assert diag["scheduler"]["running"] is True

        tail = client.get("/api/v3/ops/logs/tail?lines=20", headers=headers)
        assert tail.status_code == 200


def test_rbac_sub_token_lifecycle(tmp_path: Path) -> None:
    app = create_app(_make_hardening_settings(tmp_path))
    headers = {"Authorization": "Bearer master-tok-99"}
    with TestClient(app) as client:
        c = client.post(
            "/api/hub/tokens",
            json={"label": "매장직원폰", "role": "pickup", "store_scope": "all"},
            headers=headers,
        )
        assert c.status_code == 200
        tok_id = c.json()["token"]["token_id"]

        qr = client.get(f"/api/hub/tokens/{tok_id}/qr", headers=headers)
        assert qr.status_code == 200
        assert "svg" in qr.text.lower()

        rot = client.post(f"/api/hub/tokens/{tok_id}/rotate", headers=headers)
        assert rot.status_code == 200

        rev = client.post(f"/api/hub/tokens/{tok_id}/revoke", headers=headers)
        assert rev.status_code == 200

"""Verification suite for DaemonBridge, channel endpoints, and live job delegation."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


class _FakeDaemon:
    def __init__(self) -> None:
        self.paused_calls: list[tuple[str, bool]] = []
        self.scan_calls: list[tuple[str, str]] = []

    @property
    def is_loop_running(self) -> bool:
        return True

    @property
    def uptime_sec(self) -> float:
        return 42.5

    @property
    def store_ids(self) -> list[str]:
        return ["ninety_nine", "damine"]

    def stop(self, *, timeout_sec: float = 3.0) -> None:
        return None

    def get_band_overview(self, store_id: str, *, limit: int = 40) -> dict[str, Any]:
        return {"store_id": store_id, "limit": limit, "posts": 12}

    def get_pickup_sold(self, store_id: str, *, channel: str = "band") -> dict[str, Any]:
        return {"store_id": store_id, "channel": channel, "items": []}

    def get_clockwork_status(self, store_id: str) -> dict[str, Any]:
        return {"store_id": store_id, "paused": False}

    def set_clockwork_paused(self, store_id: str, *, paused: bool) -> dict[str, Any]:
        self.paused_calls.append((store_id, paused))
        return {"paused": paused}

    def start_band_scan(self, store_id: str, *, mode: str = "incremental") -> dict[str, Any]:
        self.scan_calls.append((store_id, mode))
        return {"started": True, "mode": mode}


def _make_settings(tmp_path: Path, *, dry_run: bool = False) -> ServerSettings:
    return ServerSettings(
        env="test",
        dry_run=dry_run,
        attach_daemon=False,
        auth_token="tok-4",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )


def test_detached_daemon_returns_503(tmp_path: Path) -> None:
    app = create_app(_make_settings(tmp_path, dry_run=True))
    headers = {"Authorization": "Bearer tok-4"}
    with TestClient(app) as client:
        st = client.get("/api/v3/daemon/status", headers=headers).json()
        assert st["daemon"]["attached"] is False
        assert (
            client.get("/api/v3/channels/damine/band/overview", headers=headers).status_code
            == 503
        )


def test_attached_daemon_channels_and_job_delegation(tmp_path: Path) -> None:
    fake = _FakeDaemon()
    app = create_app(_make_settings(tmp_path, dry_run=False), daemon=fake)
    headers = {"Authorization": "Bearer tok-4"}
    with TestClient(app) as client:
        st = client.get("/api/v3/daemon/status", headers=headers).json()
        assert st["daemon"]["attached"] is True
        assert st["daemon"]["loop_running"] is True

        ov = client.get("/api/v3/channels/damine/band/overview?limit=15", headers=headers).json()
        assert ov["data"]["posts"] == 12

        p_res = client.post(
            "/api/v3/channels/damine/clockwork/pause",
            json={"paused": True},
            headers=headers,
        )
        assert p_res.status_code == 200
        assert fake.paused_calls == [("damine", True)]

        job_res = client.post(
            "/api/v3/jobs",
            json={"store_id": "damine", "job_type": "band_scan", "payload": {"mode": "full"}},
            headers=headers,
        )
        job_id = job_res.json()["job"]["job_id"]
        for _ in range(20):
            cur = client.get(f"/api/v3/jobs/{job_id}", headers=headers).json()["job"]
            if cur["status"] == "completed":
                break
            time.sleep(0.05)
        assert cur["status"] == "completed"
        assert fake.scan_calls == [("damine", "full")]

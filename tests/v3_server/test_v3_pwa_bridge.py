"""Verification suite for RBAC isolation, full PWA v4 routes, media proxy, and Web Push."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig


class _FullFakeDaemon:
    @property
    def is_loop_running(self) -> bool:
        return True

    @property
    def uptime_sec(self) -> float:
        return 100.0

    @property
    def store_ids(self) -> list[str]:
        return ["ninety_nine", "damine"]

    def stop(self, *, timeout_sec: float = 3.0) -> None:
        return None

    def get_mission_control(self, store_id: str) -> dict[str, Any]:
        return {"ok": True, "store_id": store_id}

    def get_pickup_sold(self, store_id: str, **kwargs: Any) -> dict[str, Any]:
        ch = kwargs.get("channel", "band")
        return {"ok": True, "store_id": store_id, "channel": ch, "items": []}

    def get_consolidated_buyer_view(
        self, *, period: str = "7d", target_date: str = ""
    ) -> dict[str, Any]:
        return {"ok": True, "period": period, "buyers": []}

    def get_media_image(
        self, store_id: str, *, kind: str, entity_id: str, index: int = 0, size: str = "thumb"
    ) -> tuple[bytes, str]:
        return (b"\x89PNG\r\n\x1a\nfake", "image/png")

    def start_band_scan(self, store_id: str, **kwargs: Any) -> dict[str, Any]:
        return {"ok": True, "store_id": store_id}


def test_rbac_pickup_isolation_and_pwa_routes(tmp_path: Path) -> None:
    settings = ServerSettings(
        env="test",
        dry_run=True,
        auth_token="admin-master-007",
        state_dir=tmp_path / "v3_state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "나인티나인", tmp_path / "data", False),
            "damine": StoreConfig("damine", "다미네옷가게", tmp_path / "data_damine", True),
        },
    )
    app = create_app(settings, daemon=_FullFakeDaemon())
    admin_h = {"Authorization": "Bearer admin-master-007"}

    with TestClient(app) as client:
        # 1) Create Pickup staff sub-token
        tok_res = client.post(
            "/api/hub/tokens",
            json={"label": "직원A", "role": "pickup", "store_scope": "all"},
            headers=admin_h,
        )
        assert tok_res.status_code == 200
        staff_token = tok_res.json()["token"]["token"]
        staff_h = {"Authorization": f"Bearer {staff_token}"}

        # 2) Pickup staff CAN access whoami, pickup, consolidated, and media
        who = client.get("/api/auth/whoami", headers=staff_h).json()
        assert who["role"] == "pickup"
        assert client.get("/api/stores/damine/pickup/sold", headers=staff_h).status_code == 200
        assert client.get("/api/consolidated/buyer-view", headers=staff_h).status_code == 200
        media = client.get(f"/api/stores/damine/media/sku/123?token={staff_token}")
        assert media.status_code == 200
        assert media.headers["content-type"] == "image/png"

        # 3) Pickup staff CANNOT access admin-only endpoints (403 Forbidden)
        assert client.get("/api/hub/tokens", headers=staff_h).status_code == 403
        assert client.get("/api/stores/damine/mission-control", headers=staff_h).status_code == 403

        # 4) Admin CAN access mission-control, band scan job enqueue, and VAPID key
        assert client.get("/api/stores/damine/mission-control", headers=admin_h).status_code == 200
        scan = client.post("/api/stores/damine/band/scan/start", headers=admin_h)
        assert scan.status_code == 200
        assert client.get("/api/push/vapid-public-key").status_code == 200

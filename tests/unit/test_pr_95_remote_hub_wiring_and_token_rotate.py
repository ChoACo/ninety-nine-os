"""Tests for PR-95: Main PC <-> 24/7 Laptop Hub live wiring & remote token rotation."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from nnos.domain.entities import kst_now
from nnos.ledger.hub_sync_repo import (
    read_local_outbound_changes,
    register_synced_media,
    upsert_sku_from_workstation,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATIONS_DIR = REPO_ROOT / "src" / "nnos" / "ledger" / "migrations"


class _MiniDb:
    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        conn = sqlite3.connect(str(db_path))
        try:
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                conn.executescript(sql_file.read_text(encoding="utf-8"))
            conn.commit()
        finally:
            conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_connection(self):
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def close(self) -> None:
        return None


class _DummyEngine:
    def pick_next_due_gear(self):
        return None


def _make_runtime(tmp_path: Path, name: str) -> SimpleNamespace:
    root = tmp_path / name
    root.mkdir(parents=True, exist_ok=True)
    db = _MiniDb(root / "ledger.db")
    storage = SimpleNamespace(app_root=root, media_root=root / "media")
    storage.media_root.mkdir(parents=True, exist_ok=True)
    return SimpleNamespace(db=db, storage=storage)


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Hub daemon imports Python 3.12 modules")
def test_remote_token_rotation_zero_downtime(tmp_path: Path) -> None:
    from nnos.hub.api_server import HubApiServer
    from nnos.hub.daemon import HeadlessHubDaemon
    from nnos.hub.sync_client import RemoteHubSyncClient

    hub_rt = _make_runtime(tmp_path, "hub_rotate")
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": hub_rt},
        engines={"ninety_nine": _DummyEngine()},
    )
    persisted: list[str] = []
    initial_token = "initial-hub-token-12345678"
    server = HubApiServer(
        daemon,
        host="127.0.0.1",
        port=0,
        api_token=initial_token,
        on_token_rotated=persisted.append,
    )
    host, port = server.start()
    try:
        base_url = f"http://{host}:{port}"
        client = RemoteHubSyncClient(base_url, initial_token)
        assert client.list_stores() == ["ninety_nine"]

        # Reject too-short custom token with 400
        req_bad = Request(
            f"{base_url}/api/hub/token/rotate",
            data=json.dumps({"new_token": "short"}).encode("utf-8"),
            headers={
                "Authorization": f"Bearer {initial_token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with pytest.raises(HTTPError) as exc_info:
            urlopen(req_bad, timeout=5.0)
        assert exc_info.value.code == 400

        # Rotate remotely (auto-generated token)
        rotated_res = client.rotate_remote_token()
        assert rotated_res["ok"] is True
        new_token = rotated_res["token"]
        assert new_token != initial_token
        assert len(new_token) >= 16
        assert persisted == [new_token]
        assert client.api_token == new_token

        # Old token must be rejected immediately (401)
        old_client = RemoteHubSyncClient(base_url, initial_token)
        with pytest.raises(HTTPError) as exc_old:
            old_client.list_stores()
        assert exc_old.value.code == 401

        # New token works immediately without server restart
        assert client.list_stores() == ["ninety_nine"]
    finally:
        server.stop()
        hub_rt.db.close()


def test_read_local_outbound_changes_detects_new_sku_and_media(tmp_path: Path) -> None:
    pc_rt = _make_runtime(tmp_path, "pc_outbound")
    try:
        upsert_sku_from_workstation(
            pc_rt.db,
            {
                "sku_id": "sku-out-001",
                "sku_code": "NN-OUT-001",
                "title": "Carhartt Jacket",
                "brand": "Carhartt",
                "base_list_price_krw": 89000,
                "state": "LISTED",
            },
        )
        photo_file = pc_rt.storage.media_root / "sku-out-001.jpg"
        photo_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")
        register_synced_media(
            pc_rt.db,
            sku_id="sku-out-001",
            file_path=str(photo_file),
            sha256_hex="deadbeef0001",
            media_id="media-out-001",
        )

        outbound = read_local_outbound_changes(
            pc_rt.db,
            since_iso="2026-01-01T00:00:00+09:00",
        )
        assert len(outbound["skus"]) == 1
        assert outbound["skus"][0]["sku_id"] == "sku-out-001"
        assert len(outbound["media"]) == 1
        assert outbound["media"][0]["media_id"] == "media-out-001"

        # Strictly greater cursor returns empty
        future = read_local_outbound_changes(
            pc_rt.db,
            since_iso="2099-01-01T00:00:00+09:00",
        )
        assert future["skus"] == []
        assert future["media"] == []
    finally:
        pc_rt.db.close()


@pytest.mark.skipif(sys.version_info < (3, 12), reason="Hub daemon imports Python 3.12 modules")
def test_workstation_sync_coordinator_push_pull_and_loop_prevention(tmp_path: Path) -> None:
    from nnos.hub.api_server import HubApiServer
    from nnos.hub.daemon import HeadlessHubDaemon
    from nnos.hub.sync_client import RemoteHubSyncClient, WorkstationSyncCoordinator
    from nnos.ledger.mobile_pickup_repo import set_pickup_mark

    hub_rt = _make_runtime(tmp_path, "hub_store")
    pc_rt = _make_runtime(tmp_path, "pc_store")
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": hub_rt},
        engines={"ninety_nine": _DummyEngine()},
    )
    token = "workstation-sync-token-123456"
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token=token)
    host, port = server.start()
    try:
        client = RemoteHubSyncClient(f"http://{host}:{port}", token)
        coord = WorkstationSyncCoordinator(
            client,
            store_dbs={"ninety_nine": pc_rt.db},
            push_interval_sec=10.0,
        )
        coord._push_cursors["ninety_nine"] = "2026-01-01T00:00:00+09:00"

        # 1) Main PC creates a SKU + local studio image
        upsert_sku_from_workstation(
            pc_rt.db,
            {
                "sku_id": "sku-pc-001",
                "sku_code": "NN-PC-001",
                "title": "Polo Knit",
                "brand": "Polo Ralph Lauren",
                "base_list_price_krw": 49000,
                "state": "LISTED",
            },
        )
        photo_file = pc_rt.storage.media_root / "sku-pc-001.jpg"
        photo_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEGDATA")
        register_synced_media(
            pc_rt.db,
            sku_id="sku-pc-001",
            file_path=str(photo_file),
            sha256_hex="abc123def456",
            media_id="media-pc-001",
        )

        # Push Main PC -> Hub
        pushed = coord.push_store_once("ninety_nine")
        assert pushed == {"skus": 1, "media": 1}

        # Verify Hub DB received the SKU and media
        with hub_rt.db.read_connection() as conn:
            row = conn.execute(
                "SELECT title, base_list_price_krw FROM skus WHERE sku_id = ?",
                ("sku-pc-001",),
            ).fetchone()
            assert row is not None
            assert row["title"] == "Polo Knit"
            assert row["base_list_price_krw"] == 49000
            m_row = conn.execute(
                "SELECT media_id FROM sku_media WHERE sku_id = ?",
                ("sku-pc-001",),
            ).fetchone()
            assert m_row is not None

        # 2) Hub updates SKU state & pickup mark (e.g. from phone PWA)
        upsert_sku_from_workstation(
            hub_rt.db,
            {
                "sku_id": "sku-pc-001",
                "sku_code": "NN-PC-001",
                "title": "Polo Knit",
                "brand": "Polo Ralph Lauren",
                "base_list_price_krw": 49000,
                "state": "SOLD",
                "final_sold_price": 45000,
                "sold_channel": "band",
                "updated_at": kst_now().isoformat(),
            },
        )
        set_pickup_mark(hub_rt.db, channel_code="band", item_key="sku-pc-001", picked_up=True)

        # Pull Hub -> Main PC
        pulled = coord.pull_store_once("ninety_nine")
        assert pulled is not None
        assert pulled["applied"]["skus"] >= 1
        assert pulled["applied"]["pickup_marks"] >= 1

        with pc_rt.db.read_connection() as conn:
            pc_row = conn.execute(
                "SELECT state, final_sold_price FROM skus WHERE sku_id = ?",
                ("sku-pc-001",),
            ).fetchone()
            assert pc_row is not None
            assert pc_row["state"] == "SOLD"
            assert pc_row["final_sold_price"] == 45000

        # 3) Loop prevention: pushing again must NOT echo the pulled SKU back
        echo_push = coord.push_store_once("ninety_nine")
        assert echo_push == {"skus": 0, "media": 0}
    finally:
        server.stop()
        hub_rt.db.close()
        pc_rt.db.close()


def test_pr95_ui_wiring_and_architecture_invariants() -> None:
    settings_src = (REPO_ROOT / "src/nnos/hud/views/settings_view.py").read_text(encoding="utf-8")
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    hub_sync_src = (REPO_ROOT / "src/nnos/hub/sync_client.py").read_text(encoding="utf-8")

    # Zero-Qt in nnos.hub
    assert "PyQt6" not in hub_sync_src
    assert "nnos.hud" not in hub_sync_src
    # Zero raw SQL in settings/app
    assert "import sqlite3" not in settings_src
    assert "import sqlite3" not in app_src

    # Remote hub controls & remote token rotation wired in SettingsView
    assert "remote_hub_config_changed" in settings_src
    assert "remote_hub_sync_requested" in settings_src
    assert "_rotate_remote_hub_token" in settings_src
    assert "remote_hub_enabled" in settings_src

    # WorkstationSyncCoordinator wired in MultiStoreHostWindow
    assert "WorkstationSyncCoordinator" in app_src
    assert "_configure_remote_hub_sync" in app_src
    assert "_trigger_remote_hub_sync_now" in app_src

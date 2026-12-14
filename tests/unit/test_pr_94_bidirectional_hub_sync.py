"""Unit & HTTP integration tests for PR-94: Bidirectional Hub Sync & Lightweight Server."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from nnos.ledger.hub_sync_repo import (
    apply_sync_delta,
    read_sync_delta,
    register_synced_media,
    upsert_sku_from_workstation,
)

KST = timezone(timedelta(hours=9))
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


def test_lightweight_hub_packaging_and_scripts() -> None:
    req_file = REPO_ROOT / "requirements-hub.txt"
    assert req_file.is_file()
    reqs = req_file.read_text(encoding="utf-8").lower()
    assert "pyqt6" not in reqs
    assert "torch" not in reqs
    assert "transformers" not in reqs
    assert "pillow" in reqs
    assert "httpx" in reqs

    pack_script = (REPO_ROOT / "scripts" / "pack_hub_seed.ps1").read_text(encoding="utf-8")
    assert '--exclude="models"' in pack_script
    assert '--exclude="cold_archive"' in pack_script

    install_script = (REPO_ROOT / "scripts" / "install_hub_laptop.ps1").read_text(encoding="utf-8")
    assert "requirements-hub.txt" in install_script
    assert "--no-deps" in install_script


def test_bidirectional_repo_upsert_and_delta_merge(tmp_path: Path) -> None:
    hub_db = _MiniDb(tmp_path / "hub.sqlite3")
    pc_db = _MiniDb(tmp_path / "pc.sqlite3")
    now = datetime(2026, 4, 15, 16, 0, 0, tzinfo=KST)

    # 1. Main PC pushes a new analyzed SKU + listing to Hub DB
    res = upsert_sku_from_workstation(
        hub_db,
        {
            "sku_id": "sku-sync-1",
            "sku_code": "NN-901",
            "state": "LISTED",
            "title": "나이키 ACG 아노락",
            "brand": "Nike",
            "size": "L",
            "base_list_price_krw": 55_000,
            "updated_at": now.isoformat(),
            "listings": [
                {
                    "listing_id": "lst-901",
                    "channel_code": "bunjang",
                    "remote_listing_id": "bj-901",
                    "listed_price_krw": 55_000,
                    "listing_status": "ACTIVE",
                    "updated_at": now.isoformat(),
                }
            ],
        },
    )
    assert res["sku_id"] == "sku-sync-1"
    assert res["listings_upserted"] == 1

    reg = register_synced_media(
        hub_db,
        sku_id="sku-sync-1",
        media_id="med-901",
        file_path=str(tmp_path / "synced_photo.jpg"),
        sha256_hex="abc123",
    )
    assert reg["media_id"] == "med-901"

    # 2. Hub reads delta and Main PC merges it into its local DB
    delta = read_sync_delta(hub_db, since_iso="")
    assert delta["counts"]["skus"] == 1
    assert delta["counts"]["listings"] == 1

    applied = apply_sync_delta(pc_db, delta)
    assert applied["skus"] == 1
    assert applied["listings"] == 1

    with pc_db.read_connection() as conn:
        row = conn.execute(
            "SELECT sku_code, title FROM skus WHERE sku_id = 'sku-sync-1'"
        ).fetchone()
        assert row is not None
        assert row["sku_code"] == "NN-901"
        assert row["title"] == "나이키 ACG 아노락"


def test_live_http_bidirectional_sync_client_and_server(tmp_path: Path) -> None:
    try:
        from nnos.hub.api_server import HubApiServer
        from nnos.hub.daemon import HeadlessHubDaemon
        from nnos.hub.sync_client import RemoteHubSyncClient
    except SyntaxError:
        pytest.skip("Python 3.12 syntax in transitive channel imports requires Python 3.12")

    hub_root = tmp_path / "hub_store"
    hub_root.mkdir()
    hub_db = _MiniDb(hub_root / "nnos.sqlite3")
    pc_db = _MiniDb(tmp_path / "pc.sqlite3")

    sample_img = tmp_path / "workstation_photo.jpg"
    Image.new("RGB", (600, 600), (30, 140, 90)).save(sample_img, format="JPEG")

    runtime = SimpleNamespace(db=hub_db, storage=SimpleNamespace(app_root=hub_root))
    fake_engine = SimpleNamespace(
        telemetry_status=lambda: {"state": "IDLE"},
        recent_activity=lambda limit=20: [],
        _gears=(),
    )
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": fake_engine},
    )
    server = HubApiServer(daemon, host="127.0.0.1", port=0, api_token="sync-tok")
    host, port = server.start()
    try:
        client = RemoteHubSyncClient(f"http://{host}:{port}", api_token="sync-tok")
        assert client.health()["ok"] is True

        with daemon.event_bus.subscribe() as sub_q:
            pushed = client.push_sku(
                "ninety_nine",
                {
                    "sku_id": "sku-rt-1",
                    "sku_code": "NN-999",
                    "state": "LISTED",
                    "title": "스톤아일랜드 맨투맨",
                    "brand": "Stone Island",
                    "size": "XL",
                    "base_list_price_krw": 120_000,
                },
            )
            assert pushed["sku_code"] == "NN-999"

            media_res = client.push_media_file(
                "ninety_nine",
                sku_id="sku-rt-1",
                file_path=sample_img,
            )
            assert Path(media_res["file_path"]).is_file()

            pulled = client.pull_and_apply_delta("ninety_nine", pc_db)
            assert pulled["applied"]["skus"] == 1

            events = []
            while not sub_q.empty():
                events.append(sub_q.get_nowait().event_type)
            assert "sku_synced" in events
            assert "media_synced" in events
    finally:
        server.stop()

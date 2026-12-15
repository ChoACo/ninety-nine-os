"""PR-140: Live OS ↔ Hub connection, channeling & media pipeline telemetry board tests."""

from __future__ import annotations

import io
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from nnos.hub import daemon as daemon_mod
from nnos.hub.daemon import HeadlessHubDaemon

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_jpeg_bytes(color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (32, 32), color=color).save(buf, format="JPEG")
    return buf.getvalue()


class _MiniDb:
    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        conn = sqlite3.connect(db_path)
        conn.row_factory = sqlite3.Row
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sku_media (
                media_id TEXT PRIMARY KEY,
                sku_id TEXT,
                file_path TEXT,
                sort_order INTEGER DEFAULT 0,
                is_primary INTEGER DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS band_posts (
                band_post_id TEXT PRIMARY KEY,
                sku_id TEXT,
                thumbnail_path TEXT,
                photo_urls_json TEXT
            );
            """
        )
        conn.commit()
        conn.close()

    @contextmanager
    def read_connection(self):
        conn = sqlite3.connect(self._db_path)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()


class _StubEngine:
    def telemetry_status(self) -> dict[str, object]:
        return {
            "state": "IDLE",
            "active_label": "대기 중",
            "last_summary": "정상 완료",
            "paused": False,
        }

    def recent_activity(self, *, limit: int = 12) -> list[dict[str, object]]:
        return []


def _build_daemon(tmp_path: Path) -> tuple[HeadlessHubDaemon, Path]:
    store_root = tmp_path / "data"
    (store_root / "media_vault").mkdir(parents=True, exist_ok=True)
    db = _MiniDb(store_root / "ledger.db")

    def _open_login(channel: str, action: str) -> str:
        if action == "status:default":
            return "로그인됨 (12-15 23:20)"
        return "로그인 미확인 (세션 검증 필요)"

    runtime = SimpleNamespace(
        db=db,
        storage=SimpleNamespace(app_root=store_root),
        open_channel_login=_open_login,
    )
    d = HeadlessHubDaemon(
        runtimes={"ninety_nine": runtime},
        engines={"ninety_nine": _StubEngine()},
    )
    return d, store_root


def test_live_ops_workstation_channel_and_media_telemetry_e2e(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    d, store_root = _build_daemon(tmp_path)

    # 1. Initial offline / standby state
    snap0 = d.get_live_ops_status("ninety_nine")
    assert snap0["workstation"]["connected"] is False
    assert snap0["workstation"]["total_sync_calls"] == 0
    assert snap0["media_pipeline"]["source_mode"] == "standby"
    assert snap0["media_pipeline"]["active_fetches"] == 0
    assert len(snap0["channels"]["band_accounts"]) == 2
    assert snap0["channels"]["band_accounts"][0]["connected"] is True
    assert snap0["channels"]["band_accounts"][1]["connected"] is False

    # 2. Main PC OS heartbeat recorded
    d._record_workstation_activity(
        "ninety_nine",
        "media_upload",
        "메인 PC 사진 업로드 · front.jpg (SKU-1)",
        is_media_upload=True,
    )
    snap1 = d.get_live_ops_status("ninety_nine")
    assert snap1["workstation"]["connected"] is True
    assert snap1["workstation"]["total_sync_calls"] == 1
    assert snap1["workstation"]["total_media_uploads"] == 1
    assert any(ev["source"] == "main_pc" for ev in snap1["live_feed"])

    # 3. Priority 1: Main PC local photo served from media_vault
    local_img = store_root / "media_vault" / "main_front.jpg"
    local_img.write_bytes(_make_jpeg_bytes((20, 180, 90)))
    monkeypatch.setattr(daemon_mod, "list_band_media_files", lambda _db, _eid: [str(local_img)])
    raw, ctype = d.get_media_image("ninety_nine", kind="band", entity_id="BP-1", index=0)
    assert raw and ctype.startswith("image/")
    snap2 = d.get_live_ops_status("ninety_nine")
    assert snap2["media_pipeline"]["main_pc_served"] == 1
    assert snap2["media_pipeline"]["last_source"] == "main_pc"
    assert snap2["media_pipeline"]["source_mode"] == "main_pc"
    assert snap2["media_pipeline"]["main_pc_vault_files"] >= 1
    assert snap2["media_pipeline"]["active_fetches"] == 0

    # 4. Priority 2: Server PC autonomous fetch into media_vault/hub_fetched
    monkeypatch.setattr(daemon_mod, "list_band_media_files", lambda _db, _eid: [])
    monkeypatch.setattr(
        daemon_mod,
        "list_band_remote_urls",
        lambda _db, _eid: ["https://cdn.band.test/item_2.jpg"],
    )

    def _fake_fetch(_url: str, cache_dir: Path) -> Path:
        cache_dir.mkdir(parents=True, exist_ok=True)
        out = cache_dir / "hub_auto_item2.jpg"
        out.write_bytes(_make_jpeg_bytes((220, 80, 40)))
        return out

    monkeypatch.setattr(daemon_mod, "fetch_and_cache_remote_image", _fake_fetch)
    raw2, ctype2 = d.get_media_image("ninety_nine", kind="band", entity_id="BP-2", index=0)
    assert raw2 and ctype2.startswith("image/")
    snap3 = d.get_live_ops_status("ninety_nine")
    assert snap3["media_pipeline"]["hub_fetched_served"] == 1
    assert snap3["media_pipeline"]["hub_downloaded"] == 1
    assert snap3["media_pipeline"]["hub_fetched_files"] == 1
    assert snap3["media_pipeline"]["last_source"] == "hub_fetched"
    assert snap3["media_pipeline"]["source_mode"] == "hub_fetched"
    assert any(ev["kind"] == "hub_media_fetch" for ev in snap3["live_feed"])

    # 5. Missing media increments missing_count and still decrements active_fetches
    monkeypatch.setattr(daemon_mod, "list_band_remote_urls", lambda _db, _eid: [])
    with pytest.raises(FileNotFoundError):
        d.get_media_image("ninety_nine", kind="band", entity_id="BP-MISSING", index=0)
    snap4 = d.get_live_ops_status("ninety_nine")
    assert snap4["media_pipeline"]["missing_count"] == 1
    assert snap4["media_pipeline"]["active_fetches"] == 0


def test_api_server_and_admin_frontend_live_ops_wiring() -> None:
    api_src = (REPO_ROOT / "src" / "nnos" / "hub" / "api_server.py").read_text(encoding="utf-8")
    assert 'if resource == "live-ops":' in api_src
    assert "daemon.get_live_ops_status(store_id)" in api_src

    app_js = (REPO_ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js").read_text(
        encoding="utf-8"
    )
    assert "/api/stores/${sid}/live-ops" in app_js
    assert 'id="liveOpsBoardCard"' in app_js
    assert "renderLiveOpsCardHtml" in app_js
    assert "refreshLiveOpsCardOnly" in app_js
    assert 'evt === "sku_synced" || evt === "media_synced"' in app_js

    sw_js = (REPO_ROOT / "src" / "nnos" / "hub" / "web" / "sw.js").read_text(encoding="utf-8")
    assert 'const SHELL_CACHE = "nnos-shell-v4-n";' in sw_js

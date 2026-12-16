"""PR-199 tests: Bunjang live-ops probe, hub 500 fixes, and pickup mark recovery."""

from __future__ import annotations

import importlib.util
import sqlite3
import threading
from pathlib import Path
from types import SimpleNamespace

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_recover_module():
    script_path = REPO_ROOT / "scripts" / "recover_pickup_marks.py"
    spec = importlib.util.spec_from_file_location("recover_pickup_marks", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _init_pickup_db(db_path: Path, rows: list[tuple[str, str, int, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mobile_pickup_marks (
                channel_code TEXT NOT NULL CHECK (channel_code IN ('band', 'bunjang')),
                item_key     TEXT NOT NULL,
                picked_up    INTEGER NOT NULL DEFAULT 0 CHECK (picked_up IN (0, 1)),
                updated_at   TEXT NOT NULL,
                PRIMARY KEY (channel_code, item_key)
            );
            """
        )
        conn.executemany(
            "INSERT INTO mobile_pickup_marks (channel_code, item_key, picked_up, updated_at) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


def test_recover_pickup_marks_dry_run_and_apply(tmp_path: Path, monkeypatch) -> None:
    mod = _load_recover_module()
    local_root = tmp_path / "local"
    gdrive_root = tmp_path / "gdrive"
    monkeypatch.setattr(mod, "DEFAULT_LOCAL_ROOT", local_root)
    monkeypatch.setattr(mod, "DEFAULT_GDRIVE_BACKUP", gdrive_root)

    live_db = local_root / "stores" / "ninety_nine" / "nnos.sqlite3"
    _init_pickup_db(
        live_db,
        [
            ("band", "72376285_105050", 0, "2026-12-16T09:00:00+09:00"),
            ("band", "72376285_105099", 1, "2026-12-16T09:30:00+09:00"),
        ],
    )
    bak_db = gdrive_root / "ninety_nine" / "nnos_20261215.sqlite3"
    _init_pickup_db(
        bak_db,
        [
            ("band", "72376285_105050", 1, "2026-12-15T18:00:00+09:00"),
            ("band", "72376285_105053", 1, "2026-12-15T18:10:00+09:00"),
            ("band", "72376285_105099", 0, "2026-12-15T12:00:00+09:00"),
        ],
    )

    dry = mod.recover_store("ninety_nine", apply=False)
    assert dry == {"live_done": 1, "recovered": 2, "final_done": 3}
    # Dry-run must not modify live DB or create safety backups
    assert len(list(live_db.parent.glob("*.before_pickup_recover_*.sqlite3"))) == 0

    applied = mod.recover_store("ninety_nine", apply=True)
    assert applied == {"live_done": 1, "recovered": 2, "final_done": 3}
    safety_backups = list(live_db.parent.glob("*.before_pickup_recover_*.sqlite3"))
    assert len(safety_backups) == 1

    conn = sqlite3.connect(str(live_db))
    try:
        rows = dict(
            (f"{ch}:{k}", (pu, ts))
            for ch, k, pu, ts in conn.execute(
                "SELECT channel_code, item_key, picked_up, updated_at FROM mobile_pickup_marks"
            ).fetchall()
        )
    finally:
        conn.close()

    assert rows["band:72376285_105050"][0] == 1
    assert rows["band:72376285_105053"][0] == 1
    # Newer live picked_up=1 row must stay intact
    assert rows["band:72376285_105099"] == (1, "2026-12-16T09:30:00+09:00")


def test_bunjang_live_ops_probe_and_hub_500_fixes() -> None:
    from nnos.hub.daemon import HeadlessHubDaemon

    daemon = HeadlessHubDaemon.__new__(HeadlessHubDaemon)
    class _DummyDB:
        def read_connection(self):
            raise RuntimeError("empty db snapshot")

    runtime = SimpleNamespace(
        db=_DummyDB(),
        open_channel_login=lambda ch, mode: (
            "로그인됨 · 전용 Chrome 실행 중" if ch == "bunjang" else ""
        ),
        store_dir=REPO_ROOT,
        media_vault_dir=REPO_ROOT,
    )
    daemon._lock = threading.RLock()
    daemon._mode = 'standalone'
    daemon._started_at = 0.0
    daemon._runtimes = {"ninety_nine": runtime}
    daemon._engines = {}
    daemon._workstation_state = {}
    daemon._live_ops_feed = []
    daemon._bunjang_sync_jobs = {}
    daemon._bunjang_probe_cache = {}
    daemon._band_probe_cache = {}
    daemon._probe_band_accounts = lambda rt, store_id: []
    daemon._resolve_media_roots = lambda rt: []
    daemon._ensure_media_telemetry = lambda sid: {}
    daemon._get_cached_media_inventory_counts = lambda sid, roots: {
        "main_pc_vault_files": 0,
        "hub_fetched_files": 0,
    }
    daemon.get_band_scan_status = lambda sid: {}
    daemon.get_rotation_publish_status = lambda sid: {}

    payload = daemon.get_live_ops_status("ninety_nine")
    bj = payload["channels"]["bunjang"]
    assert bj["connected"] is True
    assert bj["session_logged_in"] is True
    assert "로그인됨" in bj["session_status"]

    # Verify both live 500 fixes in source
    daemon_src = (REPO_ROOT / "src/nnos/hub/daemon.py").read_text(encoding="utf-8")
    assert "with db.connect() as conn:" not in daemon_src
    assert "with db.read_connection() as conn:" in daemon_src

    api_src = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert '"mode": daemon._mode,' in api_src
    assert '"mode": daemon.mode,' not in api_src

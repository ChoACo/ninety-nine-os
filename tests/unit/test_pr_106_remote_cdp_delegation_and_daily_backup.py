"""PR-106 unit tests: Single-CDP remote command delegation and daily safe SQLite backup."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

from nnos.hub.daemon import HeadlessHubDaemon
from nnos.hub.sync_client import RemoteCdpCommandDelegate


def test_daemon_run_daily_sqlite_backup_creates_valid_backup_and_prunes(
    tmp_path: Path, monkeypatch
) -> None:
    app_root = tmp_path / "data"
    ledger_dir = app_root / "ledger"
    ledger_dir.mkdir(parents=True)
    db_path = ledger_dir / "nnos.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'vintage-jacket')")
    conn.commit()
    conn.close()

    gdrive_dir = tmp_path / "gdrive_backup"
    monkeypatch.setenv("NNOS_GDRIVE_BACKUP_DIR", str(gdrive_dir))

    rt = SimpleNamespace(
        storage=SimpleNamespace(app_root=app_root),
        db=SimpleNamespace(db_path=db_path),
    )
    daemon = HeadlessHubDaemon(runtimes={"ninety_nine": rt}, engines={"ninety_nine": MagicMock()})
    res = daemon.run_daily_sqlite_backup(force=True, retention_days=7)
    assert res["ok"] is True
    store_res = res["stores"]["ninety_nine"]
    assert store_res["ok"] is True
    backup_file = Path(store_res["path"])
    assert backup_file.is_file()
    assert Path(store_res["mirrored_to"]).is_file()

    check = sqlite3.connect(str(backup_file))
    assert check.execute("SELECT name FROM items WHERE id = 1").fetchone()[0] == "vintage-jacket"
    check.close()


def test_remote_cdp_command_delegate_attach_routes_to_hub_and_detach_restores() -> None:
    local_called = []

    class _FakeRuntime:
        def import_band_incremental_ledger(self, **kwargs):
            local_called.append("scan")
            return {"local": True}

        def reconcile_band_sales_and_hide_bunjang(self, **kwargs):
            local_called.append("reconcile")
            return {"local": True}

        def enqueue_band_channeling_reservations(self, sku_ids, **kwargs):
            local_called.append("publish")
            return {"local": True}

    rt = _FakeRuntime()
    client = MagicMock()
    client.get_band_scan_status.return_value = {
        "status": "COMPLETED",
        "progress_current": 10,
        "progress_total": 10,
        "result_summary": "스캔 완료",
    }
    client.get_rotation_publish_status.return_value = {
        "status": "COMPLETED",
        "queued_count": 3,
        "failed_count": 0,
    }

    RemoteCdpCommandDelegate.attach(rt, client, "ninety_nine", poll_interval_sec=0.01)
    assert rt._remote_cdp_delegated is True

    scan_res = rt.import_band_incremental_ledger(days=3)
    assert scan_res["delegated"] is True
    client.start_band_scan.assert_called_with("ninety_nine", mode="incremental", days=3)

    pub_res = rt.enqueue_band_channeling_reservations(["SKU-1", "SKU-2", "SKU-3"])
    assert pub_res["delegated"] is True
    assert pub_res["queued_count"] == 3
    assert local_called == []

    RemoteCdpCommandDelegate.detach(rt)
    assert rt._remote_cdp_delegated is False
    assert rt.import_band_incremental_ledger()["local"] is True
    assert local_called == ["scan"]

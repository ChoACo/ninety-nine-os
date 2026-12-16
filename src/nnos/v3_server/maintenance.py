"""Operational maintenance: online SQLite backup+FK verification and stale Chrome cleanup."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nnos.v3_server.db import StoreDatabase

KST = timezone(timedelta(hours=9))
_CORE_TABLES = ("skus", "channel_listings", "band_ledger_posts", "sku_media", "sales")


def backup_and_verify_store(
    store_db: StoreDatabase,
    backup_dir: Path | None = None,
) -> dict[str, Any]:
    """Create an online SQLite backup and run integrity + foreign_key checks."""
    if not store_db.exists():
        raise FileNotFoundError(f"Store DB not found: {store_db.db_path}")

    target_dir = backup_dir or (store_db.store.data_dir / "backups_v3")
    target_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(KST).strftime("%Y%m%d_%H%M%S")
    dst = target_dir / f"{store_db.store.store_id}_{stamp}.sqlite3"

    with store_db.read_conn() as src_conn, sqlite3.connect(str(dst)) as dst_conn:
        src_conn.backup(dst_conn)

    table_counts: dict[str, int] = {}
    with sqlite3.connect(str(dst)) as v_conn:
        integrity_row = v_conn.execute("PRAGMA integrity_check;").fetchone()
        integrity_ok = bool(integrity_row and str(integrity_row[0]).lower() == "ok")
        fk_violations = v_conn.execute("PRAGMA foreign_key_check;").fetchall()
        existing = {
            str(r[0])
            for r in v_conn.execute("SELECT name FROM sqlite_master WHERE type='table';").fetchall()
        }
        for tbl in _CORE_TABLES:
            if tbl in existing:
                row = v_conn.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()
                table_counts[tbl] = int(row[0]) if row else 0

    return {
        "ok": integrity_ok and len(fk_violations) == 0,
        "store_id": store_db.store.store_id,
        "backup_path": str(dst),
        "size_mb": round(dst.stat().st_size / (1024 * 1024), 2),
        "integrity_ok": integrity_ok,
        "foreign_key_violations": len(fk_violations),
        "table_counts": table_counts,
        "verified_at": datetime.now(KST).isoformat(timespec="seconds"),
    }


def archive_cold_media_for_store(
    store_db: StoreDatabase,
    archive_dir: Path,
    *,
    archive_after_days: int = 30,
    batch_limit: int = 50,
    now_kst: datetime | None = None,
) -> dict[str, Any]:
    """Archive SOLD/LIQUIDATED SKU original photos older than N days to cold storage."""
    if not store_db.exists():
        raise FileNotFoundError(f"Store DB not found: {store_db.db_path}")

    from nnos.ledger.connection import LedgerDatabase
    from nnos.lifecycle.media_archiver import StorageLifecycleManager

    target_root = archive_dir / store_db.store.store_id
    target_root.mkdir(parents=True, exist_ok=True)
    ledger_db = LedgerDatabase(store_db.db_path)
    try:
        manager = StorageLifecycleManager(ledger_db, target_root, embedder=None)
        report = manager.archive_terminal_skus(
            now_kst=now_kst,
            archive_after_days=archive_after_days,
            batch_limit=batch_limit,
        )
    finally:
        ledger_db.close()

    return {
        "ok": len(report.errors) == 0,
        "store_id": store_db.store.store_id,
        "archive_dir": str(target_root),
        "examined": report.examined,
        "archived_count": report.archived_count,
        "archived_sku_ids": list(report.archived_sku_ids),
        "skipped_count": len(report.skipped),
        "error_count": len(report.errors),
        "errors": [{"sku_code": code, "reason": msg} for code, msg in report.errors],
        "ran_at": datetime.now(KST).isoformat(timespec="seconds"),
    }


def cleanup_stale_chrome_processes(
    allowed_profile_roots: list[Path],
    *,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Safely inspect/terminate only Chrome processes bound to app-owned profile dirs."""
    if sys.platform != "win32":
        return {"ok": True, "dry_run": dry_run, "matched_pids": [], "terminated_pids": []}

    roots = [str(p.resolve()).lower() for p in allowed_profile_roots if p]
    if not roots:
        return {"ok": True, "dry_run": dry_run, "matched_pids": [], "terminated_pids": []}

    ps_cmd = (
        "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" "
        "| Select-Object ProcessId, CommandLine | ConvertTo-Json -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_cmd],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    if not raw:
        return {"ok": True, "dry_run": dry_run, "matched_pids": [], "terminated_pids": []}

    parsed = json.loads(raw)
    rows = parsed if isinstance(parsed, list) else [parsed]
    matched: list[int] = []
    for item in rows:
        cmd = str(item.get("CommandLine") or "").lower()
        pid = int(item.get("ProcessId") or 0)
        if pid <= 0 or "--user-data-dir" not in cmd:
            continue
        if any(root in cmd for root in roots):
            matched.append(pid)

    terminated: list[int] = []
    if not dry_run:
        for pid in matched:
            res = subprocess.run(
                ["taskkill", "/PID", str(pid), "/F", "/T"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if res.returncode == 0:
                terminated.append(pid)

    return {
        "ok": True,
        "dry_run": dry_run,
        "matched_pids": matched,
        "terminated_pids": terminated,
    }

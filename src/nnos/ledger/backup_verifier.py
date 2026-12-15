"""SQLite online backup integrity verifier (PRAGMA quick_check + core table counts, PR-109)."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

_CORE_TABLES = ("skus", "channel_listings", "band_ledger_posts", "sku_media")


def verify_sqlite_backup(backup_path: Path) -> dict[str, Any]:
    """Verify a SQLite backup file read-only with PRAGMA quick_check and core table row counts."""
    target = Path(backup_path)
    if not target.is_file():
        return {
            "ok": False,
            "path": str(target),
            "size_bytes": 0,
            "quick_check": "missing",
            "tables": {},
            "error": f"Backup file not found: {target}",
        }

    size_bytes = target.stat().st_size
    if size_bytes <= 0:
        return {
            "ok": False,
            "path": str(target),
            "size_bytes": 0,
            "quick_check": "empty",
            "tables": {},
            "error": "Backup file is empty (0 bytes)",
        }

    uri = f"file:{target.resolve().as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
        try:
            rows = conn.execute("PRAGMA quick_check").fetchall()
            checks = [str(r[0]) for r in rows if r]
            quick_ok = len(checks) == 1 and checks[0].lower() == "ok"

            existing_tables = {
                str(r[0])
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table';"
                ).fetchall()
            }
            table_counts: dict[str, int] = {}
            for tbl in _CORE_TABLES:
                if tbl in existing_tables:
                    cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()  # noqa: S608
                    table_counts[tbl] = int(cnt[0]) if cnt else 0
            return {
                "ok": quick_ok,
                "path": str(target),
                "size_bytes": size_bytes,
                "quick_check": checks[0] if checks else "unknown",
                "tables": table_counts,
                "error": "" if quick_ok else "; ".join(checks[:5]),
            }
        finally:
            conn.close()
    except Exception as exc:
        return {
            "ok": False,
            "path": str(target),
            "size_bytes": size_bytes,
            "quick_check": "error",
            "tables": {},
            "error": str(exc),
        }


__all__ = ["verify_sqlite_backup"]

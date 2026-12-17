"""Single-Writer SQLite WAL manager for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import logging
import random
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from nnos.ledger.connection import get_shared_sqlite_write_lock
from nnos.v3_server.config import StoreConfig

logger = logging.getLogger(__name__)
T = TypeVar("T")


class StoreDatabase:
    """Manages one store SQLite database with serialized write lock and WAL mode."""

    def __init__(self, store: StoreConfig) -> None:
        self.store = store
        self._write_lock = get_shared_sqlite_write_lock(self.db_path)

    @property
    def db_path(self) -> Path:
        return self.store.db_path

    def exists(self) -> bool:
        return self.db_path.is_file()

    def _connect(self, *, readonly: bool = False) -> sqlite3.Connection:
        if readonly:
            try:
                conn = sqlite3.connect(
                    f"{self.db_path.resolve().as_uri()}?mode=ro",
                    uri=True,
                    timeout=10.0,
                )
            except sqlite3.OperationalError:
                conn = sqlite3.connect(str(self.db_path), timeout=10.0)
                conn.execute("PRAGMA query_only = ON;")
        else:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(
                str(self.db_path),
                timeout=15.0,
                isolation_level=None,
            )
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA cache_size = -4000;")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect(readonly=True)
        try:
            yield conn
        finally:
            conn.close()

    def run_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a transactional write under the shared per-path single-writer lock."""
        with self._write_lock:
            max_attempts = 6
            for attempt in range(max_attempts):
                conn = self._connect(readonly=False)
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    result = fn(conn)
                    if conn.in_transaction:
                        conn.execute("COMMIT;")
                    return result
                except sqlite3.OperationalError as exc:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < max_attempts - 1:
                        time.sleep(0.05 * (attempt + 1) + random.uniform(0.0, 0.04))
                        continue
                    raise
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        pass
                    raise
                finally:
                    conn.close()
            raise RuntimeError("Unreachable write retry exit")

    def snapshot_health(self) -> dict[str, Any]:
        """Return lightweight DB metrics without mutating the database."""
        if not self.exists():
            return {
                "store_id": self.store.store_id,
                "display_name": self.store.display_name,
                "db_exists": False,
                "db_path": str(self.db_path),
                "size_mb": 0.0,
                "journal_mode": None,
                "tables": {},
            }

        try:
            size_mb = round(self.db_path.stat().st_size / (1024 * 1024), 2)
        except OSError:
            size_mb = 0.0
        tables: dict[str, int] = {}
        journal_mode = "unknown"
        try:
            with self.read_conn() as conn:
                row = conn.execute("PRAGMA journal_mode;").fetchone()
                if row:
                    journal_mode = str(row[0])
                existing = {
                    str(r[0])
                    for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table';"
                    ).fetchall()
                }
                for tbl in ("skus", "channel_listings", "band_ledger_posts", "sku_media", "sales"):
                    if tbl in existing:
                        cnt = conn.execute(f"SELECT COUNT(*) FROM {tbl};").fetchone()
                        tables[tbl] = int(cnt[0]) if cnt else 0
        except sqlite3.Error:
            pass

        return {
            "store_id": self.store.store_id,
            "display_name": self.store.display_name,
            "db_exists": True,
            "db_path": str(self.db_path),
            "size_mb": size_mb,
            "journal_mode": journal_mode,
            "tables": tables,
        }


class DatabaseRegistry:
    """Holds StoreDatabase instances for all configured stores."""

    def __init__(self, stores: dict[str, StoreConfig]) -> None:
        self._dbs: dict[str, StoreDatabase] = {
            sid: StoreDatabase(cfg) for sid, cfg in stores.items()
        }

    def get(self, store_id: str) -> StoreDatabase:
        if store_id not in self._dbs:
            raise KeyError(f"Unknown store_id: {store_id}")
        return self._dbs[store_id]

    def all_health(self) -> list[dict[str, Any]]:
        return [db.snapshot_health() for db in self._dbs.values()]

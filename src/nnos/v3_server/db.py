"""Single-Writer SQLite WAL manager for Ninety-Nine OS v3 Server."""

from __future__ import annotations

import logging
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypeVar

from nnos.ledger.connection import _resolve_sqlite_cache_size_kb, get_shared_sqlite_write_lock
from nnos.v3_server.config import StoreConfig

logger = logging.getLogger(__name__)
T = TypeVar("T")


class StoreDatabase:
    """Manages one store SQLite database with serialized write lock and WAL mode."""

    def __init__(self, store: StoreConfig) -> None:
        self.store = store
        self._write_lock = get_shared_sqlite_write_lock(self.db_path)
        self._local = threading.local()
        self._ro_lock = threading.Lock()
        self._ro_conns: dict[int, sqlite3.Connection] = {}
        self._write_conn: sqlite3.Connection | None = None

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
                check_same_thread=False,
            )
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = NORMAL;")
            conn.execute("PRAGMA busy_timeout = 15000;")
            conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA cache_size = -{_resolve_sqlite_cache_size_kb()};")
        conn.execute("PRAGMA temp_store = MEMORY;")
        conn.row_factory = sqlite3.Row
        return conn

    def _get_write_conn(self) -> sqlite3.Connection:
        conn = self._write_conn
        if conn is not None:
            try:
                conn.execute("SELECT 1;")
                return conn
            except sqlite3.Error:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                self._write_conn = None
        conn = self._connect(readonly=False)
        self._write_conn = conn
        return conn

    def _reset_write_conn(self) -> None:
        if self._write_conn is not None:
            try:
                self._write_conn.close()
            except sqlite3.Error:
                pass
            self._write_conn = None

    def _prune_dead_ro_conns(self) -> None:
        alive_tids = {t.ident for t in threading.enumerate() if t.ident is not None}
        stale: list[sqlite3.Connection] = []
        with self._ro_lock:
            for tid in [k for k in self._ro_conns if k not in alive_tids]:
                c = self._ro_conns.pop(tid, None)
                if c is not None:
                    stale.append(c)
        for c in stale:
            try:
                c.close()
            except sqlite3.Error:
                pass

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        tid = threading.get_ident()
        conn: sqlite3.Connection | None = getattr(self._local, "ro_conn", None)
        if conn is not None:
            try:
                conn.execute("SELECT 1;")
            except sqlite3.Error:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                conn = None
        if conn is None:
            conn = self._connect(readonly=True)
            self._local.ro_conn = conn
            with self._ro_lock:
                self._ro_conns[tid] = conn
            self._prune_dead_ro_conns()
        yield conn

    def checkpoint_and_optimize(self) -> dict[str, Any]:
        """Truncate WAL and run PRAGMA optimize under the shared writer lock."""
        if not self.exists():
            return {"ok": False, "skipped": "db_missing"}
        with self._write_lock:
            conn = self._get_write_conn()
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
            conn.execute("PRAGMA optimize;")
            return {
                "ok": True,
                "busy": int(row[0]) if row else 0,
                "log_frames": int(row[1]) if row else 0,
                "checkpointed_frames": int(row[2]) if row else 0,
            }

    def run_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Execute a transactional write under the shared per-path single-writer lock."""
        with self._write_lock:
            max_attempts = 6
            for attempt in range(max_attempts):
                conn = self._get_write_conn()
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
                        self._reset_write_conn()
                    msg = str(exc).lower()
                    if ("locked" in msg or "busy" in msg) and attempt < max_attempts - 1:
                        time.sleep(0.05 * (attempt + 1) + random.uniform(0.0, 0.04))
                        continue
                    self._reset_write_conn()
                    raise
                except Exception:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK;")
                    except sqlite3.Error:
                        self._reset_write_conn()
                    raise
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

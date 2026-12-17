"""SQLite WAL connection manager, migration runner, and sleep-safe checkpointing.

Key concurrency design:
- Every connection runs with ``isolation_level=None`` (explicit transaction control),
  ``journal_mode=WAL``, ``synchronous=NORMAL``, ``foreign_keys=ON``, and
  ``busy_timeout=10000``.
- Readers use thread-local connections so concurrent HUD/scanner queries never block
  each other or writers.
- Writers serialize in-process via ``_write_lock`` and execute ``BEGIN IMMEDIATE``
  with bounded jittered retries if another OS process briefly holds the WAL write lock.
"""

from __future__ import annotations

import hashlib
import logging
import os
import random
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal

from nnos.domain.entities import kst_now_iso

logger = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
CheckpointMode = Literal["PASSIVE", "FULL", "RESTART", "TRUNCATE"]


def _resolve_sqlite_cache_size_kb() -> int:
    raw = os.getenv("NNOS_SQLITE_CACHE_KB", "").strip()
    if raw:
        try:
            kb = abs(int(raw))
            return max(1024, min(64000, kb))
        except ValueError:
            pass
    # Keep per-connection cache compact so multi-threaded 24/7 hubs fit in 8GB RAM.
    return 8000


class LedgerMigrationError(RuntimeError):
    """Raised when schema migration integrity fails."""


_PATH_WRITE_LOCKS_GUARD = threading.Lock()
_PATH_WRITE_LOCKS: dict[Path, threading.RLock] = {}


def get_shared_sqlite_write_lock(db_path: str | Path) -> threading.RLock:
    """Return the process-wide single-writer RLock for a resolved SQLite path."""
    resolved = Path(db_path).expanduser().resolve(strict=False)
    with _PATH_WRITE_LOCKS_GUARD:
        lock = _PATH_WRITE_LOCKS.get(resolved)
        if lock is None:
            lock = threading.RLock()
            _PATH_WRITE_LOCKS[resolved] = lock
        return lock


class LedgerDatabase:
    """Thread-safe, sleep-resilient SQLite WAL database coordinator."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        auto_migrate: bool = True,
        busy_timeout_ms: int = 10_000,
    ) -> None:
        self.db_path = Path(db_path).expanduser().resolve(strict=False)
        self.managed_media_roots: tuple[Path, ...] = ()
        self.managed_hot_media_root: Path | None = None
        self.busy_timeout_ms = max(1_000, int(busy_timeout_ms))
        self._write_lock = get_shared_sqlite_write_lock(self.db_path)
        self._registry_lock = threading.Lock()
        self._local = threading.local()
        self._open_connections: set[sqlite3.Connection] = set()
        self._conn_locks: dict[sqlite3.Connection, threading.RLock] = {}
        self._conn_threads: dict[sqlite3.Connection, int] = {}
        self._closed = False

        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        # Initialize WAL mode on first connection and run migrations if requested.
        conn = self._get_thread_connection()
        mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
        if mode != "wal":
            raise LedgerMigrationError(
                f"Expected SQLite WAL mode on {self.db_path}, got {mode!r}"
            )
        if auto_migrate:
            self.migrate()

    def __enter__(self) -> LedgerDatabase:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.close()

    def _create_connection(self) -> sqlite3.Connection:
        if self._closed:
            raise RuntimeError("LedgerDatabase is already closed")
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=self.busy_timeout_ms / 1000.0,
            isolation_level=None,
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout = {self.busy_timeout_ms};")
        conn.execute("PRAGMA journal_mode = WAL;")
        conn.execute("PRAGMA synchronous = NORMAL;")
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA cache_size = -{_resolve_sqlite_cache_size_kb()};")
        conn.execute("PRAGMA temp_store = MEMORY;")
        tid = threading.get_ident()
        with self._registry_lock:
            self._open_connections.add(conn)
            self._conn_locks[conn] = threading.RLock()
            self._conn_threads[conn] = tid
        self._prune_dead_thread_connections()
        return conn

    def _prune_dead_thread_connections(self) -> int:
        """Close SQLite connections owned by threads that have already exited."""
        alive_ids = {t.ident for t in threading.enumerate() if t.ident is not None}
        reap: list[tuple[sqlite3.Connection, threading.RLock | None]] = []
        with self._registry_lock:
            for c, owner_tid in list(self._conn_threads.items()):
                if owner_tid not in alive_ids:
                    reap.append((c, self._conn_locks.get(c)))
        closed = 0
        for c, c_lock in reap:
            acquired = True if c_lock is None else c_lock.acquire(blocking=False)
            if not acquired:
                continue
            try:
                with self._registry_lock:
                    self._open_connections.discard(c)
                    self._conn_locks.pop(c, None)
                    self._conn_threads.pop(c, None)
                try:
                    if c.in_transaction:
                        c.execute("ROLLBACK;")
                except sqlite3.Error:
                    pass
                try:
                    c.close()
                    closed += 1
                except sqlite3.Error:
                    pass
            finally:
                if c_lock is not None:
                    c_lock.release()
        return closed

    def _get_thread_connection(self) -> sqlite3.Connection:
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = self._create_connection()
            self._local.conn = conn
        return conn

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield the current thread's WAL-enabled connection for lock-free reads."""
        conn = self._get_thread_connection()
        with self._registry_lock:
            conn_lock = self._conn_locks.get(conn)
        if conn_lock is None:
            yield conn
            return
        with conn_lock:
            if self._closed:
                raise RuntimeError("LedgerDatabase is already closed")
            try:
                yield conn
            finally:
                if self._closed:
                    try:
                        conn.close()
                    except sqlite3.Error as exc:
                        logger.debug("Ignored %s in read_connection: %s", type(exc).__name__, exc)
                    if getattr(self._local, "conn", None) is conn:
                        delattr(self._local, "conn")

    def has_active_transaction(self) -> bool:
        """Return True if the current thread's connection has an uncommitted transaction."""
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        return bool(conn is not None and conn.in_transaction)

    def after_commit(self, callback: Callable[[], object]) -> None:
        """Run a callback after the outermost transaction commits successfully."""
        conn = self._get_thread_connection()
        if not conn.in_transaction:
            callback()
            return
        callbacks: list[Callable[[], object]] | None = getattr(
            self._local, "after_commit_callbacks", None
        )
        if callbacks is None:
            callbacks = []
            self._local.after_commit_callbacks = callbacks
        callbacks.append(callback)

    @contextmanager
    def write_transaction(self, *, max_retries: int = 8) -> Iterator[sqlite3.Connection]:
        """Acquire serialized ``BEGIN IMMEDIATE`` write transaction."""
        with self._write_lock:
            conn = self._get_thread_connection()
            if conn.in_transaction:
                # Nested call within same thread's active write_transaction: use SAVEPOINT.
                savepoint = f"sp_{ time.monotonic_ns() }"
                callbacks: list[Callable[[], object]] = getattr(
                    self._local, "after_commit_callbacks", []
                )
                callback_count = len(callbacks)
                conn.execute(f"SAVEPOINT {savepoint};")
                try:
                    yield conn
                except BaseException:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {savepoint};")
                    conn.execute(f"RELEASE SAVEPOINT {savepoint};")
                    del callbacks[callback_count:]
                    raise
                else:
                    conn.execute(f"RELEASE SAVEPOINT {savepoint};")
                return

            attempt = 0
            while True:
                try:
                    conn.execute("BEGIN IMMEDIATE;")
                    break
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if ("locked" not in msg and "busy" not in msg) or attempt >= max_retries:
                        raise
                    attempt += 1
                    time.sleep(0.015 * attempt + random.uniform(0.0, 0.015))

            try:
                yield conn
            except BaseException:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                self._local.after_commit_callbacks = []
                raise
            else:
                if conn.in_transaction:
                    conn.execute("COMMIT;")
                commit_callbacks: list[Callable[[], object]] = getattr(
                    self._local, "after_commit_callbacks", []
                )
                self._local.after_commit_callbacks = []
                for callback in commit_callbacks:
                    try:
                        callback()
                    except Exception:
                        logger.exception("Post-commit callback failed")

    @contextmanager
    def write_connection(self, *, max_retries: int = 8) -> Iterator[sqlite3.Connection]:
        """Alias for ``write_transaction`` used by mobile/hub sync repositories (PR-111)."""
        with self.write_transaction(max_retries=max_retries) as conn:
            yield conn

    def migrate(self, migrations_dir: Path | None = None) -> list[str]:
        """Apply pending versioned SQL migrations idempotently and verify checksums."""
        source_dir = migrations_dir or MIGRATIONS_DIR
        sql_files = sorted(source_dir.glob("*.sql"))
        if not sql_files:
            raise LedgerMigrationError(f"No migration SQL files found in {source_dir}")

        applied_now: list[str] = []
        pending: list[tuple[str, str, str]] = []
        with self.write_transaction() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version     TEXT PRIMARY KEY,
                    sha256      TEXT NOT NULL,
                    applied_at  TEXT NOT NULL
                );
                """
            )
            existing = {
                str(row["version"]): str(row["sha256"])
                for row in conn.execute("SELECT version, sha256 FROM schema_migrations;")
            }

            for sql_file in sql_files:
                version = sql_file.name
                sql_text = sql_file.read_text(encoding="utf-8")
                checksum = hashlib.sha256(sql_text.encode("utf-8")).hexdigest()

                if version in existing:
                    if existing[version] != checksum:
                        raise LedgerMigrationError(
                            f"Migration checksum mismatch for {version}: "
                            f"expected {existing[version]}, got {checksum}"
                        )
                    continue
                pending.append((version, sql_text, checksum))

        for version, sql_text, checksum in pending:
            needs_fk_off = "pragma foreign_keys = off" in sql_text.lower()
            with self._write_lock:
                raw_conn = self._get_thread_connection()
                if needs_fk_off:
                    raw_conn.execute("PRAGMA foreign_keys = OFF;")
                try:
                    with self.write_transaction() as tx_conn:
                        self._execute_sql_script_in_tx(tx_conn, sql_text)
                        tx_conn.execute(
                            "INSERT INTO schema_migrations (version, sha256, applied_at) "
                            "VALUES (?, ?, ?);",
                            (version, checksum, kst_now_iso()),
                        )
                    applied_now.append(version)
                finally:
                    if needs_fk_off:
                        raw_conn.execute("PRAGMA foreign_keys = ON;")

        return applied_now

    @staticmethod
    def _execute_sql_script_in_tx(conn: sqlite3.Connection, sql_text: str) -> None:
        """Split and execute multi-statement DDL (including TRIGGER ... END;) in transaction."""
        buffer: list[str] = []
        for line in sql_text.splitlines():
            stripped = line.strip()
            if not buffer and (not stripped or stripped.startswith("--")):
                continue
            buffer.append(line)
            candidate = "\n".join(buffer)
            if sqlite3.complete_statement(candidate):
                stmt = candidate.strip()
                buffer.clear()
                if stmt and not all(
                    part.strip().startswith("--") or not part.strip()
                    for part in stmt.splitlines()
                ):
                    conn.execute(stmt)
        leftover = "\n".join(buffer).strip()
        if leftover:
            raise LedgerMigrationError(f"Incomplete SQL statement in migration: {leftover[:120]!r}")

    def pragma_snapshot(self) -> dict[str, str | int]:
        """Inspect active PRAGMA values for diagnostics and tests."""
        with self.read_connection() as conn:
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()
            foreign_keys = int(conn.execute("PRAGMA foreign_keys;").fetchone()[0])
            synchronous = int(conn.execute("PRAGMA synchronous;").fetchone()[0])
            busy_timeout = int(conn.execute("PRAGMA busy_timeout;").fetchone()[0])
            cache_size = int(conn.execute("PRAGMA cache_size;").fetchone()[0])
            temp_store = int(conn.execute("PRAGMA temp_store;").fetchone()[0])
        return {
            "journal_mode": journal_mode,
            "foreign_keys": foreign_keys,
            "synchronous": synchronous,
            "busy_timeout": busy_timeout,
            "cache_size": cache_size,
            "temp_store": temp_store,
        }

    def diagnose_health(self) -> dict[str, object]:
        """Run non-destructive SQLite WAL integrity, FK, and storage health checks."""
        with self.read_connection() as conn:
            quick_rows = [
                str(row[0]) for row in conn.execute("PRAGMA quick_check;").fetchall()
            ]
            fk_rows = conn.execute("PRAGMA foreign_key_check;").fetchall()
            migration_count = int(
                conn.execute("SELECT COUNT(*) FROM schema_migrations;").fetchone()[0]
            )
            sku_count = int(conn.execute("SELECT COUNT(*) FROM skus;").fetchone()[0])
            listing_count = int(
                conn.execute("SELECT COUNT(*) FROM channel_listings;").fetchone()[0]
            )
            journal_mode = str(conn.execute("PRAGMA journal_mode;").fetchone()[0]).lower()

        db_bytes = self.db_path.stat().st_size if self.db_path.is_file() else 0
        wal_path = Path(f"{self.db_path}-wal")
        wal_bytes = wal_path.stat().st_size if wal_path.is_file() else 0
        quick_ok = quick_rows == ["ok"]
        fk_ok = len(fk_rows) == 0
        return {
            "healthy": quick_ok and fk_ok and journal_mode == "wal",
            "journal_mode": journal_mode,
            "quick_check_ok": quick_ok,
            "quick_check_messages": tuple(quick_rows),
            "foreign_key_violations": len(fk_rows),
            "migration_count": migration_count,
            "sku_count": sku_count,
            "listing_count": listing_count,
            "db_size_bytes": db_bytes,
            "wal_size_bytes": wal_bytes,
        }

    def wal_checkpoint(self, mode: CheckpointMode = "PASSIVE") -> tuple[int, int, int]:
        """Run a WAL checkpoint (used before Windows sleep or during idle maintenance)."""
        if mode not in {"PASSIVE", "FULL", "RESTART", "TRUNCATE"}:
            raise ValueError(f"Unsupported checkpoint mode: {mode}")
        with self._write_lock:
            conn = self._get_thread_connection()
            row = conn.execute(f"PRAGMA wal_checkpoint({mode});").fetchone()
            return int(row[0]), int(row[1]), int(row[2])

    def close(self) -> None:
        """Close all tracked SQLite connections safely without mid-query native crashes."""
        with self._write_lock:
            with self._registry_lock:
                self._closed = True
                entries = [
                    (conn, self._conn_locks.pop(conn, None))
                    for conn in list(self._open_connections)
                ]
                self._open_connections.clear()
                self._conn_threads.clear()
            for conn, conn_lock in entries:
                acquired = True
                if conn_lock is not None:
                    acquired = conn_lock.acquire(timeout=2.0)
                if not acquired:
                    # Worker thread is still finishing a read; its read_connection()
                    # finally block will close this connection safely on its own thread.
                    continue
                try:
                    try:
                        if conn.in_transaction:
                            conn.execute("ROLLBACK;")
                    except sqlite3.Error as exc:
                        logger.debug("Ignored %s in close: %s", type(exc).__name__, exc)
                    try:
                        conn.close()
                    except sqlite3.Error as exc:
                        logger.debug("Ignored %s in close: %s", type(exc).__name__, exc)
                finally:
                    if conn_lock is not None:
                        conn_lock.release()
            if hasattr(self._local, "conn"):
                delattr(self._local, "conn")

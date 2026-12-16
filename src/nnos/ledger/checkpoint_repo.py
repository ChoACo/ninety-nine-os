"""Typed repository for sleep-resilient ``scheduler_checkpoints`` rows."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from typing import Any, cast

from nnos.domain.entities import SchedulerCheckpoint, kst_now_iso
from nnos.domain.enums import SchedulerTaskStatus
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import CheckpointNotFoundError
from nnos.ledger.mappers import row_to_checkpoint
from nnos.ledger.time_utils import kst_iso

_TERMINAL_STATUSES: frozenset[SchedulerTaskStatus] = frozenset(
    {
        SchedulerTaskStatus.SUCCEEDED,
        SchedulerTaskStatus.INTERRUPTED_BY_SLEEP,
        SchedulerTaskStatus.FAILED,
    }
)
_TEXT_FIELDS: dict[str, str] = {
    "last_planned_for_date": "last_planned_for_date",
    "last_started_at": "last_started_at",
    "last_succeeded_at": "last_succeeded_at",
    "last_wake_epoch_id": "last_wake_epoch_id",
}


class CheckpointRepository:
    """CRUD and wake/catch-up status tracking for scheduler checkpoints."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def get_checkpoint(self, task_key: str) -> SchedulerCheckpoint | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM scheduler_checkpoints WHERE task_key = ?;", (task_key,)
            ).fetchone()
        return row_to_checkpoint(row) if row is not None else None

    def list_checkpoints(self) -> list[SchedulerCheckpoint]:
        with self.db.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM scheduler_checkpoints ORDER BY task_key ASC;"
            ).fetchall()
        return [row_to_checkpoint(row) for row in rows]

    def upsert_checkpoint(
        self,
        task_key: str,
        *,
        status: SchedulerTaskStatus = SchedulerTaskStatus.IDLE,
        last_planned_for_date: str | None = None,
        last_started_at: str | None = None,
        last_succeeded_at: str | None = None,
        last_wake_epoch_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
        updated_at: str | None = None,
    ) -> SchedulerCheckpoint:
        """Insert or fully replace a checkpoint row."""
        now_str = kst_iso(updated_at)
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_checkpoints (
                    task_key, last_planned_for_date, last_started_at, last_succeeded_at,
                    last_wake_epoch_id, status, detail_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    last_planned_for_date = excluded.last_planned_for_date,
                    last_started_at = excluded.last_started_at,
                    last_succeeded_at = excluded.last_succeeded_at,
                    last_wake_epoch_id = excluded.last_wake_epoch_id,
                    status = excluded.status,
                    detail_json = excluded.detail_json,
                    updated_at = excluded.updated_at;
                """,
                (
                    task_key,
                    last_planned_for_date,
                    last_started_at,
                    last_succeeded_at,
                    last_wake_epoch_id,
                    status.value,
                    json.dumps(dict(detail or {}), ensure_ascii=False, sort_keys=True),
                    now_str,
                ),
            )
            return row_to_checkpoint(self._fetch_row(conn, task_key))

    def start_task(
        self,
        task_key: str,
        *,
        planned_for_date: str | None = None,
        wake_epoch_id: str | None = None,
        detail: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> SchedulerCheckpoint:
        """Mark a task RUNNING, preserving prior success/planning metadata."""
        now_str = kst_iso(now)
        detail_json = (
            json.dumps(dict(detail), ensure_ascii=False, sort_keys=True)
            if detail is not None
            else None
        )
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO scheduler_checkpoints (
                    task_key, last_planned_for_date, last_started_at,
                    last_wake_epoch_id, status, detail_json, updated_at
                ) VALUES (?, ?, ?, ?, 'RUNNING', COALESCE(?, '{}'), ?)
                ON CONFLICT(task_key) DO UPDATE SET
                    last_planned_for_date = COALESCE(
                        excluded.last_planned_for_date,
                        scheduler_checkpoints.last_planned_for_date
                    ),
                    last_started_at = excluded.last_started_at,
                    last_wake_epoch_id = COALESCE(
                        excluded.last_wake_epoch_id,
                        scheduler_checkpoints.last_wake_epoch_id
                    ),
                    status = 'RUNNING',
                    detail_json = COALESCE(?, scheduler_checkpoints.detail_json),
                    updated_at = excluded.updated_at;
                """,
                (
                    task_key,
                    planned_for_date,
                    now_str,
                    wake_epoch_id,
                    detail_json,
                    now_str,
                    detail_json,
                ),
            )
            return row_to_checkpoint(self._fetch_row(conn, task_key))

    def complete_task(
        self,
        task_key: str,
        *,
        status: SchedulerTaskStatus = SchedulerTaskStatus.SUCCEEDED,
        detail: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> SchedulerCheckpoint:
        """Finish a RUNNING task as SUCCEEDED, INTERRUPTED_BY_SLEEP, or FAILED."""
        if status not in _TERMINAL_STATUSES:
            raise ValueError(f"Completion status must be terminal, got {status.value}")
        if self.get_checkpoint(task_key) is None:
            raise CheckpointNotFoundError(f"Checkpoint not found: {task_key}")

        now_str = kst_iso(now)
        detail_json = (
            json.dumps(dict(detail), ensure_ascii=False, sort_keys=True)
            if detail is not None
            else None
        )
        with self.db.write_transaction() as conn:
            conn.execute(
                """
                UPDATE scheduler_checkpoints
                SET status = ?,
                    last_succeeded_at = CASE WHEN ? = 'SUCCEEDED' THEN ? ELSE last_succeeded_at END,
                    detail_json = COALESCE(?, detail_json),
                    updated_at = ?
                WHERE task_key = ?;
                """,
                (
                    status.value,
                    status.value,
                    now_str,
                    detail_json,
                    now_str,
                    task_key,
                ),
            )
            return row_to_checkpoint(self._fetch_row(conn, task_key))

    def interrupt_task(
        self,
        task_key: str,
        *,
        detail: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> SchedulerCheckpoint:
        """Fail closed when Windows sleep interrupts an in-flight task."""
        return self.complete_task(
            task_key,
            status=SchedulerTaskStatus.INTERRUPTED_BY_SLEEP,
            detail=detail,
            now=now,
        )

    def fail_task(
        self,
        task_key: str,
        *,
        detail: Mapping[str, Any] | None = None,
        now: str | None = None,
    ) -> SchedulerCheckpoint:
        return self.complete_task(
            task_key,
            status=SchedulerTaskStatus.FAILED,
            detail=detail,
            now=now,
        )

    def update_checkpoint(self, task_key: str, **fields: object) -> SchedulerCheckpoint:
        assignments, values = _build_assignments(fields)
        with self.db.write_transaction() as conn:
            current = row_to_checkpoint(self._fetch_row(conn, task_key))
            if not assignments:
                return current
            now_str = kst_now_iso()
            columns_sql = ", ".join(f"{column} = ?" for column in assignments)
            conn.execute(
                f"""
                UPDATE scheduler_checkpoints
                SET {columns_sql}, updated_at = ?
                WHERE task_key = ?;
                """,
                (*values, now_str, task_key),
            )
            return row_to_checkpoint(self._fetch_row(conn, task_key))

    def delete_checkpoint(self, task_key: str) -> bool:
        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                "DELETE FROM scheduler_checkpoints WHERE task_key = ?;", (task_key,)
            )
            return cursor.rowcount == 1

    @staticmethod
    def _fetch_row(conn: sqlite3.Connection, task_key: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM scheduler_checkpoints WHERE task_key = ?;", (task_key,)
        ).fetchone()
        if row is None:
            raise CheckpointNotFoundError(f"Checkpoint not found: {task_key}")
        return cast(sqlite3.Row, row)


def _build_assignments(fields: Mapping[str, object]) -> tuple[list[str], list[object]]:
    assignments: list[str] = []
    values: list[object] = []
    for key, value in fields.items():
        if key == "status":
            assignments.append("status")
            values.append(SchedulerTaskStatus(str(value)).value)
        elif key in _TEXT_FIELDS:
            if value is not None and not isinstance(value, str):
                raise TypeError(f"{key} must be a string or None")
            assignments.append(_TEXT_FIELDS[key])
            values.append(value)
        elif key == "detail":
            if not isinstance(value, Mapping):
                raise TypeError("detail must be a mapping")
            assignments.append("detail_json")
            values.append(json.dumps(dict(value), ensure_ascii=False, sort_keys=True))
        else:
            raise ValueError(f"Unsupported checkpoint update field: {key}")
    return assignments, values

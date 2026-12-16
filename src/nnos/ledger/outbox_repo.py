"""Typed repository for the persistent transactional ``outbox_jobs`` queue."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping, Sequence
from typing import Any, cast

from nnos.domain.entities import (
    PRIORITY_PUBLISH,
    OutboxJob,
    generate_id,
)
from nnos.domain.enums import ChannelCode, OutboxJobStatus, OutboxJobType
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.errors import OutboxJobNotFoundError, OutboxJobStateError
from nnos.ledger.mappers import row_to_outbox
from nnos.ledger.time_utils import kst_iso, kst_iso_after


class OutboxRepository:
    """Idempotent enqueue, priority claim, lease, and fail-closed recovery."""

    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db

    def enqueue(
        self,
        *,
        idempotency_key: str,
        job_type: OutboxJobType,
        sku_id: str,
        channel_code: ChannelCode,
        priority: int = PRIORITY_PUBLISH,
        account_id: str = "default",
        listing_id: str | None = None,
        payload: Mapping[str, Any] | None = None,
        available_at: str | None = None,
        job_id: str | None = None,
        now: str | None = None,
    ) -> tuple[OutboxJob, bool]:
        """Insert once by ``idempotency_key``; return ``(job, created)``.

        When the key already exists the original row is returned unchanged and
        ``created`` is ``False``; a duplicate dispatch can never be enqueued.
        """
        if not idempotency_key:
            raise ValueError("idempotency_key must not be empty")
        if isinstance(priority, bool) or not isinstance(priority, int):
            raise TypeError("priority must be an integer")
        assigned_id = job_id or generate_id("job")
        now_str = kst_iso(now)
        available_str = kst_iso(available_at or now_str)

        with self.db.write_transaction() as conn:
            cursor = conn.execute(
                """
                INSERT INTO outbox_jobs (
                    job_id, idempotency_key, job_type, priority,
                    sku_id, listing_id, channel_code, account_id,
                    payload_json, status, attempt_count, available_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', 0, ?, ?, ?)
                ON CONFLICT(idempotency_key) DO NOTHING;
                """,
                (
                    assigned_id,
                    idempotency_key,
                    job_type.value,
                    priority,
                    sku_id,
                    listing_id,
                    channel_code.value,
                    account_id,
                    json.dumps(dict(payload or {}), ensure_ascii=False, sort_keys=True),
                    available_str,
                    now_str,
                    now_str,
                ),
            )
            created = cursor.rowcount == 1
            row = conn.execute(
                "SELECT * FROM outbox_jobs WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
            assert row is not None
            return row_to_outbox(row), created

    def get_job(self, job_id: str) -> OutboxJob | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM outbox_jobs WHERE job_id = ?;", (job_id,)
            ).fetchone()
        return row_to_outbox(row) if row is not None else None

    def get_by_idempotency_key(self, idempotency_key: str) -> OutboxJob | None:
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM outbox_jobs WHERE idempotency_key = ?;",
                (idempotency_key,),
            ).fetchone()
        return row_to_outbox(row) if row is not None else None

    def list_jobs(
        self,
        *,
        status: OutboxJobStatus | None = None,
        sku_id: str | None = None,
        limit: int | None = None,
    ) -> list[OutboxJob]:
        if limit is not None and limit <= 0:
            raise ValueError("limit must be > 0")
        clauses: list[str] = []
        params: list[object] = []
        if status is not None:
            clauses.append("status = ?")
            params.append(status.value)
        if sku_id is not None:
            clauses.append("sku_id = ?")
            params.append(sku_id)
        sql = "SELECT * FROM outbox_jobs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY priority ASC, available_at ASC, created_at ASC, job_id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        sql += ";"
        with self.db.read_connection() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [row_to_outbox(row) for row in rows]

    def claim_next(
        self,
        *,
        worker_id: str,
        now: str | None = None,
        lease_seconds: int = 300,
        job_types: Sequence[OutboxJobType] | None = None,
        job_id: str | None = None,
    ) -> OutboxJob | None:
        """Claim the most urgent PENDING job with an ``IN_FLIGHT`` lease."""
        if not worker_id:
            raise ValueError("worker_id must not be empty")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be > 0")
        now_str = kst_iso(now)
        lease_str = kst_iso_after(now_str, seconds=lease_seconds)

        type_clause = ""
        params: list[object] = [now_str]
        job_clause = ""
        if job_id is not None:
            if not job_id.strip():
                raise ValueError("job_id must not be empty when specified")
            job_clause = " AND job_id = ?"
            params.append(job_id)
        if job_types is not None:
            if not job_types:
                return None
            type_clause = f" AND job_type IN ({', '.join('?' for _ in job_types)})"
            params.extend(job_type.value for job_type in job_types)

        with self.db.write_transaction() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM outbox_jobs
                WHERE status = 'PENDING' AND available_at <= ?
                {job_clause}
                {type_clause}
                ORDER BY priority ASC, available_at ASC, created_at ASC, job_id ASC
                LIMIT 1;
                """,
                tuple(params),
            ).fetchone()
            if row is None:
                return None

            job_id = str(row["job_id"])
            cursor = conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'IN_FLIGHT',
                    attempt_count = attempt_count + 1,
                    locked_by = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE job_id = ? AND status = 'PENDING';
                """,
                (worker_id, lease_str, now_str, job_id),
            )
            if cursor.rowcount != 1:
                raise OutboxJobStateError(
                    f"Job {job_id} changed state while being claimed"
                )
            claimed = conn.execute(
                "SELECT * FROM outbox_jobs WHERE job_id = ?;", (job_id,)
            ).fetchone()
            assert claimed is not None
            return row_to_outbox(claimed)

    def complete_job(
        self,
        job_id: str,
        *,
        worker_id: str | None = None,
        now: str | None = None,
    ) -> OutboxJob:
        """Mark an IN_FLIGHT job DONE and release its lease."""
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            if current.status == OutboxJobStatus.DONE:
                return current
            self._require_in_flight(current, worker_id)
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'DONE',
                    lease_expires_at = NULL,
                    locked_by = NULL,
                    last_error = '',
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (now_str, job_id),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def defer_job(
        self,
        job_id: str,
        *,
        scheduled_for_kst: str,
        available_at: str,
        worker_id: str | None = None,
        now: str | None = None,
    ) -> OutboxJob:
        """Return a confirmed pre-submit capacity block to PENDING for a later slot."""
        now_str = kst_iso(now)
        available_str = kst_iso(available_at)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            self._require_in_flight(current, worker_id)
            if (
                current.channel_code != ChannelCode.BAND
                or current.job_type != OutboxJobType.PUBLISH
            ):
                raise OutboxJobStateError("Only BAND publish jobs can be deferred for capacity.")
            payload = dict(current.payload)
            payload["scheduled_for_kst"] = scheduled_for_kst
            payload["deferred_reason"] = "capacity_full"
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'PENDING', payload_json = ?, available_at = ?,
                    lease_expires_at = NULL, locked_by = NULL,
                    last_error = 'DEFERRED: BAND reservation capacity is full', updated_at = ?
                WHERE job_id = ?;
                """,
                (
                    json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    available_str,
                    now_str,
                    job_id,
                ),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def fail_job(
        self,
        job_id: str,
        *,
        error: str,
        worker_id: str | None = None,
        force_dead: bool = False,
        retryable: bool = False,
        max_attempts: int = 3,
        now: str | None = None,
    ) -> OutboxJob:
        """Fail an IN_FLIGHT job as retryable, ambiguous, or exhausted.

        Retryable failures are known not to have submitted an external side effect;
        callers may explicitly requeue them with ``retry_failed_job``. Ambiguous
        side effects remain quarantined, and only exhausted retries reach ``DEAD``.
        """
        if max_attempts <= 0:
            raise ValueError("max_attempts must be > 0")
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            self._require_in_flight(current, worker_id)
            target = (
                OutboxJobStatus.FAILED
                if retryable
                else OutboxJobStatus.DEAD
                if force_dead or current.attempt_count >= max_attempts
                else OutboxJobStatus.RECONCILE_REQUIRED
            )
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = ?,
                    lease_expires_at = NULL,
                    locked_by = NULL,
                    last_error = ?,
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (target.value, error, now_str, job_id),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def retry_failed_job(self, job_id: str, *, now: str | None = None) -> OutboxJob:
        """Make a known pre-submit failure immediately claimable again."""
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            if current.status != OutboxJobStatus.FAILED:
                raise OutboxJobStateError(
                    f"Job {job_id} is {current.status.value}, not FAILED"
                )
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'PENDING', attempt_count = 0, available_at = ?,
                    lease_expires_at = NULL, locked_by = NULL,
                    last_error = '', updated_at = ?
                WHERE job_id = ?;
                """,
                (now_str, now_str, job_id),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def quarantine_job(
        self,
        job_id: str,
        *,
        error: str,
        worker_id: str | None = None,
        now: str | None = None,
    ) -> OutboxJob:
        """Immediately isolate an ambiguous external side effect without retrying it."""
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            self._require_in_flight(current, worker_id)
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'RECONCILE_REQUIRED',
                    lease_expires_at = NULL,
                    locked_by = NULL,
                    last_error = ?,
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (error, now_str, job_id),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def reclaim_expired_leases(self, *, now: str | None = None) -> list[OutboxJob]:
        """Release expired leases without routing ordinary publish failures to exceptions.

        A PUBLISH lease is made explicitly retryable as FAILED; sale-lock mutations
        remain quarantined because sibling delists protect against double selling.
        """
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            expired_ids = [
                str(row["job_id"])
                for row in conn.execute(
                    """
                    SELECT job_id FROM outbox_jobs
                    WHERE status = 'IN_FLIGHT'
                      AND lease_expires_at IS NOT NULL
                      AND lease_expires_at < ?
                    ORDER BY job_id ASC;
                    """,
                    (now_str,),
                ).fetchall()
            ]
            if not expired_ids:
                return []
            placeholders = ", ".join("?" for _ in expired_ids)
            conn.execute(
                f"""
                UPDATE outbox_jobs
                SET status = CASE
                        WHEN job_type = 'PUBLISH' THEN 'FAILED'
                        ELSE 'RECONCILE_REQUIRED'
                    END,
                    lease_expires_at = NULL,
                    locked_by = NULL,
                    last_error = 'LEASE_EXPIRED: worker interrupted before acknowledgement',
                    updated_at = ?
                WHERE job_id IN ({placeholders});
                """,
                (now_str, *expired_ids),
            )
            rows = conn.execute(
                f"SELECT * FROM outbox_jobs WHERE job_id IN ({placeholders}) "
                "ORDER BY job_id ASC;",
                tuple(expired_ids),
            ).fetchall()
            return [row_to_outbox(row) for row in rows]

    def requeue_for_reconcile(self, job_id: str, *, now: str | None = None) -> OutboxJob:
        """Explicitly return a reconciled job to PENDING for a fresh claim."""
        now_str = kst_iso(now)
        with self.db.write_transaction() as conn:
            current = row_to_outbox(self._fetch_row(conn, job_id))
            if current.status != OutboxJobStatus.RECONCILE_REQUIRED:
                raise OutboxJobStateError(
                    f"Job {job_id} is {current.status.value}, not RECONCILE_REQUIRED"
                )
            conn.execute(
                """
                UPDATE outbox_jobs
                SET status = 'PENDING',
                    attempt_count = 0,
                    available_at = ?,
                    lease_expires_at = NULL,
                    locked_by = NULL,
                    last_error = '',
                    updated_at = ?
                WHERE job_id = ?;
                """,
                (now_str, now_str, job_id),
            )
            return row_to_outbox(self._fetch_row(conn, job_id))

    def delete_job(self, job_id: str) -> bool:
        with self.db.write_transaction() as conn:
            cursor = conn.execute("DELETE FROM outbox_jobs WHERE job_id = ?;", (job_id,))
            return cursor.rowcount == 1

    @staticmethod
    def _require_in_flight(job: OutboxJob, worker_id: str | None) -> None:
        if job.status != OutboxJobStatus.IN_FLIGHT:
            raise OutboxJobStateError(
                f"Job {job.job_id} is {job.status.value}, expected IN_FLIGHT"
            )
        if worker_id is not None and job.locked_by != worker_id:
            raise OutboxJobStateError(
                f"Job {job.job_id} is leased by {job.locked_by!r}, not {worker_id!r}"
            )

    @staticmethod
    def _fetch_row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM outbox_jobs WHERE job_id = ?;", (job_id,)
        ).fetchone()
        if row is None:
            raise OutboxJobNotFoundError(f"Outbox job not found: {job_id}")
        return cast(sqlite3.Row, row)

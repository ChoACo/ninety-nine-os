"""Serialized CDP & automation job queue with Damine 21:00 Lockout Guard."""

from __future__ import annotations

import logging
import queue
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from nnos.hub.event_bus import HubEventBus

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))

# Priority levels (lower number executes first)
PRIORITY_LOCKOUT = 0
PRIORITY_HIGH = 10
PRIORITY_NORMAL = 50


def is_damine_lockout_window(now: datetime | None = None) -> bool:
    """Return True during Damine 20:57:30 ~ 21:01:00 KST absolute lockout window."""
    current = (now or datetime.now(KST)).astimezone(KST)
    sec_of_day = current.hour * 3600 + current.minute * 60 + current.second
    start_sec = 20 * 3600 + 57 * 60 + 30
    end_sec = 21 * 3600 + 1 * 60
    return start_sec <= sec_of_day < end_sec


@dataclass(slots=True)
class JobRecord:
    """Tracked background job executed sequentially on the server worker."""

    job_id: str
    store_id: str
    job_type: str
    priority: int
    payload: dict[str, Any] = field(default_factory=dict)
    status: str = "queued"  # queued | running | completed | failed | cancelled
    result: dict[str, Any] | None = None
    error: str | None = None
    created_at: str = field(default_factory=lambda: datetime.now(KST).isoformat(timespec="seconds"))
    started_at: str | None = None
    finished_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "store_id": self.store_id,
            "job_type": self.job_type,
            "priority": self.priority,
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


JobHandler = Callable[[JobRecord], dict[str, Any]]


class SerialJobQueue:
    """Single-worker priority queue ensuring CDP tasks never collide."""

    def __init__(
        self,
        event_bus: HubEventBus,
        *,
        dry_run: bool = True,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._dry_run = dry_run
        self._now_fn = now_fn or (lambda: datetime.now(KST))
        self._pq: queue.PriorityQueue[tuple[int, int, str]] = queue.PriorityQueue()
        self._seq = 0
        self._lock = threading.Lock()
        self._jobs: dict[str, JobRecord] = {}
        self._handlers: dict[str, JobHandler] = {}
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None

    def register_handler(self, job_type: str, handler: JobHandler) -> None:
        self._handlers[job_type] = handler

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop_event.clear()
        self._worker = threading.Thread(
            target=self._run_loop, name="nnos-v3-job-worker", daemon=True
        )
        self._worker.start()

    def stop(self, timeout: float = 3.0) -> None:
        self._stop_event.set()
        if self._worker and self._worker.is_alive():
            self._worker.join(timeout=timeout)

    def enqueue(
        self,
        *,
        store_id: str,
        job_type: str,
        payload: dict[str, Any] | None = None,
        priority: int = PRIORITY_NORMAL,
    ) -> JobRecord:
        if priority > PRIORITY_LOCKOUT and is_damine_lockout_window(self._now_fn()):
            raise RuntimeError(
                "다미네 21:00 정각 마감 보호 구간(20:57:30~21:01:00)에는 "
                "일반 작업을 예약할 수 없습니다."
            )
        job_id = uuid.uuid4().hex[:12]
        rec = JobRecord(
            job_id=job_id,
            store_id=store_id,
            job_type=job_type,
            priority=priority,
            payload=dict(payload or {}),
        )
        with self._lock:
            self._seq += 1
            seq = self._seq
            self._jobs[job_id] = rec
            if len(self._jobs) > 500:
                oldest_keys = list(self._jobs.keys())[:-500]
                for k in oldest_keys:
                    if self._jobs[k].status in {"completed", "failed", "cancelled"}:
                        self._jobs.pop(k, None)
        self._pq.put((priority, seq, job_id))
        self._event_bus.publish("job_queued", store_id, rec.to_dict())
        return rec

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())[-max(1, min(limit, 200)) :]
        return [j.to_dict() for j in reversed(items)]

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                priority, seq, job_id = self._pq.get(timeout=0.25)
            except queue.Empty:
                continue

            rec = self.get(job_id)
            if rec is None or rec.status == "cancelled":
                continue

            if priority > PRIORITY_LOCKOUT and is_damine_lockout_window(self._now_fn()):
                self._pq.put((priority, seq, job_id))
                time.sleep(0.5)
                continue

            rec.status = "running"
            rec.started_at = self._now_fn().isoformat(timespec="seconds")
            self._event_bus.publish("job_started", rec.store_id, rec.to_dict())

            try:
                handler = self._handlers.get(rec.job_type)
                if handler is not None:
                    rec.result = handler(rec)
                elif self._dry_run:
                    rec.result = {
                        "dry_run": True,
                        "message": f"[DRY-RUN] {rec.job_type} simulated for {rec.store_id}",
                    }
                else:
                    raise ValueError(f"No handler registered for job_type={rec.job_type}")
                rec.status = "completed"
            except Exception as exc:
                logger.exception("Job failed: %s (%s)", rec.job_id, rec.job_type)
                rec.status = "failed"
                rec.error = str(exc)
            finally:
                rec.finished_at = self._now_fn().isoformat(timespec="seconds")
                self._event_bus.publish(f"job_{rec.status}", rec.store_id, rec.to_dict())

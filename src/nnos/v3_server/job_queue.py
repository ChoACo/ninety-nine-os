"""Serialized CDP & automation job queue with Damine 21:00 Lockout Guard."""

from __future__ import annotations

import heapq
import json
import logging
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nnos.domain.damine_lockout import is_damine_lockout_window_kst
from nnos.hub.event_bus import HubEventBus

logger = logging.getLogger(__name__)
KST = timezone(timedelta(hours=9))

# Priority levels (lower number executes first)
PRIORITY_LOCKOUT = 0
PRIORITY_HIGH = 10
PRIORITY_NORMAL = 50


def is_damine_lockout_window(now: datetime | None = None) -> bool:
    """Return True during Damine 21:00 close & 22:00 emergency reopen lockout windows."""
    return is_damine_lockout_window_kst(now)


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

    def to_persisted_dict(self) -> dict[str, Any]:
        return {
            **self.to_dict(),
            "payload": self.payload,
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
        persistence_path: Path | None = None,
    ) -> None:
        self._event_bus = event_bus
        self._dry_run = dry_run
        self._now_fn = now_fn or (lambda: datetime.now(KST))
        self._persistence_path = persistence_path
        self._heap: list[tuple[int, int, str]] = []
        self._seq = 0
        self._lock = threading.Lock()
        self._cond = threading.Condition(self._lock)
        self._jobs: dict[str, JobRecord] = {}
        self._handlers: dict[str, JobHandler] = {}
        self._stop_event = threading.Event()
        self._worker: threading.Thread | None = None
        self._load_persisted()

    def _load_persisted(self) -> None:
        if self._persistence_path is None or not self._persistence_path.is_file():
            return
        try:
            raw = json.loads(self._persistence_path.read_text(encoding="utf-8"))
        except Exception as exc:
            logger.debug("Failed loading job queue state: %s", exc)
            return
        if not isinstance(raw, list):
            return
        now_iso = self._now_fn().isoformat(timespec="seconds")
        dirty = False
        for item in raw[-200:]:
            if not isinstance(item, dict) or not item.get("job_id"):
                continue
            status = str(item.get("status") or "failed")
            error = item.get("error")
            finished_at = item.get("finished_at")
            if status == "running":
                status = "failed"
                error = error or "서버 재기동으로 작업이 중단되었습니다."
                finished_at = finished_at or now_iso
                dirty = True
            rec = JobRecord(
                job_id=str(item["job_id"]),
                store_id=str(item.get("store_id") or "ninety_nine"),
                job_type=str(item.get("job_type") or ""),
                priority=int(item.get("priority", PRIORITY_NORMAL)),
                payload=dict(item.get("payload") or {}),
                status=status,
                result=item.get("result") if isinstance(item.get("result"), dict) else None,
                error=str(error) if error else None,
                created_at=str(item.get("created_at") or now_iso),
                started_at=item.get("started_at"),
                finished_at=finished_at,
            )
            self._jobs[rec.job_id] = rec
            if rec.status == "queued":
                self._seq += 1
                heapq.heappush(self._heap, (rec.priority, self._seq, rec.job_id))
        if dirty:
            with self._lock:
                self._save_persisted_unlocked()

    def _save_persisted_unlocked(self) -> None:
        if self._persistence_path is None:
            return
        try:
            self._persistence_path.parent.mkdir(parents=True, exist_ok=True)
            rows = [rec.to_persisted_dict() for rec in list(self._jobs.values())[-200:]]
            tmp = self._persistence_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
            tmp.replace(self._persistence_path)
        except Exception as exc:
            logger.debug("Failed saving job queue state: %s", exc)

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
        with self._cond:
            self._cond.notify_all()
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
                "다미네 마감 보호 구간(20:57:30~21:01:30 / 21:57:30~22:01:30)에는 "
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
        with self._cond:
            self._seq += 1
            seq = self._seq
            self._jobs[job_id] = rec
            if len(self._jobs) > 500:
                oldest_keys = list(self._jobs.keys())[:-500]
                for k in oldest_keys:
                    if self._jobs[k].status in {"completed", "failed", "cancelled"}:
                        self._jobs.pop(k, None)
            heapq.heappush(self._heap, (priority, seq, job_id))
            self._save_persisted_unlocked()
            self._cond.notify_all()
        self._event_bus.publish("job_queued", store_id, rec.to_dict())
        return rec

    def get(self, job_id: str) -> JobRecord | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_recent(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock:
            items = list(self._jobs.values())[-max(1, min(limit, 200)) :]
        return [j.to_dict() for j in reversed(items)]

    def _next_ready_job(self) -> JobRecord | None:
        with self._cond:
            while not self._stop_event.is_set():
                while self._heap:
                    top_prio, _seq, top_id = self._heap[0]
                    rec = self._jobs.get(top_id)
                    if rec is None or rec.status == "cancelled":
                        heapq.heappop(self._heap)
                        continue
                    if top_prio > PRIORITY_LOCKOUT and is_damine_lockout_window(self._now_fn()):
                        break
                    heapq.heappop(self._heap)
                    rec.status = "running"
                    rec.started_at = self._now_fn().isoformat(timespec="seconds")
                    self._save_persisted_unlocked()
                    return rec
                self._cond.wait(timeout=1.0)
        return None

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            rec = self._next_ready_job()
            if rec is None:
                continue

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
                with self._lock:
                    self._save_persisted_unlocked()
                self._event_bus.publish(f"job_{rec.status}", rec.store_id, rec.to_dict())

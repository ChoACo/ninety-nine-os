"""Thread-safe real-time event bus for Headless Hub SSE fan-out (v2.5)."""

from __future__ import annotations

import json
import queue
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from nnos.domain.entities import kst_now_iso


@dataclass(frozen=True, slots=True)
class HubEvent:
    """Immutable real-time event pushed from the Mini-PC Hub to connected clients."""

    event_type: str
    store_id: str
    payload: dict[str, Any] = field(default_factory=dict)
    emitted_at: str = field(default_factory=kst_now_iso)

    def to_sse_frame(self) -> bytes:
        data = json.dumps(
            {
                "event_type": self.event_type,
                "store_id": self.store_id,
                "emitted_at": self.emitted_at,
                "payload": self.payload,
            },
            ensure_ascii=False,
        )
        return f"event: {self.event_type}\ndata: {data}\n\n".encode()


class HubEventBus:
    """In-process pub/sub fan-out bus with bounded per-subscriber queues."""

    def __init__(self, *, max_queue_size: int = 128) -> None:
        self._lock = threading.Lock()
        self._subscribers: set[queue.Queue[HubEvent]] = set()
        self._listeners: list[Callable[[HubEvent], None]] = []
        self._max_queue_size = max(8, int(max_queue_size))

    def publish(
        self,
        event_type: str,
        store_id: str,
        payload: dict[str, Any] | None = None,
    ) -> HubEvent:
        event = HubEvent(
            event_type=event_type.strip() or "update",
            store_id=store_id.strip() or "ninety_nine",
            payload=dict(payload) if payload is not None else {},
        )
        with self._lock:
            targets = list(self._subscribers)
            listeners = list(self._listeners)
        for cb in listeners:
            try:
                cb(event)
            except Exception:
                pass
        for q in targets:
            try:
                q.put_nowait(event)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(event)
                except queue.Full:
                    pass
        return event

    @contextmanager
    def subscribe(self) -> Iterator[queue.Queue[HubEvent]]:
        q: queue.Queue[HubEvent] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subscribers.add(q)
        try:
            yield q
        finally:
            with self._lock:
                self._subscribers.discard(q)

    def add_listener(self, callback: Callable[[HubEvent], None]) -> None:
        """Register a lightweight synchronous listener invoked on every published event."""
        with self._lock:
            if callback not in self._listeners:
                self._listeners.append(callback)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)


__all__ = ["HubEvent", "HubEventBus"]

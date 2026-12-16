"""Lightweight thread-safe TTL cache for expensive read-only hub endpoints."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


class TtlCache:
    """In-memory TTL cache preventing repeated disk/DB walks on rapid UI tab switches."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, tuple[float, object]] = {}

    def get_or_set(self, key: str, ttl_sec: float, loader: Callable[[], T]) -> T:
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit[0] > now:
                return hit[1]  # type: ignore[return-value]
        val = loader()
        with self._lock:
            self._entries[key] = (time.monotonic() + ttl_sec, val)
        return val

    def invalidate(self, prefix: str = "") -> None:
        with self._lock:
            if not prefix:
                self._entries.clear()
                return
            for k in [k for k in self._entries if k.startswith(prefix)]:
                self._entries.pop(k, None)


_GLOBAL_CACHE = TtlCache()


def get_hub_cache() -> TtlCache:
    return _GLOBAL_CACHE

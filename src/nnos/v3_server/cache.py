"""Thread-safe SWR + Single-Flight cache for slow read-only hub endpoints."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypeVar

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(slots=True)
class _CacheEntry:
    fresh_until: float
    stale_until: float
    value: object


class TtlCache:
    """In-memory cache supporting strict TTL or Stale-While-Revalidate + single-flight."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, _CacheEntry] = {}
        self._inflight: dict[str, threading.Event] = {}
        self._refreshing: set[str] = set()

    def _spawn_background_refresh_unlocked(
        self,
        key: str,
        fresh_ttl: float,
        stale_ttl: float,
        loader: Callable[[], T],
        *,
        on_refresh: Callable[[T], None] | None = None,
    ) -> None:
        if key in self._refreshing:
            return
        self._refreshing.add(key)

        def _worker() -> None:
            try:
                val = loader()
                now = time.monotonic()
                with self._lock:
                    self._entries[key] = _CacheEntry(
                        fresh_until=now + fresh_ttl,
                        stale_until=now + fresh_ttl + stale_ttl,
                        value=val,
                    )
                if on_refresh is not None:
                    try:
                        on_refresh(val)
                    except Exception as exc:
                        logger.debug("SWR refresh callback failed for %s: %s", key, exc)
            except Exception as exc:
                logger.debug("SWR background refresh failed for %s: %s", key, exc)
            finally:
                with self._lock:
                    self._refreshing.discard(key)

        threading.Thread(
            target=_worker,
            name=f"nnos-swr-{key[:24]}",
            daemon=True,
        ).start()

    def get_or_set(
        self,
        key: str,
        ttl_sec: float,
        loader: Callable[[], T],
        *,
        stale_ttl_sec: float = 0.0,
    ) -> T:
        fresh_ttl = max(0.0, float(ttl_sec))
        stale_ttl = max(0.0, float(stale_ttl_sec))
        while True:
            now = time.monotonic()
            wait_event: threading.Event | None = None
            is_leader = False
            with self._lock:
                hit = self._entries.get(key)
                if hit is not None:
                    if hit.fresh_until > now:
                        return hit.value  # type: ignore[return-value]
                    if stale_ttl > 0.0 and hit.stale_until > now:
                        self._spawn_background_refresh_unlocked(key, fresh_ttl, stale_ttl, loader)
                        return hit.value  # type: ignore[return-value]
                existing_evt = self._inflight.get(key)
                if existing_evt is not None:
                    wait_event = existing_evt
                else:
                    wait_event = threading.Event()
                    self._inflight[key] = wait_event
                    is_leader = True

            if not is_leader:
                wait_event.wait(timeout=30.0)
                with self._lock:
                    hit = self._entries.get(key)
                    check_now = time.monotonic()
                    if hit is not None and (
                        hit.fresh_until > check_now
                        or (stale_ttl > 0.0 and hit.stale_until > check_now)
                    ):
                        return hit.value  # type: ignore[return-value]
                # Fallback if leader failed without populating cache: loop and try once
                return loader()

            try:
                val = loader()
                done_now = time.monotonic()
                with self._lock:
                    self._entries[key] = _CacheEntry(
                        fresh_until=done_now + fresh_ttl,
                        stale_until=done_now + fresh_ttl + stale_ttl,
                        value=val,
                    )
                return val
            finally:
                with self._lock:
                    self._inflight.pop(key, None)
                    wait_event.set()

    def get_or_set_swr(
        self,
        key: str,
        fresh_ttl_sec: float,
        stale_ttl_sec: float,
        loader: Callable[[], T],
    ) -> T:
        return self.get_or_set(key, fresh_ttl_sec, loader, stale_ttl_sec=stale_ttl_sec)

    def get_or_set_swr_async(
        self,
        key: str,
        fresh_ttl_sec: float,
        stale_ttl_sec: float,
        loader: Callable[[], T],
        *,
        fallback: T,
        force_refresh: bool = False,
        on_refresh: Callable[[T], None] | None = None,
    ) -> T:
        """Return a cached/fallback value immediately and refresh in a single-flight thread."""
        fresh_ttl = max(0.0, float(fresh_ttl_sec))
        stale_ttl = max(0.0, float(stale_ttl_sec))
        now = time.monotonic()
        with self._lock:
            hit = self._entries.get(key)
            if hit is not None and hit.fresh_until > now and not force_refresh:
                return hit.value  # type: ignore[return-value]
            self._spawn_background_refresh_unlocked(
                key,
                fresh_ttl,
                stale_ttl,
                loader,
                on_refresh=on_refresh,
            )
            if hit is not None:
                return hit.value  # type: ignore[return-value]
        return fallback

    def invalidate(self, prefix: str = "", *, hard: bool = False) -> None:
        with self._lock:
            if not prefix:
                if hard:
                    self._entries.clear()
                    return
                for entry in self._entries.values():
                    entry.fresh_until = 0.0
                return
            for k in [k for k in self._entries if k.startswith(prefix)]:
                if hard:
                    self._entries.pop(k, None)
                else:
                    self._entries[k].fresh_until = 0.0

    def invalidate_store(self, store_id: str, *, hard: bool = False) -> None:
        """Mark all read caches associated with ``store_id`` stale (preserving SWR fallback)."""
        sid = str(store_id or "").strip()
        if not sid:
            self.invalidate("", hard=hard)
            return
        prefixes = (
            f"mc:{sid}",
            f"live:{sid}",
            f"band:{sid}:",
            f"inventory:{sid}:",
            f"rotation:{sid}:",
            f"pickup:{sid}:",
            f"hub:ai:{sid}",
            "hub:ai:all",
            "hub:storage",
            "consolidated:",
            "diag:",
        )
        with self._lock:
            for k in [k for k in self._entries if k.startswith(prefixes)]:
                if hard:
                    self._entries.pop(k, None)
                else:
                    self._entries[k].fresh_until = 0.0

    def warm_entry_count(self) -> int:
        with self._lock:
            return len(self._entries)


_GLOBAL_CACHE = TtlCache()


def get_hub_cache() -> TtlCache:
    return _GLOBAL_CACHE

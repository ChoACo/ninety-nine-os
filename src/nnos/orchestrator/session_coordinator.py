"""PR-75: Per-channel session coordinator for User-First Preemption & zero CDP collision."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager


class ChannelSessionCoordinator:
    """Coordinate independent Bunjang and Band Chrome CDP sessions safely.

    Design invariants:
    - ``bunjang`` and ``band`` own separate locks so autonomous Bunjang work and
      interactive Band work (or vice versa) can run concurrently without blocking.
    - Autonomous clockwork gears acquire locks **non-blockingly** and abort
      immediately if the user is active on the same channel.
    - User actions set the per-channel yield flag first, wait cleanly for any
      in-flight autonomous atomic step to finish, and hold exclusive control.
    """

    VALID_CHANNELS: tuple[str, ...] = ("bunjang", "band")

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {
            ch: threading.Lock() for ch in self.VALID_CHANNELS
        }
        self._yield_events: dict[str, threading.Event] = {
            ch: threading.Event() for ch in self.VALID_CHANNELS
        }
        self._active_owner: dict[str, str] = {ch: "" for ch in self.VALID_CHANNELS}
        self._meta_lock = threading.Lock()

    @classmethod
    def _normalize_channels(cls, scope: str) -> tuple[str, ...]:
        raw = str(scope or "").strip().lower()
        if raw == "both":
            return cls.VALID_CHANNELS
        if raw in cls.VALID_CHANNELS:
            return (raw,)
        return ()

    def request_user_yield(self, channel_scope: str) -> None:
        """Signal autonomous gears on ``channel_scope`` to yield immediately."""
        for ch in self._normalize_channels(channel_scope):
            self._yield_events[ch].set()

    def clear_user_yield(self, channel_scope: str) -> None:
        """Clear yield signal after user foreground task finishes."""
        for ch in self._normalize_channels(channel_scope):
            self._yield_events[ch].clear()

    def is_yield_requested(self, channel_scope: str) -> bool:
        """Return True if a user task has requested priority on any channel in scope."""
        return any(
            self._yield_events[ch].is_set()
            for ch in self._normalize_channels(channel_scope)
        )

    def active_owner(self, channel: str) -> str:
        """Return current owner ('user' | 'autonomous' | '') for diagnostics."""
        with self._meta_lock:
            return self._active_owner.get(str(channel).strip().lower(), "")

    @contextmanager
    def try_acquire_autonomous(self, channel_scope: str) -> Iterator[bool]:
        """Attempt non-blocking lock acquisition for a background autonomous gear."""
        channels = self._normalize_channels(channel_scope)
        if not channels:
            yield True
            return
        if self.is_yield_requested(channel_scope):
            yield False
            return

        acquired: list[str] = []
        try:
            for ch in channels:
                if self._yield_events[ch].is_set() or not self._locks[ch].acquire(blocking=False):
                    for prev in reversed(acquired):
                        self._locks[prev].release()
                    acquired.clear()
                    yield False
                    return
                acquired.append(ch)
            with self._meta_lock:
                for ch in acquired:
                    self._active_owner[ch] = "autonomous"
            yield True
        finally:
            if acquired:
                with self._meta_lock:
                    for ch in acquired:
                        if self._active_owner.get(ch) == "autonomous":
                            self._active_owner[ch] = ""
                for ch in reversed(acquired):
                    self._locks[ch].release()

    @contextmanager
    def acquire_user(self, channel_scope: str, *, timeout_sec: float = 15.0) -> Iterator[bool]:
        """Acquire exclusive channel access for a user foreground action."""
        channels = self._normalize_channels(channel_scope)
        if not channels:
            yield True
            return

        self.request_user_yield(channel_scope)
        acquired: list[str] = []
        try:
            for ch in channels:
                if not self._locks[ch].acquire(timeout=max(0.1, float(timeout_sec))):
                    for prev in reversed(acquired):
                        self._locks[prev].release()
                    acquired.clear()
                    yield False
                    return
                acquired.append(ch)
            with self._meta_lock:
                for ch in acquired:
                    self._active_owner[ch] = "user"
            yield True
        finally:
            if acquired:
                with self._meta_lock:
                    for ch in acquired:
                        if self._active_owner.get(ch) == "user":
                            self._active_owner[ch] = ""
                for ch in reversed(acquired):
                    self._locks[ch].release()
            self.clear_user_yield(channel_scope)




def run_with_user_session[T](
    coordinator: ChannelSessionCoordinator | None,
    channel_scope: str | None,
    operation: Callable[[], T],
    *,
    timeout_sec: float = 15.0,
) -> T:
    """Execute ``operation`` under a user-priority channel lock when configured."""
    scope = str(channel_scope or "").strip().lower()
    if coordinator is None or not scope:
        return operation()
    with coordinator.acquire_user(scope, timeout_sec=timeout_sec):
        return operation()


__all__ = ["ChannelSessionCoordinator", "run_with_user_session"]

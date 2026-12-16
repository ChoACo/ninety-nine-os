"""Transport contracts, exclusive session mutexes, and forensic bundle primitives (Layer 2).

Defines the unified protocol shared by ``WebCDPTransport`` (Tier-1: Bunjang, Fruits, Band)
and ``MobileADBTransport`` (Tier-2: Karrot, Charan, Joongna), enforcing:
1. Per-profile / per-device exclusive session mutexes (``acquire_session``) so ``publish``
   and ``sync_sold`` can never collide on the same Chrome profile or Android device.
2. Fail-closed forensic snapshot capture (``capture_forensics``) on submission/verification
   anomalies without crashing when the underlying socket or device is degraded.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from nnos.domain.entities import kst_now_iso

_SANITIZE_PATTERN = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_forensic_label(raw: str) -> str:
    """Normalize an arbitrary diagnostic label into a filesystem-safe slug."""
    cleaned = _SANITIZE_PATTERN.sub("_", raw.strip()).strip("._-")
    return cleaned[:80] if cleaned else "forensic"


class TransportKind(StrEnum):
    """Supported physical/automation transport mechanisms."""

    WEB_CDP = "WEB_CDP"
    MOBILE_ADB = "MOBILE_ADB"
    REST_API = "REST_API"


class TransportError(RuntimeError):
    """Base error for transport connection, command, or lifecycle failures."""


class TransportBusyError(TransportError):
    """Raised when an exclusive transport session mutex cannot be acquired."""

    def __init__(self, *, resource_key: str, active_purpose: str, requested_purpose: str) -> None:
        self.resource_key = resource_key
        self.active_purpose = active_purpose
        self.requested_purpose = requested_purpose
        super().__init__(
            f"Transport resource '{resource_key}' is busy with '{active_purpose}'; "
            f"cannot start concurrent '{requested_purpose}'"
        )


class TransportConnectionError(TransportError):
    """Raised when a dedicated Chrome CDP endpoint or ADB device fails verification."""


@dataclass(frozen=True, slots=True)
class TransportHealth:
    """Point-in-time connectivity and target readiness report for a transport."""

    kind: TransportKind
    transport_id: str
    connected: bool
    target_ready: bool
    endpoint: str | None = None
    detail: str = ""
    checked_at: str = field(default_factory=kst_now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SessionLease:
    """Metadata token yielded while holding an exclusive transport session mutex."""

    transport_id: str
    resource_key: str
    kind: TransportKind
    purpose: str
    acquired_at: str = field(default_factory=kst_now_iso)


@dataclass(frozen=True, slots=True)
class ForensicBundle:
    """Immutable index of diagnostic artifacts captured upon channel/transport failure."""

    transport_id: str
    kind: TransportKind
    label: str
    bundle_dir: Path
    captured_at: str
    artifacts: dict[str, Path] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


class SessionMutexCoordinator:
    """Process-wide per-resource exclusive lock table preventing profile/device collisions."""

    def __init__(self) -> None:
        self._table_lock = threading.Lock()
        self._locks: dict[str, threading.Lock] = {}
        self._owners: dict[str, str] = {}

    def _get_lock(self, resource_key: str) -> threading.Lock:
        with self._table_lock:
            lock = self._locks.get(resource_key)
            if lock is None:
                lock = threading.Lock()
                self._locks[resource_key] = lock
            return lock

    def active_purpose(self, resource_key: str) -> str | None:
        """Return the purpose string of the active holder for ``resource_key``, if locked."""
        with self._table_lock:
            return self._owners.get(resource_key)

    @contextmanager
    def acquire(
        self,
        *,
        transport_id: str,
        resource_key: str,
        kind: TransportKind,
        purpose: str = "session",
        timeout_sec: float | None = None,
        blocking: bool = True,
    ) -> Iterator[SessionLease]:
        """Acquire exclusive access to ``resource_key`` or raise ``TransportBusyError``."""
        normalized_purpose = purpose.strip() or "session"
        if timeout_sec is not None and timeout_sec < 0:
            raise ValueError(f"timeout_sec must be >= 0, got {timeout_sec}")

        lock = self._get_lock(resource_key)
        if not blocking:
            acquired = lock.acquire(blocking=False)
        elif timeout_sec is None:
            acquired = lock.acquire(blocking=True)
        else:
            acquired = lock.acquire(blocking=True, timeout=float(timeout_sec))

        if not acquired:
            holder = self.active_purpose(resource_key) or "unknown"
            raise TransportBusyError(
                resource_key=resource_key,
                active_purpose=holder,
                requested_purpose=normalized_purpose,
            )

        with self._table_lock:
            self._owners[resource_key] = normalized_purpose
        try:
            yield SessionLease(
                transport_id=transport_id,
                resource_key=resource_key,
                kind=kind,
                purpose=normalized_purpose,
            )
        finally:
            with self._table_lock:
                self._owners.pop(resource_key, None)
            lock.release()


GLOBAL_SESSION_MUTEX_COORDINATOR = SessionMutexCoordinator()


@runtime_checkable
class Transport(Protocol):
    """Sleep-resilient marketplace transport contract (WebCDP or MobileADB)."""

    @property
    def kind(self) -> TransportKind:
        """Return ``WEB_CDP`` or ``MOBILE_ADB``."""
        ...

    @property
    def transport_id(self) -> str:
        """Unique identifier for this transport instance."""
        ...

    def check_transport(self) -> TransportHealth:
        """Inspect connectivity and target readiness without mutating marketplace state."""
        ...

    def acquire_session(
        self,
        purpose: str = "session",
        *,
        timeout_sec: float | None = None,
        blocking: bool = True,
    ) -> AbstractContextManager[SessionLease]:
        """Acquire the exclusive per-profile/per-device mutex for ``publish`` or ``sync_sold``."""
        ...

    def heal_after_sleep(self) -> TransportHealth:
        """Discard stale handles after OS suspend/resume and re-establish a verified session."""
        ...

    def capture_forensics(self, label: str) -> ForensicBundle:
        """Capture DOM/UI hierarchy and diagnostic metadata into an isolated forensic bundle."""
        ...

    def close(self) -> None:
        """Cleanly release owned transport resources and wait for OS lock cleanup."""
        ...

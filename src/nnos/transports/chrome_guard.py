"""Shared global Chrome concurrency lock, lightweight flags, and resource blocking."""

from __future__ import annotations

import logging
import math
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

_GLOBAL_CHROME_LOCK = threading.RLock()

DEFAULT_BAND_CHROME_IDLE_SEC = 30.0
_LIGHTWEIGHT_BASE_FLAGS: tuple[str, ...] = (
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-dev-shm-usage",
    "--renderer-process-limit=2",
    "--window-size=1440,1000",
)
LIGHTWEIGHT_AUTOMATION_FLAGS: tuple[str, ...] = _LIGHTWEIGHT_BASE_FLAGS
_HEADLESS_FLAG = "--headless=new"
_TRUTHY_HEADLESS_VALUES = frozenset({"1", "true", "yes", "on"})


def is_band_chrome_headless_enabled() -> bool:
    """Return whether automation Chrome uses ``--headless=new`` (default: off for stability)."""
    raw = os.environ.get("BAND_CHROME_HEADLESS", "0").strip().lower()
    return raw in _TRUTHY_HEADLESS_VALUES


def automation_chrome_flags(*, headless: bool | None = None) -> tuple[str, ...]:
    """Return lightweight automation Chrome flags with optional headless mode.

    Manual-login GUI launches must not use this helper; the env switch
    ``BAND_CHROME_HEADLESS=0`` keeps automation lightweight while restoring a
    visible window if BAND challenges headless sessions.
    """
    use_headless = (
        is_band_chrome_headless_enabled() if headless is None else bool(headless)
    )
    if use_headless:
        return (_HEADLESS_FLAG, *LIGHTWEIGHT_AUTOMATION_FLAGS)
    return LIGHTWEIGHT_AUTOMATION_FLAGS


def get_band_chrome_idle_sec() -> float:
    """Return idle seconds before auto-closing background Chrome (default: 30s)."""
    raw = os.environ.get("BAND_CHROME_IDLE_SEC")
    if raw is None or not raw.strip():
        return DEFAULT_BAND_CHROME_IDLE_SEC
    try:
        value = float(raw.strip())
    except ValueError:
        return DEFAULT_BAND_CHROME_IDLE_SEC
    if not math.isfinite(value) or value < 0:
        return DEFAULT_BAND_CHROME_IDLE_SEC
    return value


BLOCKED_SCAN_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "media", "font"})


@contextmanager
def acquire_global_chrome_lock() -> Iterator[None]:
    """Serialize dedicated Chrome execution across all stores and accounts (1 instance max)."""
    with _GLOBAL_CHROME_LOCK:
        yield


@contextmanager
def acquire_priority_chrome_lock(*, timeout_sec: float = 8.0) -> Iterator[bool]:
    """Acquire global Chrome lock with bounded wait; bypass on timeout for 21:00 closing.

    Damine account 1 runs in its own isolated Chrome user-data-dir & debug port, so
    21:00:00 comment closing must NEVER miss exact-second firing behind another store's
    background sync job.
    """
    acquired = _GLOBAL_CHROME_LOCK.acquire(timeout=max(0.1, float(timeout_sec)))
    if not acquired:
        logger.warning(
            "[damine-priority-lock] _GLOBAL_CHROME_LOCK held >%.1fs; bypassing for "
            "isolated Damine 21:00/22:00 closing session.",
            timeout_sec,
        )
    try:
        yield acquired
    finally:
        if acquired:
            _GLOBAL_CHROME_LOCK.release()


def block_heavy_resources(target: Any) -> None:
    """Block image/media/font network requests on a Playwright Page or BrowserContext."""
    route_fn = getattr(target, "route", None)
    if not callable(route_fn):
        return
    if getattr(target, "_nnos_heavy_resources_blocked", False):
        return

    def _handle_route(route: Any) -> None:
        try:
            req = route.request
            if getattr(req, "resource_type", "") in BLOCKED_SCAN_RESOURCE_TYPES:
                route.abort()
                return
        except Exception as exc:
            logger.debug("Resource route inspect ignored: %s", exc)
        try:
            route.continue_()
        except Exception as exc:
            logger.debug("Resource route continue ignored: %s", exc)

    try:
        route_fn("**/*", _handle_route)
        target._nnos_heavy_resources_blocked = True
    except Exception as exc:
        logger.debug("Failed to attach resource blocker: %s", exc)


def unblock_heavy_resources(target: Any) -> None:
    """Detach resource-blocking routes before closing a page/context."""
    if target is None:
        return
    unroute_all = getattr(target, "unroute_all", None)
    if callable(unroute_all):
        try:
            unroute_all(behavior="ignoreErrors")
        except Exception as exc:
            logger.debug("Failed to unroute heavy resources: %s", exc)
    if hasattr(target, "_nnos_heavy_resources_blocked"):
        try:
            target._nnos_heavy_resources_blocked = False
        except Exception:
            pass

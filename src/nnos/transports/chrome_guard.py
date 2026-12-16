"""Shared global Chrome concurrency lock, lightweight flags, and resource blocking."""

from __future__ import annotations

import logging
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

logger = logging.getLogger(__name__)

_GLOBAL_CHROME_LOCK = threading.RLock()

LIGHTWEIGHT_AUTOMATION_FLAGS: tuple[str, ...] = (
    "--headless=new",
    "--disable-gpu",
    "--disable-extensions",
    "--disable-background-networking",
    "--disable-dev-shm-usage",
    "--blink-settings=imagesEnabled=false",
    "--window-size=1440,1000",
)

BLOCKED_SCAN_RESOURCE_TYPES: frozenset[str] = frozenset({"image", "media", "font"})


@contextmanager
def acquire_global_chrome_lock() -> Iterator[None]:
    """Serialize dedicated Chrome execution across all stores and accounts (1 instance max)."""
    with _GLOBAL_CHROME_LOCK:
        yield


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

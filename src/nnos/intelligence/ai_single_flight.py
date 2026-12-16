"""Thread-safe Single-Flight request coalescing and SHA-256 disk cache for AI calls (PR-196).

Ported from ninety-nine-seller-mvp's ``SingleFlightRequestRegistry`` and content-addressed
SHA-256 cache pattern so concurrent or repeated Gemini/OpenRouter calls for identical
image hashes never burn duplicate tokens.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass
class _InFlightCall:
    event: threading.Event
    value: Any = None
    error: BaseException | None = None


class SingleFlightRegistry:
    """Coalesce concurrent calls sharing the same content-addressed cache key."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: dict[str, _InFlightCall] = {}
        self.total_runs: int = 0
        self.total_joins: int = 0

    @property
    def active_request_count(self) -> int:
        with self._lock:
            return len(self._in_flight)

    def run(
        self,
        key: str,
        operation: Callable[[], Any],
        *,
        on_join: Callable[[], None] | None = None,
    ) -> Any:
        norm_key = str(key or "").strip()
        if not norm_key:
            return operation()

        is_leader = False
        with self._lock:
            existing = self._in_flight.get(norm_key)
            if existing is not None:
                self.total_joins += 1
                flight = existing
            else:
                self.total_runs += 1
                flight = _InFlightCall(event=threading.Event())
                self._in_flight[norm_key] = flight
                is_leader = True

        if not is_leader:
            if callable(on_join):
                try:
                    on_join()
                except Exception:
                    pass
            flight.event.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value

        try:
            flight.value = operation()
            return flight.value
        except BaseException as exc:
            flight.error = exc
            raise
        finally:
            with self._lock:
                if self._in_flight.get(norm_key) is flight:
                    self._in_flight.pop(norm_key, None)
            flight.event.set()


class ContentAddressedAiDiskCache:
    """SHA-256 content-addressed JSON disk cache with atomic writes and TTL/size pruning."""

    def __init__(
        self,
        cache_dir: Path,
        *,
        ttl_seconds: float = 30 * 24 * 3600.0,
        max_entries: int = 2000,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.ttl_seconds = max(60.0, float(ttl_seconds))
        self.max_entries = max(50, int(max_entries))
        self._lock = threading.Lock()

    @staticmethod
    def build_key(
        model_name: str,
        image_sha256_list: list[str] | tuple[str, ...],
        extra_context: dict[str, Any] | None = None,
    ) -> str:
        canonical = json.dumps(
            {
                "model": str(model_name or "").strip(),
                "images": [str(h or "").strip().lower() for h in image_sha256_list],
                "context": extra_context or {},
            },
            sort_keys=True,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def _entry_path(self, key: str) -> Path:
        digest = hashlib.sha256(str(key).encode("utf-8")).hexdigest()
        return self.cache_dir / digest[:2] / f"{digest}.json"

    def get(self, key: str) -> dict[str, Any] | None:
        if not key:
            return None
        path = self._entry_path(key)
        if not path.is_file():
            return None
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(raw, dict):
            return None
        saved_at = float(raw.get("saved_at") or 0.0)
        if saved_at > 0 and (time.time() - saved_at) > self.ttl_seconds:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        payload = raw.get("payload")
        return dict(payload) if isinstance(payload, dict) else None

    def put(
        self,
        key: str,
        payload: dict[str, Any],
        *,
        model_name: str = "",
    ) -> Path | None:
        if not key or not isinstance(payload, dict):
            return None
        path = self._entry_path(key)
        with self._lock:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                record = {
                    "key": str(key),
                    "model_name": str(model_name or ""),
                    "saved_at": time.time(),
                    "payload": payload,
                }
                encoded = json.dumps(record, ensure_ascii=False).encode("utf-8")
                fd, tmp_name = tempfile.mkstemp(
                    prefix=".aicache_", suffix=".tmp", dir=str(path.parent)
                )
                try:
                    os.write(fd, encoded)
                    os.close(fd)
                    os.replace(tmp_name, path)
                except Exception:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
                self._prune_if_needed()
                return path
            except OSError as exc:
                logger.debug("AI disk cache write skipped: %s", exc)
                return None

    def _prune_if_needed(self) -> None:
        try:
            files = [p for p in self.cache_dir.rglob("*.json") if p.is_file()]
        except OSError:
            return
        if len(files) <= self.max_entries:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        excess = len(files) - self.max_entries
        for stale in files[:excess]:
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass


AI_VISION_SINGLE_FLIGHT = SingleFlightRegistry()

__all__ = [
    "AI_VISION_SINGLE_FLIGHT",
    "ContentAddressedAiDiskCache",
    "SingleFlightRegistry",
]

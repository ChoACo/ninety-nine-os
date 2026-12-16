"""Persistent notification history store (Phase D spec: missed sales, backup, alerts)."""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

KST = timezone(timedelta(hours=9))


class NotificationStore:
    """Thread-safe JSON-backed alert history with read tracking (max 200 items)."""

    def __init__(self, storage_path: Path, *, max_items: int = 200) -> None:
        self._path = storage_path
        self._max_items = max(20, max_items)
        self._lock = threading.Lock()
        self._items: list[dict[str, Any]] = []
        self._load()

    def _load(self) -> None:
        if not self._path.is_file():
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                self._items = [x for x in raw if isinstance(x, dict)][-self._max_items :]
        except Exception:
            self._items = []

    def _save_unlocked(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(self._items[-self._max_items :], ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self._path)

    def record(
        self,
        *,
        level: str,
        category: str,
        title: str,
        message: str,
        store_id: str = "system",
    ) -> dict[str, Any]:
        item = {
            "id": uuid.uuid4().hex[:12],
            "level": level.lower(),
            "category": category,
            "store_id": store_id,
            "title": title,
            "message": message,
            "read": False,
            "created_at": datetime.now(KST).isoformat(timespec="seconds"),
        }
        with self._lock:
            self._items.append(item)
            if len(self._items) > self._max_items:
                self._items = self._items[-self._max_items :]
            self._save_unlocked()
        return item

    def list_items(self, *, limit: int = 50, unread_only: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            src = list(reversed(self._items))
        if unread_only:
            src = [x for x in src if not x.get("read")]
        return src[: max(1, min(limit, self._max_items))]

    def unread_count(self) -> int:
        with self._lock:
            return sum(1 for x in self._items if not x.get("read"))

    def mark_read(self, notification_ids: list[str] | None = None) -> int:
        targets = set(notification_ids) if notification_ids else None
        changed = 0
        with self._lock:
            for item in self._items:
                if item.get("read"):
                    continue
                if targets is None or item.get("id") in targets:
                    item["read"] = True
                    changed += 1
            if changed:
                self._save_unlocked()
        return changed

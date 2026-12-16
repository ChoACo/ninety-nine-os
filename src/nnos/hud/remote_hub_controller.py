"""Thread-safe Qt controller for Main PC <-> 24/7 Laptop Hub synchronization (PR-110)."""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Any

from PyQt6.QtCore import QObject, pyqtSignal

from nnos.hub.sync_client import (
    RemoteCdpCommandDelegate,
    RemoteHubClient,
    WorkstationSyncCoordinator,
)

logger = logging.getLogger(__name__)


class RemoteHubController(QObject):
    """Encapsulates remote hub coordinator lifecycle and thread-safe Qt signals."""

    status_changed = pyqtSignal(bool, str)
    store_refresh_requested = pyqtSignal(str)

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._coordinator: WorkstationSyncCoordinator | None = None
        self._runtimes: dict[str, Any] = {}

    @property
    def coordinator(self) -> WorkstationSyncCoordinator | None:
        return self._coordinator

    @property
    def is_active(self) -> bool:
        return self._coordinator is not None

    def register_runtime(self, store_id: str, runtime: Any) -> None:
        self._runtimes[store_id] = runtime
        if self._coordinator is not None and getattr(runtime, "db", None) is not None:
            self._coordinator.register_store(store_id, runtime.db)
            RemoteCdpCommandDelegate.attach(
                runtime, self._coordinator.client, store_id, coordinator=self._coordinator
            )

    def configure(
        self,
        *,
        enabled: bool,
        base_url: str,
        api_token: str,
        state_path: Path | None = None,
    ) -> None:
        self.stop()
        if not enabled:
            self.status_changed.emit(False, "사용 안 함")
            return
        cleaned_url = str(base_url or "").strip()
        if not cleaned_url:
            self.status_changed.emit(False, "주소 미설정")
            return
        client = RemoteHubClient(cleaned_url, api_token=str(api_token or "").strip())
        coord = WorkstationSyncCoordinator(
            client,
            on_remote_change=self._handle_remote_event,
            on_status_change=self.status_changed.emit,
            state_path=state_path,
        )
        for sid, rt in self._runtimes.items():
            db = getattr(rt, "db", None)
            if db is not None:
                coord.register_store(sid, db)
            RemoteCdpCommandDelegate.attach(rt, client, sid, coordinator=coord)
        self._coordinator = coord
        coord.start()

    def trigger_sync_now(self) -> None:
        coord = self._coordinator
        if coord is None:
            return

        def _worker() -> None:
            try:
                coord.sync_all_once()
            except Exception as exc:
                logger.warning("Manual remote hub sync failed: %s", exc)
                self.status_changed.emit(False, f"동기화 오류 ({type(exc).__name__})")

        threading.Thread(target=_worker, name="nnos-manual-hub-sync", daemon=True).start()

    def stop(self) -> None:
        if self._coordinator is not None:
            try:
                self._coordinator.stop()
            except Exception as exc:
                logger.debug("RemoteHubController stop error: %s", exc)
            self._coordinator = None
        for rt in self._runtimes.values():
            RemoteCdpCommandDelegate.detach(rt)

    def _handle_remote_event(self, store_id: str, _event: dict[str, Any]) -> None:
        if store_id:
            self.store_refresh_requested.emit(str(store_id))


__all__ = ["RemoteHubController"]

"""Zero-Qt bidirectional real-time sync client & SSE bridge for Main PC <-> Laptop Hub (PR-94)."""

from __future__ import annotations

import base64
import json
import logging
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from nnos.ledger.hub_sync_repo import apply_sync_delta

logger = logging.getLogger(__name__)

_SYNC_TRIGGER_EVENTS = frozenset(
    {
        "ledger_changed",
        "sale_confirmed",
        "band_scan_finished",
        "band_rotation_finished",
        "pickup_updated",
        "sku_synced",
        "media_synced",
        "exception_resolved",
    }
)


class RemoteHubSyncClient:
    """HTTPS/HTTP client used by the Main PC workstation to push/pull state with the 24/7 Hub."""

    def __init__(
        self,
        hub_url: str,
        api_token: str = "",
        *,
        timeout_sec: float = 15.0,
    ) -> None:
        self.hub_url = str(hub_url or "").strip().rstrip("/")
        if not self.hub_url:
            raise ValueError("hub_url is required")
        self.api_token = str(api_token or "").strip()
        self.timeout_sec = max(1.0, float(timeout_sec))

    def _headers(self, *, json_body: bool = True) -> dict[str, str]:
        headers: dict[str, str] = {}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.api_token:
            headers["Authorization"] = f"Bearer {self.api_token}"
        return headers

    def _request_json(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.hub_url}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = Request(
            url,
            data=data,
            headers=self._headers(json_body=body is not None),
            method=method,
        )
        with urlopen(req, timeout=self.timeout_sec) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"data": parsed}

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/health")

    def push_sku(self, store_id: str, sku_payload: dict[str, Any]) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/sku-upsert",
            body=sku_payload,
        )

    def push_media_file(
        self,
        store_id: str,
        *,
        sku_id: str,
        file_path: Path | str,
        sort_order: int = 0,
        shot_type: str = "FRONT",
        media_role: str = "STUDIO_SHADOW",
        is_primary: bool = True,
        media_id: str = "",
    ) -> dict[str, Any]:
        path = Path(file_path)
        raw_bytes = path.read_bytes()
        enc_store = quote(store_id, safe="")
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/media-upload",
            body={
                "sku_id": sku_id,
                "filename": path.name,
                "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
                "sort_order": int(sort_order),
                "shot_type": shot_type,
                "media_role": media_role,
                "is_primary": bool(is_primary),
                "media_id": media_id,
            },
        )

    def pull_delta(
        self,
        store_id: str,
        *,
        since: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        qs = urlencode({"since": since, "limit": int(limit)})
        return self._request_json("GET", f"/api/stores/{enc_store}/sync/delta?{qs}")

    def pull_and_apply_delta(
        self,
        store_id: str,
        db: Any,
        *,
        since: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        delta = self.pull_delta(store_id, since=since, limit=limit)
        applied = apply_sync_delta(db, delta)
        return {
            "store_id": store_id,
            "server_time": delta.get("server_time", ""),
            "applied": applied,
        }


class RemoteHubSseBridge:
    """Subscribes to the 24/7 Laptop Hub SSE stream and applies remote changes immediately."""

    def __init__(
        self,
        client: RemoteHubSyncClient,
        *,
        store_dbs: dict[str, Any],
        on_event: Callable[[str, str, dict[str, Any]], None] | None = None,
        reconnect_delay_sec: float = 3.0,
    ) -> None:
        self._client = client
        self._store_dbs = dict(store_dbs)
        self._on_event = on_event
        self._reconnect_delay_sec = max(0.5, float(reconnect_delay_sec))
        self._cursors: dict[str, str] = {sid: "" for sid in self._store_dbs}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="nnos-remote-hub-sse",
            daemon=True,
        )
        self._thread.start()

    def stop(self, *, timeout_sec: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_sec)
        self._thread = None

    def sync_once(self, store_id: str) -> dict[str, Any] | None:
        db = self._store_dbs.get(store_id)
        if db is None:
            return None
        res = self._client.pull_and_apply_delta(
            store_id,
            db,
            since=self._cursors.get(store_id, ""),
        )
        server_time = str(res.get("server_time") or "")
        if server_time:
            self._cursors[store_id] = server_time
        return res

    def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                self._consume_sse_stream()
            except Exception as exc:
                logger.debug("Remote Hub SSE stream disconnected: %s", exc)
            if not self._stop.is_set():
                self._stop.wait(self._reconnect_delay_sec)

    def _consume_sse_stream(self) -> None:
        url = f"{self._client.hub_url}/api/events"
        if self._client.api_token:
            url += f"?token={quote(self._client.api_token, safe='')}"
        req = Request(url, headers={"Accept": "text/event-stream"})
        with urlopen(req, timeout=30.0) as resp:
            event_type = ""
            data_lines: list[str] = []
            for raw_line in resp:
                if self._stop.is_set():
                    break
                line = raw_line.decode("utf-8", errors="ignore").rstrip("\r\n")
                if not line:
                    if event_type and data_lines:
                        self._dispatch_frame(event_type, "\n".join(data_lines))
                    event_type = ""
                    data_lines = []
                    continue
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    event_type = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].strip())

    def _dispatch_frame(self, event_type: str, raw_data: str) -> None:
        try:
            parsed = json.loads(raw_data)
        except ValueError:
            return
        if not isinstance(parsed, dict):
            return
        store_id = str(parsed.get("store_id") or "").strip()
        if event_type in _SYNC_TRIGGER_EVENTS and store_id in self._store_dbs:
            try:
                self.sync_once(store_id)
            except Exception as exc:
                logger.debug("Delta sync failed for store=%s: %s", store_id, exc)
        if callable(self._on_event):
            try:
                self._on_event(event_type, store_id, parsed)
            except Exception:
                pass


__all__ = [
    "RemoteHubSseBridge",
    "RemoteHubSyncClient",
]

"""Zero-Qt bidirectional real-time sync client & SSE bridge for Main PC <-> Laptop Hub (PR-94)."""

from __future__ import annotations

import base64
import json
import logging
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from nnos.domain.entities import kst_now
from nnos.ledger.hub_sync_repo import apply_sync_delta, read_local_outbound_changes

logger = logging.getLogger(__name__)

_HUB_CLIENT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "NinetyNineOS/2.5 Chrome/131.0.0.0 Safari/537.36"
)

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
        headers: dict[str, str] = {
            "User-Agent": _HUB_CLIENT_UA,
            "X-NNOS-Client": "desktop-os",
            "Accept": "application/json",
        }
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
        *,
        timeout_sec: float | None = None,
    ) -> dict[str, Any]:
        url = f"{self.hub_url}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        req = Request(
            url,
            data=data,
            headers=self._headers(json_body=body is not None),
            method=method,
        )
        effective_timeout = (
            max(1.0, float(timeout_sec)) if timeout_sec is not None else self.timeout_sec
        )
        with urlopen(req, timeout=effective_timeout) as resp:
            raw = resp.read().decode("utf-8")
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"data": parsed}

    def health(self) -> dict[str, Any]:
        return self._request_json("GET", "/health")

    def list_stores(self) -> list[str]:
        res = self._request_json("GET", "/api/stores")
        stores = res.get("stores")
        return [str(s) for s in stores] if isinstance(stores, list) else []

    def rotate_remote_token(self, new_token: str = "") -> dict[str, Any]:
        """Rotate the 24/7 Hub Bearer token remotely and adopt it immediately."""
        body: dict[str, Any] = {}
        cleaned = str(new_token or "").strip()
        if cleaned:
            body["new_token"] = cleaned
        res = self._request_json("POST", "/api/hub/token/rotate", body=body)
        rotated = str(res.get("token") or "").strip()
        if rotated:
            self.api_token = rotated
        return res

    def trigger_remote_self_update(self, *, force_restart: bool = False) -> dict[str, Any]:
        """Instruct the 24/7 Laptop Hub to git pull and restart cleanly."""
        return self._request_json(
            "POST",
            "/api/hub/self-update",
            body={"force_restart": bool(force_restart)},
            timeout_sec=max(self.timeout_sec, 60.0),
        )

    def push_sku(self, store_id: str, sku_payload: dict[str, Any]) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/sku-upsert",
            body=sku_payload,
        )

    def push_band_posts(
        self, store_id: str, band_posts: list[dict[str, Any]]
    ) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/band-posts",
            body={"band_posts": band_posts},
        )

    def check_missing_media(self, store_id: str, filenames: list[str]) -> list[str]:
        """Ask the 24/7 Hub which filenames are missing from its store media_vault."""
        if not filenames:
            return []
        enc_store = quote(store_id, safe="")
        res = self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/media-check",
            body={"filenames": list(filenames)},
        )
        missing = res.get("missing")
        return [str(x) for x in missing] if isinstance(missing, list) else []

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
        target_folder: str = "",
    ) -> dict[str, Any]:
        path = Path(file_path)
        raw_bytes = path.read_bytes()
        enc_store = quote(store_id, safe="")
        body: dict[str, Any] = {
            "sku_id": sku_id,
            "filename": path.name,
            "content_b64": base64.b64encode(raw_bytes).decode("ascii"),
            "sort_order": int(sort_order),
            "shot_type": shot_type,
            "media_role": media_role,
            "is_primary": bool(is_primary),
            "media_id": media_id,
        }
        if target_folder:
            body["target_folder"] = str(target_folder)
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/sync/media-upload",
            body=body,
        )

    def start_band_scan(
        self, store_id: str, *, mode: str = "incremental", days: int = 3
    ) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/band/scan/start",
            body={"mode": str(mode or "incremental"), "days": int(days)},
        )

    def get_band_overview(self, store_id: str, *, limit: int = 1) -> dict[str, Any]:
        return self._request(
            "GET",
            f"/api/stores/{quote(store_id, safe='')}/band/overview?limit={int(limit)}",
        )

    def set_band_comment_permission(
        self, store_id: str, target_label: str
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/stores/{quote(store_id, safe='')}/band/permission",
            {"target_label": str(target_label or "").strip()},
            timeout=120.0,
        )

    def post_band_winner_mentions(
        self, store_id: str, rows: list[dict[str, Any]]
    ) -> dict[str, Any]:
        return self._request(
            "POST",
            f"/api/stores/{quote(store_id, safe='')}/band/winner-mention/batch",
            {"rows": list(rows)},
            timeout=300.0,
        )

    def get_band_scan_status(self, store_id: str) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json("GET", f"/api/stores/{enc_store}/band/scan/status")

    def start_rotation_publish(
        self,
        store_id: str,
        *,
        sku_ids: list[str],
        schedule_date: str = "",
        start_time: str = "10:00",
        interval_minutes: int = 10,
        start_price_krw: int | None = None,
        account_mode: str = "both",
    ) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        body: dict[str, Any] = {
            "sku_ids": list(sku_ids),
            "schedule_date": str(schedule_date or ""),
            "start_time": str(start_time or "10:00"),
            "interval_minutes": int(interval_minutes),
            "account_mode": str(account_mode or "both"),
        }
        if start_price_krw is not None:
            body["start_price_krw"] = int(start_price_krw)
        return self._request_json(
            "POST",
            f"/api/stores/{enc_store}/rotation/publish/start",
            body=body,
        )

    def start_bunjang_publish(
        self,
        store_id: str,
        sku_ids: list[str],
        *,
        mode: str = "instant",
        batch_size: int = 50,
        submit: bool = True,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/stores/{quote(store_id, safe='')}/bunjang/publish",
            body={
                "sku_ids": list(sku_ids),
                "mode": mode,
                "batch_size": int(batch_size or 50),
                "submit": bool(submit),
            },
            timeout_sec=30.0,
        )

    def get_bunjang_publish_status(self, store_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/stores/{quote(store_id, safe='')}/bunjang/publish/status",
            timeout_sec=15.0,
        )

    def start_bunjang_sync(
        self,
        store_id: str,
        *,
        mode: str = "full",
        days: int = 30,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/stores/{quote(store_id, safe='')}/bunjang/sync/start",
            body={"mode": str(mode or "full"), "days": int(days or 30)},
            timeout_sec=30.0,
        )

    def get_bunjang_sync_status(self, store_id: str) -> dict[str, Any]:
        return self._request_json(
            "GET",
            f"/api/stores/{quote(store_id, safe='')}/bunjang/sync/status",
            timeout_sec=15.0,
        )

    def run_bunjang_action(
        self,
        store_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._request_json(
            "POST",
            f"/api/stores/{quote(store_id, safe='')}/bunjang/action",
            body={"action": str(action), "payload": dict(payload or {})},
            timeout_sec=180.0,
        )

    def get_rotation_publish_status(self, store_id: str) -> dict[str, Any]:
        enc_store = quote(store_id, safe="")
        return self._request_json("GET", f"/api/stores/{enc_store}/rotation/publish/status")

    def trigger_daily_backup(self) -> dict[str, Any]:
        return self._request_json("POST", "/api/hub/backup/run", body={})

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
        req = Request(
                        url,
                        headers={
                            "Accept": "text/event-stream",
                            "User-Agent": _HUB_CLIENT_UA,
                            "X-NNOS-Client": "desktop-os",
                        },
                    )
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
            except Exception as _exc:
                logger.debug("sync_client ignored error: %s", _exc)




class WorkstationSyncCoordinator:
    """Zero-Qt bidirectional real-time sync coordinator for Main PC <-> 24/7 Laptop Hub (PR-95).

    - Pull path: initial delta sync on connect + real-time SSE bridge (``RemoteHubSseBridge``).
    - Push path: lightweight periodic scanner that pushes locally edited SKUs and newly created
      media files to the 24/7 Hub without echoing remotely pulled updates back.
    """

    def __init__(
        self,
        client: RemoteHubSyncClient,
        *,
        store_dbs: dict[str, Any] | None = None,
        push_interval_sec: float = 2.5,
        state_path: Path | str | None = None,
        backfill_batch_size: int = 6,
        on_remote_change: Callable[[str, str, dict[str, Any]], None] | None = None,
        on_status_change: Callable[[bool, str], None] | None = None,
    ) -> None:
        self._client = client
        self._lock = threading.RLock()
        self._store_dbs: dict[str, Any] = dict(store_dbs or {})
        self._state_path: Path | None = Path(state_path) if state_path else None
        now_iso = kst_now().isoformat()
        self._push_cursors: dict[str, str] = {sid: now_iso for sid in self._store_dbs}
        self._pull_cursors: dict[str, str] = {sid: "" for sid in self._store_dbs}
        self._pulled_sku_stamps: dict[tuple[str, str], str] = {}
        self._pulled_band_stamps: dict[tuple[str, str], str] = {}
        self._pushed_media_ids: set[str] = set()
        self._backfill_queues: dict[str, list[tuple[str, Path]]] = {}
        self._backfill_scanned: set[str] = set()
        self._backfill_batch_size = max(1, int(backfill_batch_size))
        self._push_interval_sec = max(0.5, float(push_interval_sec))
        self._on_remote_change = on_remote_change
        self._on_status_change = on_status_change
        self._sse_bridge: RemoteHubSseBridge | None = None
        self._stop = threading.Event()
        self._push_thread: threading.Thread | None = None
        self._load_persisted_cursors()

    def _load_persisted_cursors(self) -> None:
        if self._state_path is None or not self._state_path.is_file():
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        saved_push = raw.get("push_cursors")
        if isinstance(saved_push, dict):
            for sid, ts in saved_push.items():
                if sid in self._push_cursors and isinstance(ts, str) and ts.strip():
                    self._push_cursors[sid] = ts.strip()
        saved_pull = raw.get("pull_cursors")
        if isinstance(saved_pull, dict):
            for sid, ts in saved_pull.items():
                if sid in self._pull_cursors and isinstance(ts, str) and ts.strip():
                    self._pull_cursors[sid] = ts.strip()

    def _save_persisted_cursors(self) -> None:
        if self._state_path is None:
            return
        with self._lock:
            payload = {
                "push_cursors": dict(self._push_cursors),
                "pull_cursors": dict(self._pull_cursors),
                "saved_at": kst_now().isoformat(),
            }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self._state_path)
        except OSError as _exc:
            logger.debug("sync_client ignored error: %s", _exc)

    @property
    def client(self) -> RemoteHubSyncClient:
        return self._client

    @property
    def is_running(self) -> bool:
        return self._push_thread is not None and self._push_thread.is_alive()

    def register_store(self, store_id: str, db: Any) -> None:
        with self._lock:
            self._store_dbs[store_id] = db
            self._push_cursors.setdefault(store_id, kst_now().isoformat())
            self._pull_cursors.setdefault(store_id, "")
            if self._sse_bridge is not None:
                self._sse_bridge._store_dbs[store_id] = db
                self._sse_bridge._cursors.setdefault(store_id, "")

    def update_token(self, new_token: str) -> None:
        cleaned = str(new_token or "").strip()
        if not cleaned:
            return
        self._client.api_token = cleaned
        if self._sse_bridge is not None:
            self._sse_bridge.stop()
            self._start_sse_bridge()

    def _emit_status(self, connected: bool, detail: str) -> None:
        if callable(self._on_status_change):
            try:
                self._on_status_change(connected, detail)
            except Exception as _exc:
                logger.debug("sync_client ignored error: %s", _exc)

    def _start_sse_bridge(self) -> None:
        with self._lock:
            dbs_copy = dict(self._store_dbs)
        bridge = RemoteHubSseBridge(
            self._client,
            store_dbs=dbs_copy,
            on_event=self._handle_sse_event,
        )
        self._sse_bridge = bridge
        bridge.start()

    def _handle_sse_event(self, event_type: str, store_id: str, payload: dict[str, Any]) -> None:
        if event_type in _SYNC_TRIGGER_EVENTS and store_id:
            try:
                self.pull_store_once(store_id)
            except Exception as exc:
                logger.debug("Coordinator pull failed (%s): %s", store_id, exc)
        if callable(self._on_remote_change):
            try:
                self._on_remote_change(store_id, event_type, payload)
            except Exception as _exc:
                logger.debug("sync_client ignored error: %s", _exc)

    def start(self, *, initial_pull: bool = True) -> None:
        if self.is_running:
            return
        self._stop.clear()
        self._start_sse_bridge()
        self._push_thread = threading.Thread(
            target=self._run_push_loop,
            kwargs={"initial_pull": initial_pull},
            name="nnos-workstation-sync",
            daemon=True,
        )
        self._push_thread.start()

    def stop(self, *, timeout_sec: float = 2.0) -> None:
        self._stop.set()
        if self._sse_bridge is not None:
            self._sse_bridge.stop(timeout_sec=timeout_sec)
            self._sse_bridge = None
        if self._push_thread is not None and self._push_thread.is_alive():
            self._push_thread.join(timeout=timeout_sec)
        self._push_thread = None

    def pull_store_once(self, store_id: str) -> dict[str, Any] | None:
        with self._lock:
            db = self._store_dbs.get(store_id)
            since = self._pull_cursors.get(store_id, "")
        if db is None:
            return None
        total_applied = {"skus": 0, "listings": 0, "pickup_marks": 0, "band_posts": 0}
        last_server_time = ""
        cur_since = since
        for _ in range(5):
            delta = self._client.pull_delta(store_id, since=cur_since)
            applied = apply_sync_delta(db, delta)
            for k in total_applied:
                total_applied[k] += int(applied.get(k) or 0)
            with self._lock:
                for sku in delta.get("skus") or ():
                    if isinstance(sku, dict) and sku.get("sku_id") and sku.get("updated_at"):
                        self._pulled_sku_stamps[(store_id, str(sku["sku_id"]))] = str(
                            sku["updated_at"]
                        )
                for bp in delta.get("band_posts") or ():
                    if isinstance(bp, dict) and bp.get("band_pid") and bp.get("updated_at"):
                        self._pulled_band_stamps[(store_id, str(bp["band_pid"]))] = str(
                            bp["updated_at"]
                        )
            last_server_time = str(delta.get("server_time") or "")
            next_cursor = str(delta.get("next_cursor") or last_server_time)
            has_more = bool(delta.get("has_more"))
            if next_cursor:
                with self._lock:
                    self._pull_cursors[store_id] = next_cursor
            if not has_more or not next_cursor or next_cursor == cur_since:
                break
            cur_since = next_cursor
        return {
            "store_id": store_id,
            "server_time": last_server_time,
            "applied": total_applied,
        }

    def push_store_once(self, store_id: str) -> dict[str, int]:
        with self._lock:
            db = self._store_dbs.get(store_id)
            since = self._push_cursors.get(store_id, "")
        if db is None:
            return {"skus": 0, "media": 0}

        changes = read_local_outbound_changes(db, since_iso=since)
        pushed_skus = 0
        pushed_media = 0
        max_ts = since

        for sku in changes.get("skus") or ():
            sku_id = str(sku.get("sku_id") or "")
            updated_at = str(sku.get("updated_at") or "")
            if updated_at > max_ts:
                max_ts = updated_at
            with self._lock:
                pulled_stamp = self._pulled_sku_stamps.get((store_id, sku_id))
            if pulled_stamp and pulled_stamp == updated_at:
                continue
            self._client.push_sku(store_id, sku)
            pushed_skus += 1

        for media in changes.get("media") or ():
            media_id = str(media.get("media_id") or "")
            created_at = str(media.get("created_at") or "")
            if created_at > max_ts:
                max_ts = created_at
            if media_id and media_id in self._pushed_media_ids:
                continue
            candidate_path = str(media.get("studio_path") or media.get("original_path") or "")
            file_path = Path(candidate_path) if candidate_path else None
            if file_path is None or not file_path.is_file():
                continue
            try:
                res = self._client.push_media_file(
                    store_id,
                    sku_id=str(media.get("sku_id") or ""),
                    file_path=file_path,
                    sort_order=int(media.get("sort_order") or 0),
                    shot_type=str(media.get("shot_type") or "FRONT"),
                    media_role=str(media.get("media_role") or "STUDIO_SHADOW"),
                    is_primary=bool(media.get("is_primary", True)),
                    media_id=media_id,
                )
                if media_id and not bool((res or {}).get("deferred_fk")):
                    self._pushed_media_ids.add(media_id)
                pushed_media += 1
            except Exception as exc:
                logger.warning(
                    "Outbound media upload skipped (non-fatal) for %s/%s: %s",
                    store_id,
                    media.get("sku_id"),
                    exc,
                )

        band_batch: list[dict[str, Any]] = []
        for bp in changes.get("band_posts") or ():
            band_pid = str(bp.get("band_pid") or "")
            updated_at = str(bp.get("updated_at") or "")
            if updated_at > max_ts:
                max_ts = updated_at
            with self._lock:
                pulled_bp = self._pulled_band_stamps.get((store_id, band_pid))
            if pulled_bp and pulled_bp == updated_at:
                continue
            band_batch.append(bp)
        pushed_band = 0
        if band_batch:
            self._client.push_band_posts(store_id, band_batch)
            pushed_band = len(band_batch)

        if max_ts and max_ts != since:
            with self._lock:
                self._push_cursors[store_id] = max_ts
            self._save_persisted_cursors()
        return {"skus": pushed_skus, "media": pushed_media, "band_posts": pushed_band}

    def _scan_store_missing_media(self, store_id: str) -> int:
        """Discover local sku_media files missing on the 24/7 Hub (newest SKUs first)."""
        with self._lock:
            db = self._store_dbs.get(store_id)
        if db is None:
            return 0
        rows: list[tuple[str, str]] = []
        try:
            with db.read_connection() as conn:
                for row in conn.execute(
                    "SELECT sku_id, original_path, studio_path FROM sku_media "
                    "ORDER BY created_at DESC;"
                ).fetchall():
                    sku_id = str(row["sku_id"] or "").strip()
                    for col in ("studio_path", "original_path"):
                        raw = str(row[col] or "").strip()
                        if raw:
                            rows.append((sku_id, raw))
                try:
                    for brow in conn.execute(
                        "SELECT band_pid, thumbnail_path, photo_urls_json "
                        "FROM band_ledger_posts ORDER BY posted_at DESC;"
                    ).fetchall():
                        bpid = str(brow["band_pid"] or "band").strip() or "band"
                        tpath = str(brow["thumbnail_path"] or "").strip()
                        if tpath and not tpath.lower().startswith(("http://", "https://")):
                            rows.append((f"band-{bpid}", tpath))
                        raw_json = str(brow["photo_urls_json"] or "").strip()
                        if raw_json.startswith("["):
                            try:
                                parsed_urls = json.loads(raw_json)
                            except Exception:
                                parsed_urls = []
                            if isinstance(parsed_urls, list):
                                for item in parsed_urls:
                                    sval = str(item or "").strip()
                                    if sval and not sval.lower().startswith(
                                        ("http://", "https://")
                                    ):
                                        rows.append((f"band-{bpid}", sval))
                except Exception as _exc:
                    logger.debug("sync_client ignored error: %s", _exc)
        except Exception as exc:
            logger.debug("Media backfill DB scan skipped for %s: %s", store_id, exc)
            return 0

        by_name: dict[str, tuple[str, Path]] = {}
        ordered_names: list[str] = []
        for sku_id, raw in rows:
            p = Path(raw)
            if not p.is_file():
                continue
            fname = p.name
            key = fname.lower()
            if key not in by_name:
                by_name[key] = (sku_id, p)
                ordered_names.append(fname)

        missing_items: list[tuple[str, Path]] = []
        for i in range(0, len(ordered_names), 1000):
            if self._stop.is_set():
                break
            chunk = ordered_names[i : i + 1000]
            missing_names = self._client.check_missing_media(store_id, chunk)
            for fname in missing_names:
                hit = by_name.get(fname.lower())
                if hit is not None:
                    missing_items.append(hit)

        with self._lock:
            self._backfill_queues[store_id] = missing_items
            self._backfill_scanned.add(store_id)
        return len(missing_items)

    def sync_skus_and_media_for_publish(
        self,
        store_id: str,
        sku_ids: Any,
    ) -> dict[str, int]:
        """Push target SKUs and their local photos to Server PC right before remote publish."""
        cleaned = [str(s).strip() for s in (sku_ids or ()) if str(s or "").strip()]
        if not cleaned:
            return {"skus": 0, "media": 0}
        with self._lock:
            db = self._store_dbs.get(store_id)
        if db is None:
            return {"skus": 0, "media": 0}
        pushed_skus = 0
        pushed_media = 0
        placeholders = ",".join("?" for _ in cleaned)
        with db.read_connection() as conn:
            sku_rows = conn.execute(
                f"SELECT * FROM skus WHERE sku_id IN ({placeholders});",
                cleaned,
            ).fetchall()
            media_rows = conn.execute(
                f"SELECT * FROM sku_media WHERE sku_id IN ({placeholders}) "
                "ORDER BY sort_order ASC;",
                cleaned,
            ).fetchall()
        for row in sku_rows:
            try:
                self._client.push_sku(store_id, dict(row))
                pushed_skus += 1
            except Exception as exc:
                logger.warning("Pre-publish SKU sync failed (%s): %s", row["sku_id"], exc)
        for mrow in media_rows:
            candidate_path = str(mrow["studio_path"] or mrow["original_path"] or "").strip()
            if not candidate_path:
                continue
            fpath = Path(candidate_path)
            if not fpath.is_file():
                continue
            try:
                self._client.push_media_file(
                    store_id,
                    sku_id=str(mrow["sku_id"] or ""),
                    file_path=fpath,
                    sort_order=int(mrow["sort_order"] or 0),
                    shot_type=str(mrow["shot_type"] or "FRONT"),
                    media_role=str(mrow["media_role"] or "STUDIO_SHADOW"),
                    is_primary=bool(mrow["is_primary"]),
                    media_id=str(mrow["media_id"] or ""),
                )
                pushed_media += 1
            except Exception as exc:
                logger.warning(
                    "Pre-publish media sync failed (%s): %s",
                    mrow["sku_id"],
                    exc,
                )
        return {"skus": pushed_skus, "media": pushed_media}

    def backfill_media_batch(
        self, store_id: str, *, max_files: int | None = None
    ) -> tuple[int, int]:
        """Upload up to ``max_files`` missing media_vault files; return (uploaded, remaining)."""
        with self._lock:
            scanned = store_id in self._backfill_scanned
        if not scanned:
            self._scan_store_missing_media(store_id)

        limit = max(1, int(max_files or self._backfill_batch_size))
        uploaded = 0
        while uploaded < limit and not self._stop.is_set():
            with self._lock:
                queue = self._backfill_queues.get(store_id)
                if not queue:
                    return uploaded, 0
                sku_id, file_path = queue.pop(0)
            if not file_path.is_file():
                continue
            try:
                self._client.push_media_file(
                    store_id,
                    sku_id=sku_id,
                    file_path=file_path,
                    target_folder="media_vault",
                )
                uploaded += 1
            except Exception as exc:
                logger.debug("Media backfill upload failed (%s): %s", file_path.name, exc)
                with self._lock:
                    self._backfill_queues.setdefault(store_id, []).append((sku_id, file_path))
                break
        with self._lock:
            remaining = len(self._backfill_queues.get(store_id) or ())
        return uploaded, remaining

    def sync_all_now(self) -> dict[str, dict[str, Any]]:
        """Run one immediate bidirectional Pull + Push pass for every registered store."""
        with self._lock:
            store_ids = tuple(self._store_dbs.keys())
        summary: dict[str, dict[str, Any]] = {}
        for sid in store_ids:
            pull_res = self.pull_store_once(sid) or {}
            push_res = self.push_store_once(sid)
            summary[sid] = {
                "pulled": pull_res.get("applied", {}),
                "pushed": push_res,
            }
        self._save_persisted_cursors()
        self._emit_status(True, "실시간 동기화 중")
        return summary

    def _run_push_loop(self, *, initial_pull: bool = True) -> None:
        if initial_pull and not self._stop.is_set():
            try:
                self._client.list_stores()
                self._emit_status(True, "실시간 동기화 중")
                self.sync_all_now()
            except Exception as exc:
                logger.debug("Initial workstation sync failed: %s", exc)
                self._emit_status(False, f"연결 대기 ({type(exc).__name__})")
        while not self._stop.is_set():
            with self._lock:
                store_ids = tuple(self._store_dbs.keys())
            had_error = False
            total_remaining = 0
            for sid in store_ids:
                if self._stop.is_set():
                    break
                try:
                    self.push_store_once(sid)
                    _, rem = self.backfill_media_batch(sid)
                    total_remaining += rem
                except Exception as exc:
                    had_error = True
                    logger.debug("Outbound push failed for %s: %s", sid, exc)
            if not had_error:
                if total_remaining > 0:
                    self._emit_status(True, f"사진 자동 동기화 중 ({total_remaining}건 남음)")
                else:
                    self._emit_status(True, "실시간 동기화 중")
            self._stop.wait(self._push_interval_sec)




class RemoteCdpCommandDelegate:
    """Delegates Main PC HUD Chrome-CDP actions to the 24/7 Hub API (Single CDP Owner)."""

    _METHODS = (
        "import_band_incremental_ledger",
        "import_band_30d_ledger",
        "reconcile_band_sales_and_hide_bunjang",
        "enqueue_band_channeling_reservations",
        "publish_bunjang_instant",
        "publish_bunjang_batch",
        "run_bunjang_sync_sold",
        "sync_bunjang_live_listings",
        "import_bunjang_sold_orders",
        "push_all_dirty_bunjang_updates",
        "sync_bunjang_registration_queue",
        "cleanup_band_sold_bunjang_after_grace",
        "hide_bunjang_skus",
        "set_bunjang_hidden_batch",
        "delete_bunjang_remote_and_ledger",
        "push_bunjang_updates",
        "reconcile_bunjang_sold_against_band",
        "crawl_and_rebuild_bunjang_ledger",
        "warm_bunjang_role_tabs",
        "set_band_comment_permission",
        "post_band_winner_mentions",
        "enqueue_band_solo_reservations",
        "apply_approved_optimization_proposals",
        "approve_band_disposal_reservations",
        "open_channel_login",
    )

    @classmethod
    def attach(
        cls,
        runtime: Any,
        client: RemoteHubSyncClient,
        store_id: str,
        *,
        coordinator: Any | None = None,
        poll_interval_sec: float = 1.5,
        timeout_sec: float = 600.0,
    ) -> None:
        if runtime is None:
            return
        originals: dict[str, Any] = getattr(runtime, "_local_cdp_methods", None) or {}
        if not originals:
            for name in cls._METHODS:
                if hasattr(runtime, name):
                    originals[name] = getattr(runtime, name)
            runtime._local_cdp_methods = originals

        def _wait_job(
            poll_fn: Callable[[], dict[str, Any]],
            progress_callback: Callable[[int, int, str], None] | None,
        ) -> dict[str, Any]:
            deadline = time.monotonic() + max(5.0, float(timeout_sec))
            last_job: dict[str, Any] = {}
            while time.monotonic() < deadline:
                last_job = poll_fn()
                status = str(last_job.get("status") or "").upper()
                if callable(progress_callback):
                    try:
                        progress_callback(
                            int(last_job.get("progress_current") or 0),
                            max(1, int(last_job.get("progress_total") or 100)),
                            str(last_job.get("message") or "원격 노트북 서버 작업 중..."),
                        )
                    except Exception as _exc:
                        logger.debug("sync_client ignored error: %s", _exc)
                if status in {"COMPLETED", "FAILED", "SKIPPED_LOCKOUT"}:
                    if status == "FAILED":
                        err_msg = last_job.get("error") or last_job.get("message")
                        raise RuntimeError(str(err_msg or "원격 작업 실패"))
                    return last_job
                time.sleep(poll_interval_sec)
            return last_job

        def _remote_band_scan(
            *,
            days: int = 3,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            client.start_band_scan(store_id, mode="incremental", days=int(days))
            job = _wait_job(lambda: client.get_band_scan_status(store_id), progress_callback)
            return {"delegated": True, "remote_job": job, "summary": job.get("result_summary", "")}

        def _remote_reconcile(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            client.start_band_scan(store_id, mode="reconcile")
            job = _wait_job(lambda: client.get_band_scan_status(store_id), progress_callback)
            return {"delegated": True, "remote_job": job, "summary": job.get("result_summary", "")}

        def _remote_publish(
            sku_ids: Any,
            *,
            policy: Any = None,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            normalized_ids: list[str] = []
            for item in sku_ids or ():
                if isinstance(item, str):
                    sid_val = item.strip()
                elif isinstance(item, dict):
                    sid_val = str(item.get("sku_id") or "").strip()
                else:
                    sid_val = str(getattr(item, "sku_id", "") or "").strip()
                if sid_val and sid_val not in normalized_ids:
                    normalized_ids.append(sid_val)
            start_h = int(getattr(policy, "band_start_hour_kst", 10) or 10)
            start_m = int(getattr(policy, "band_start_minute_kst", 0) or 0)
            interval = int(getattr(policy, "band_interval_minutes", 10) or 10)
            raw_accts = tuple(
                str(a).strip().lower()
                for a in (getattr(policy, "band_accounts", ("default", "slot2")) or ("default",))
            )
            if store_id == "damine":
                acct_mode = "default"
            elif len(raw_accts) >= 2:
                acct_mode = "both"
            elif raw_accts in {("slot2",), ("2",)}:
                acct_mode = "slot2"
            else:
                acct_mode = "default"
            client.start_rotation_publish(
                store_id,
                sku_ids=normalized_ids,
                schedule_date="",
                start_time=f"{start_h:02d}:{start_m:02d}",
                interval_minutes=interval,
                account_mode=acct_mode,
            )
            job = _wait_job(
                lambda: client.get_rotation_publish_status(store_id), progress_callback
            )
            remote_failed = list(job.get("failed") or ())
            remote_messages = list(job.get("messages") or ())
            remote_error = str(job.get("error") or "").strip()
            if remote_error and not remote_failed and not remote_messages:
                remote_messages.append(remote_error)
            return {
                "delegated": True,
                "queued_count": int(job.get("queued_count", 0) or 0),
                "failed_count": int(job.get("failed_count", 0) or 0),
                "failed": remote_failed,
                "messages": remote_messages,
                "queued": list(job.get("queued") or ()),
                "error": remote_error,
                "remote_job": job,
            }

        def _remote_band_30d(
            *,
            days: int = 30,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            client.start_band_scan(store_id, mode="incremental", days=int(days or 30))
            job = _wait_job(lambda: client.get_band_scan_status(store_id), progress_callback)
            return {"delegated": True, "remote_job": job, "summary": job.get("result_summary", "")}

        def _remote_set_band_permission(
            target_label: str,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return client.set_band_comment_permission(store_id, target_label)

        def _remote_post_winner_mentions(
            rows: Any,
            **_kwargs: Any,
        ) -> tuple[Any, ...]:
            from nnos.channels.band.shell_band.band_winner_mention import WinnerMentionResult

            payload_rows = [dict(r) for r in (rows or ()) if isinstance(r, dict)]
            resp = client.post_band_winner_mentions(store_id, payload_rows)
            items = resp.get("results") if isinstance(resp, dict) else ()
            return tuple(
                WinnerMentionResult(
                    post_url=str(item.get("post_url") or ""),
                    buyer_nickname=str(item.get("buyer_nickname") or ""),
                    winning_price_krw=int(item.get("winning_price_krw") or 0),
                    mention_selected=bool(item.get("mention_selected")),
                    status=str(item.get("status") or "FAILED"),  # type: ignore[arg-type]
                    error=str(item.get("error") or ""),
                    amount_token=str(item.get("amount_token") or ""),
                    comment_text=str(item.get("comment_text") or ""),
                )
                for item in (items or ())
                if isinstance(item, dict)
            )

        orig_open_login = originals.get("open_channel_login")

        def _remote_bunjang_publish(
            sku_ids: Any,
            *,
            mode: str,
            batch_size: int = 50,
            submit: bool = True,
            progress_callback: Callable[[int, int, str], None] | None = None,
        ) -> str:
            cleaned = [str(s).strip() for s in (sku_ids or ()) if str(s or "").strip()]
            if not cleaned:
                return "번개장터 등록 대상이 없습니다."
            if coordinator is not None and hasattr(coordinator, "sync_skus_and_media_for_publish"):
                if callable(progress_callback):
                    progress_callback(
                        0,
                        len(cleaned),
                        f"서버 PC로 상품·사진 {len(cleaned)}건 사전 동기화 중...",
                    )
                try:
                    coordinator.sync_skus_and_media_for_publish(store_id, cleaned)
                except Exception as exc:
                    logger.warning("Pre-publish sync warning (%s): %s", store_id, exc)
            if callable(progress_callback):
                progress_callback(0, len(cleaned), "서버 PC로 번개장터 등록 위임 중...")
            client.start_bunjang_publish(
                store_id,
                cleaned,
                mode=mode,
                batch_size=int(batch_size or 50),
                submit=bool(submit),
            )
            job = _wait_job(
                lambda: client.get_bunjang_publish_status(store_id),
                progress_callback,
            )
            if str(job.get("status") or "").upper() == "FAILED":
                raise RuntimeError(
                    str(job.get("error") or job.get("message") or "서버 PC 번개장터 등록 실패")
                )
            return str(
                job.get("result_summary")
                or job.get("message")
                or f"서버 PC 번개장터 등록 완료 ({len(cleaned)}건)"
            )

        def _remote_publish_bunjang_instant(
            sku_ids: Any,
            *,
            submit: bool = True,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> str:
            return _remote_bunjang_publish(
                sku_ids,
                mode="instant",
                submit=submit,
                progress_callback=progress_callback,
            )

        def _remote_publish_bunjang_batch(
            sku_ids: Any,
            *,
            batch_size: int = 50,
            submit: bool = True,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> str:
            return _remote_bunjang_publish(
                sku_ids,
                mode="batch",
                batch_size=batch_size,
                submit=submit,
                progress_callback=progress_callback,
            )

        def _remote_open_channel_login(channel: str, action: str = "login") -> str:
            ch = str(channel or "").strip().lower()
            if ch in {"band", "bunjang"}:
                if ch == "bunjang":
                    act = str(action or "login").strip().lower()
                    if act.startswith("status:"):
                        return "[서버PC] 번개장터 세션 전담 관리 중"
                    return (
                        "번개장터 로그인 세션은 24시간 서버 PC 전담입니다. "
                        "메인 PC에서는 로컬 번개장터 크롬을 열지 않습니다."
                    )
                act = str(action or "login").strip().lower()
                if act.startswith("status:"):
                    acct_id = act.split(":", 1)[1].strip() or "default"
                    try:
                        ov = client.get_band_overview(store_id, limit=1)
                        for acc in ov.get("accounts") or ():
                            if str(acc.get("account_id") or "") == acct_id:
                                return f"[서버PC] {acc.get('status') or '확인됨'}"
                    except Exception:
                        pass
                    return "[서버PC] 세션 전담 관리 중"
                return (
                    "밴드 로그인 세션은 24시간 서버 PC 전담입니다. "
                    "메인 PC에서는 로컬 밴드 크롬을 열지 않습니다."
                )
            if callable(orig_open_login):
                return orig_open_login(channel, action)
            return ""

        def _remote_bunjang_sync_job(
            *,
            mode: str,
            days: int = 30,
            progress_callback: Callable[[int, int, str], None] | None = None,
            result_key: str | None = None,
        ) -> dict[str, Any]:
            if callable(progress_callback):
                progress_callback(0, 100, f"서버 PC 번개장터 동기화({mode}) 위임 중...")
            client.start_bunjang_sync(store_id, mode=mode, days=int(days or 30))
            job = _wait_job(
                lambda: client.get_bunjang_sync_status(store_id),
                progress_callback,
            )
            res_map = job.get("result") if isinstance(job.get("result"), dict) else {}
            inner = res_map.get(result_key) if result_key and isinstance(res_map, dict) else None
            if isinstance(inner, dict):
                merged = dict(inner)
                merged.setdefault("delegated", True)
                merged.setdefault("summary", job.get("result_summary", ""))
                return merged
            return {
                "delegated": True,
                "remote_job": job,
                "summary": job.get("result_summary", ""),
                "result": res_map,
            }

        def _remote_run_bunjang_sync_sold(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="sold_30d",
                days=30,
                progress_callback=progress_callback,
                result_key="sold_sync",
            )

        def _remote_sync_bunjang_live(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="live",
                progress_callback=progress_callback,
                result_key="live",
            )

        def _remote_import_bunjang_sold(
            *,
            days: int = 30,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="sold_30d",
                days=int(days or 30),
                progress_callback=progress_callback,
                result_key="sold_orders",
            )

        def _remote_push_all_dirty_bunjang(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="push_dirty",
                progress_callback=progress_callback,
                result_key="push_dirty",
            )

        def _remote_sync_bunjang_queue(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="queue",
                progress_callback=progress_callback,
                result_key="queue",
            )

        def _remote_cleanup_bunjang_grace(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="cleanup_grace",
                progress_callback=progress_callback,
                result_key="cleanup_grace",
            )

        def _remote_crawl_bunjang_ledger(
            *,
            progress_callback: Callable[[int, int, str], None] | None = None,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_sync_job(
                mode="full",
                days=30,
                progress_callback=progress_callback,
            )

        def _remote_bunjang_action(
            action: str,
            sku_ids: Any = None,
            extra: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            payload: dict[str, Any] = dict(extra or {})
            if sku_ids is not None:
                payload["sku_ids"] = [
                    str(s).strip() for s in (sku_ids or ()) if str(s or "").strip()
                ]
            resp = client.run_bunjang_action(store_id, action, payload)
            inner = resp.get("result") if isinstance(resp, dict) else None
            if isinstance(inner, dict):
                out = dict(inner)
                out.setdefault("delegated", True)
                return out
            return {"delegated": True, "action": action, "result": inner}

        def _remote_hide_bunjang_skus(sku_ids: Any, **_kwargs: Any) -> dict[str, Any]:
            return _remote_bunjang_action("hide_skus", sku_ids)

        def _remote_set_bunjang_hidden_batch(
            sku_ids: Any,
            *,
            hidden: bool = True,
            **_kwargs: Any,
        ) -> dict[str, Any]:
            return _remote_bunjang_action(
                "set_hidden_batch", sku_ids, {"hidden": bool(hidden)}
            )

        def _remote_delete_bunjang_remote(sku_ids: Any, **_kwargs: Any) -> dict[str, Any]:
            return _remote_bunjang_action("delete_remote", sku_ids)

        def _remote_push_bunjang_updates(sku_ids: Any, **_kwargs: Any) -> dict[str, Any]:
            return _remote_bunjang_action("push_updates", sku_ids)

        def _remote_reconcile_bunjang_sold_band(**_kwargs: Any) -> dict[str, Any]:
            return _remote_bunjang_action("reconcile_sold_band")

        def _remote_warm_bunjang_role_tabs(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            return {"delegated": True, "skipped_on_main_pc": True}

        runtime.import_band_incremental_ledger = _remote_band_scan
        runtime.import_band_30d_ledger = _remote_band_30d
        runtime.reconcile_band_sales_and_hide_bunjang = _remote_reconcile
        runtime.enqueue_band_channeling_reservations = _remote_publish
        runtime.publish_bunjang_instant = _remote_publish_bunjang_instant
        runtime.publish_bunjang_batch = _remote_publish_bunjang_batch
        runtime.run_bunjang_sync_sold = _remote_run_bunjang_sync_sold
        runtime.sync_bunjang_live_listings = _remote_sync_bunjang_live
        runtime.import_bunjang_sold_orders = _remote_import_bunjang_sold
        runtime.push_all_dirty_bunjang_updates = _remote_push_all_dirty_bunjang
        runtime.sync_bunjang_registration_queue = _remote_sync_bunjang_queue
        runtime.cleanup_band_sold_bunjang_after_grace = _remote_cleanup_bunjang_grace
        runtime.hide_bunjang_skus = _remote_hide_bunjang_skus
        runtime.set_bunjang_hidden_batch = _remote_set_bunjang_hidden_batch
        runtime.delete_bunjang_remote_and_ledger = _remote_delete_bunjang_remote
        runtime.push_bunjang_updates = _remote_push_bunjang_updates
        runtime.reconcile_bunjang_sold_against_band = _remote_reconcile_bunjang_sold_band
        runtime.crawl_and_rebuild_bunjang_ledger = _remote_crawl_bunjang_ledger
        runtime.warm_bunjang_role_tabs = _remote_warm_bunjang_role_tabs
        def _remote_enqueue_band_solo(sku_ids: Any, **_kwargs: Any) -> Any:
            return _remote_bunjang_action("enqueue_band_solo", sku_ids)

        def _remote_apply_optimization_proposals(*_args: Any, **_kwargs: Any) -> Any:
            return _remote_bunjang_action("apply_optimization_proposals")

        def _remote_approve_band_disposal(*_args: Any, **_kwargs: Any) -> Any:
            return _remote_bunjang_action("approve_band_disposal")

        runtime.set_band_comment_permission = _remote_set_band_permission
        runtime.post_band_winner_mentions = _remote_post_winner_mentions
        runtime.enqueue_band_solo_reservations = _remote_enqueue_band_solo
        runtime.apply_approved_optimization_proposals = _remote_apply_optimization_proposals
        runtime.approve_band_disposal_reservations = _remote_approve_band_disposal
        runtime.open_channel_login = _remote_open_channel_login
        runtime._remote_cdp_delegated = True
        runtime._remote_cdp_only = True

        # Transport-level local-CDP kill-switch on Main PC: block accidental local Chrome CDP
        registry = getattr(runtime, "channel_registry", None)
        if registry is not None and not hasattr(registry, "_orig_local_get"):
            orig_get = registry.get
            registry._orig_local_get = orig_get

            def _blocked_local_get(channel: Any, account_id: str = "default") -> Any:
                ch_val = str(getattr(channel, "value", channel) or "").strip().upper()
                if ch_val in {"BUNJANG", "BAND"}:
                    raise RuntimeError(
                        "메인 PC 로컬 Chrome CDP 차단됨: 모든 번장·밴드 작업은 "
                        "24시간 서버 PC로 위임되어야 합니다."
                    )
                return orig_get(channel, account_id)

            registry.get = _blocked_local_get

    @classmethod
    def detach(cls, runtime: Any) -> None:
        if runtime is None:
            return
        originals: dict[str, Any] = getattr(runtime, "_local_cdp_methods", None) or {}
        for name, fn in originals.items():
            setattr(runtime, name, fn)
        registry = getattr(runtime, "channel_registry", None)
        if registry is not None and hasattr(registry, "_orig_local_get"):
            registry.get = registry._orig_local_get
            delattr(registry, "_orig_local_get")
        runtime._remote_cdp_delegated = False
        runtime._remote_cdp_only = False


__all__ = [
    "RemoteCdpCommandDelegate",
    "RemoteHubSseBridge",
    "RemoteHubSyncClient",
    "WorkstationSyncCoordinator",
]

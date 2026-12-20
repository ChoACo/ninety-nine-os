"""Zero-Qt Hub Daemon shared by Headless Mini-PC and Main-PC Mobile Web Control (v2.3/v2.5)."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
from nnos.domain.damine_lockout import is_damine_lockout_window_kst
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from collections import deque
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode
from nnos.hub.event_bus import HubEventBus
from nnos.hub.media_proxy import (
    ALLOWED_IMAGE_EXTENSIONS,
    fetch_and_cache_remote_image,
    prune_disk_thumb_cache,
    render_media_bytes,
    resolve_safe_media_path,
)
from nnos.ledger.backup_verifier import verify_sqlite_backup
from nnos.ledger.dashboard_telemetry_repo import (
    read_daily_platform_sales,
    read_karrot_month_sales,
    read_offline_month_sales,
    read_ops_health_summary,
    read_other_channel_month_sales,
    read_platform_status_snapshots,
)
from nnos.ledger.hub_sync_repo import (
    backfill_band_ledger_photos_from_market_posts,
    cleanup_ghost_bunjang_sold_skus,
    deduplicate_historical_sale_records,
    read_sync_delta,
    register_synced_media,
    upsert_band_posts_from_workstation,
    upsert_sku_from_workstation,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mission_control_repo import MissionControlReadRepository
from nnos.ledger.mobile_band_repo import (
    is_damine_lockout_now,
    read_band_monitor_snapshot,
)
from nnos.ledger.mobile_pickup_repo import (
    is_band_item_picked_up,
    list_band_media_files,
    list_band_remote_urls,
    list_sku_band_remote_urls,
    list_sku_bunjang_remote_urls,
    list_sku_media_candidates,
    list_sku_media_files,
    list_sold_pickup_items,
    read_consolidated_marks,
    record_pickup_cancellation_on_conn,
    set_consolidated_mark,
    set_pickup_mark,
)
from nnos.ledger.mobile_rotation_repo import (
    list_bunjang_rotation_candidates,
    update_skus_band_start_price,
)
from nnos.ledger.outbox_repo import OutboxRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork, SoldTransitionCommand
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine

logger = logging.getLogger(__name__)


def _serialize_clockwork_result(result: Any, *, executed: bool | None = None) -> dict[str, Any]:
    """Normalize both real ClockworkRunResult (.summary/.mutated) and mock results."""
    detail = str(getattr(result, "detail", getattr(result, "summary", "")) or "")
    if hasattr(result, "changed_count"):
        changed_count = int(result.changed_count or 0)
    else:
        changed_count = 1 if bool(getattr(result, "mutated", False)) else 0
    payload: dict[str, Any] = {
        "gear_id": str(getattr(result, "gear_id", "") or ""),
        "label": str(getattr(result, "label", "") or ""),
        "status": str(getattr(result, "status", "OK") or "OK"),
        "detail": detail,
        "summary": detail,
        "mutated": bool(getattr(result, "mutated", changed_count > 0)),
        "changed_count": changed_count,
        "finished_at": str(getattr(result, "finished_at", "") or ""),
    }
    if executed is not None:
        payload["executed"] = executed
    return payload


def _normalize_activity_items(raw_items: Any) -> list[dict[str, Any]]:
    """Support both dict entries (real ClockworkEngine) and dataclass mocks."""
    out: list[dict[str, Any]] = []
    for item in raw_items or ():
        if isinstance(item, dict):
            out.append(dict(item))
        else:
            out.append(asdict(item))
    return out


class HeadlessHubDaemon:
    """Manages multi-store runtimes and AutonomousClockworkEngines without PyQt6.

    Runs either as a standalone headless daemon (``start()``) or in embedded
    listener-only mode attached to the desktop OS (where Qt owns the clockwork
    timer and this daemon serves mobile web HTTP/SSE telemetry and commands).
    """

    def __init__(
        self,
        *,
        runtimes: dict[str, Any],
        engines: dict[str, AutonomousClockworkEngine] | None = None,
        event_bus: HubEventBus | None = None,
        tick_interval_sec: float = 5.0,
        mode: str = "headless_hub_v2_5",
    ) -> None:
        if not runtimes:
            raise ValueError("HeadlessHubDaemon requires at least one store runtime")
        self._lock = threading.RLock()
        self._mode = str(mode or "headless_hub_v2_5")
        self._band_probe_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}
        self._band_probe_refreshing: set[str] = set()
        self._bunjang_probe_cache: dict[str, tuple[float, tuple[bool, str]]] = {}
        self._bunjang_probe_refreshing: set[str] = set()
        self._media_count_cache: dict[str, tuple[float, dict[str, int]]] = {}
        self._media_count_refreshing: set[str] = set()
        self._cached_build_id: str | None = None
        self._runtimes: dict[str, Any] = dict(runtimes)
        self._engines: dict[str, AutonomousClockworkEngine] = (
            dict(engines)
            if engines is not None
            else {
                store_id: AutonomousClockworkEngine(
                    rt.db,
                    rt,
                    store_profile_id=store_id,
                    startup_grace_sec=90 if store_id == "ninety_nine" else 135,
                )
                for store_id, rt in self._runtimes.items()
            }
        )
        self._event_bus = event_bus or HubEventBus()
        self._tick_interval_sec = max(0.2, float(tick_interval_sec))
        self._started_at = time.monotonic()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._closing_watcher_thread: threading.Thread | None = None
        self._band_scan_jobs: dict[str, dict[str, Any]] = {}
        self._rotation_jobs: dict[str, dict[str, Any]] = {}
        self._bunjang_publish_jobs: dict[str, dict[str, Any]] = {}
        self._bunjang_sync_jobs: dict[str, dict[str, Any]] = {}
        self._last_backup_date: str = ""
        self._damine_permission_thread: threading.Thread | None = None
        self._damine_permission_retry_after: float = 0.0
        self._damine_mention_thread: threading.Thread | None = None
        self._damine_mention_retry_after: float = 0.0
        self._active_gear_labels: dict[str, str] = {}
        self._watchdog_thread: threading.Thread | None = None
        self._janitor_thread: threading.Thread | None = None
        self._channel_session_lock_guard = threading.Lock()
        self._channel_session_locks: dict[tuple[str, str, str], threading.RLock] = {}
        self._session_watchdog_interval_sec: float = 3600.0
        self._session_watchdog_last_mono: float = 0.0
        self._session_watchdog_last_alert_mono: float = 0.0
        self._session_watchdog_last_alert_key: str = ""
        self._session_watchdog_snapshot: dict[str, Any] = {}
        self._remote_login_manager: Any = None
        self._workstation_state: dict[str, Any] = {
            "last_seen_mono": 0.0,
            "last_seen_at": "",
            "last_store_id": "",
            "last_action": "",
            "last_detail": "",
            "total_sync_calls": 0,
            "total_media_uploads": 0,
            "active_sse_clients": 0,
        }
        for _sid, _rt in self._runtimes.items():
            try:
                _cleaned = cleanup_ghost_bunjang_sold_skus(_rt.db)
                _deduped = deduplicate_historical_sale_records(_rt.db)
                if _deduped > 0:
                    logger.info('Deduplicated %d historical_sale_records for %s', _deduped, _sid)
                if _cleaned > 0:
                    logger.info("Migrated %d ghost BUNJANG_SYNC SKUs for %s", _cleaned, _sid)
                _restored = backfill_band_ledger_photos_from_market_posts(_rt.db)
                if _restored > 0:
                    logger.info("Backfilled %d Band ledger photo rows for %s", _restored, _sid)
            except Exception:
                pass
        self._media_telemetry: dict[str, dict[str, Any]] = {}
        self._live_ops_feed: deque[dict[str, Any]] = deque(maxlen=40)

    def register_store(
        self,
        store_id: str,
        runtime: Any,
        *,
        engine: AutonomousClockworkEngine | None = None,
    ) -> None:
        """Register or update a store runtime/engine dynamically (thread-safe)."""
        with self._lock:
            self._runtimes[store_id] = runtime
            if engine is not None:
                self._engines[store_id] = engine
            elif store_id not in self._engines:
                self._engines[store_id] = AutonomousClockworkEngine(
                    runtime.db,
                    runtime,
                    store_profile_id=store_id,
                    startup_grace_sec=90 if store_id == "ninety_nine" else 135,
                )
        self._event_bus.publish("store_registered", store_id, {"store_id": store_id})

    def publish_event(
        self,
        event_type: str,
        store_id: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        """Broadcast an external desktop/ledger event to connected SSE clients."""
        self._event_bus.publish(event_type, store_id, dict(payload or {}))

    def emit_store_mutation(
        self,
        store_id: str,
        action: str,
        *,
        sku_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Single mutation post-hook: invalidate all store read caches and emit ledger_changed."""
        try:
            from nnos.v3_server.cache import get_hub_cache

            get_hub_cache().invalidate_store(store_id)
        except Exception:
            pass
        event_payload: dict[str, Any] = {
            **dict(payload or {}),
            "store_id": store_id,
            "action": action,
            "sku_id": sku_id or "",
            "ts_kst": kst_now().isoformat(timespec="seconds"),
        }
        self._event_bus.publish("ledger_changed", store_id, event_payload)
        return event_payload

    @staticmethod
    def _reconcile_band_ledger_ssot(runtime: Any) -> dict[str, int]:
        """Repair legacy notices and Band listing state after scan/rotation writes."""
        from nnos.ledger.band_ledger_repo import BandLedgerRepository

        repo = BandLedgerRepository(runtime.db)
        notices = repo.reconcile_notice_posts()
        unlinked_notices = repo.unlink_notice_auto_matches()
        listing_changes = repo.reconcile_channel_listings()
        return {
            "notices_classified": notices,
            "notice_auto_links_removed": unlinked_notices,
            **listing_changes,
        }

    def _ensure_media_telemetry(self, store_id: str) -> dict[str, Any]:
        with self._lock:
            entry = self._media_telemetry.get(store_id)
            if entry is None:
                entry = {
                    "active_fetches": 0,
                    "main_pc_served": 0,
                    "hub_fetched_served": 0,
                    "hub_downloaded": 0,
                    "missing_count": 0,
                    "last_source": "idle",
                    "last_at": "",
                    "last_detail": "",
                    "last_kind": "",
                    "last_entity_id": "",
                }
                self._media_telemetry[store_id] = entry
            return entry

    def _append_live_op(
        self,
        *,
        source: str,
        kind: str,
        message: str,
        store_id: str = "",
    ) -> None:
        now = kst_now()
        item = {
            "ts": now.strftime("%H:%M:%S"),
            "iso": now.isoformat(timespec="seconds"),
            "source": str(source or "hub"),
            "kind": str(kind or "activity"),
            "store_id": str(store_id or ""),
            "message": str(message or "").strip(),
        }
        if not item["message"]:
            return
        with self._lock:
            self._live_ops_feed.append(item)

    def _record_workstation_activity(
        self,
        store_id: str,
        action: str,
        detail: str = "",
        *,
        is_media_upload: bool = False,
        log_feed: bool = True,
    ) -> None:
        now_mono = time.monotonic()
        now_iso = kst_now().isoformat(timespec="seconds")
        with self._lock:
            prev_mono = float(self._workstation_state.get("last_seen_mono") or 0.0)
            active_sse = int(self._workstation_state.get("active_sse_clients") or 0)
            was_connected = active_sse > 0 or (
                prev_mono > 0.0 and (now_mono - prev_mono) <= 180.0
            )
            self._workstation_state["last_seen_mono"] = now_mono
            self._workstation_state["last_seen_at"] = now_iso
            self._workstation_state["last_store_id"] = str(store_id or "")
            self._workstation_state["last_action"] = str(action or "")
            self._workstation_state["last_detail"] = str(detail or "")
            self._workstation_state["total_sync_calls"] = (
                int(self._workstation_state.get("total_sync_calls") or 0) + 1
            )
            if is_media_upload:
                self._workstation_state["total_media_uploads"] = (
                    int(self._workstation_state.get("total_media_uploads") or 0) + 1
                )
        if not was_connected:
            self._append_live_op(
                source="main_pc",
                kind="os_connected",
                message="메인 PC OS 연결 감지 · 실시간 동기화 채널 활성",
                store_id=store_id,
            )
        if log_feed and detail:
            self._append_live_op(
                source="main_pc",
                kind=action,
                message=detail,
                store_id=store_id,
            )

    def set_workstation_sse_delta(self, delta: int) -> None:
        now_mono = time.monotonic()
        now_iso = kst_now().isoformat(timespec="seconds")
        with self._lock:
            prev = int(self._workstation_state.get("active_sse_clients") or 0)
            nxt = max(0, prev + int(delta))
            self._workstation_state["active_sse_clients"] = nxt
            if nxt > 0:
                self._workstation_state["last_seen_mono"] = now_mono
                self._workstation_state["last_seen_at"] = now_iso
                self._workstation_state["last_action"] = "sse_connected"
                self._workstation_state["last_detail"] = "메인 PC SSE 상시 채널 연결 유지"
            elif prev > 0 and nxt == 0:
                self._workstation_state["last_action"] = "sse_disconnected"
                self._workstation_state["last_detail"] = "메인 PC OS 연결 종료"
        if prev == 0 and nxt > 0:
            self._append_live_op(
                source="main_pc",
                kind="os_connected",
                message="메인 PC OS 상시 연결됨 (SSE 실시간 채널)",
            )
        elif prev > 0 and nxt == 0:
            self._append_live_op(
                source="main_pc",
                kind="os_disconnected",
                message="메인 PC OS SSE 연결 종료 · 서버 단독 모드 대기",
            )

    def touch_workstation_heartbeat(self, action: str = "sse_keepalive") -> None:
        now_mono = time.monotonic()
        now_iso = kst_now().isoformat(timespec="seconds")
        with self._lock:
            self._workstation_state["last_seen_mono"] = now_mono
            self._workstation_state["last_seen_at"] = now_iso
            if not self._workstation_state.get("last_action"):
                self._workstation_state["last_action"] = action

    @property
    def event_bus(self) -> HubEventBus:
        return self._event_bus

    @property
    def store_ids(self) -> tuple[str, ...]:
        with self._lock:
            return tuple(self._runtimes.keys())

    @property
    def uptime_sec(self) -> float:
        return round(max(0.0, time.monotonic() - self._started_at), 1)

    @property
    def is_loop_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="nnos-headless-hub",
            daemon=True,
        )
        self._thread.start()
        self._closing_watcher_thread = threading.Thread(
            target=self._run_closing_watcher_loop,
            name="nnos-damine-closing-watcher",
            daemon=True,
        )
        self._closing_watcher_thread.start()

    def stop(self, *, timeout_sec: float = 3.0) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout_sec)
        self._thread = None
        if (
            self._closing_watcher_thread is not None
            and self._closing_watcher_thread.is_alive()
        ):
            self._closing_watcher_thread.join(timeout=timeout_sec)
        self._closing_watcher_thread = None
        with self._lock:
            runtimes = list(self._runtimes.values())
        for runtime in runtimes:
            close_fn = getattr(runtime, "close_transports", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception as exc:
                    logger.warning("Failed closing runtime transports on stop: %s", exc)

    def _run_closing_watcher_loop(self) -> None:
        """Independent lightweight 5s loop so 21:00 close / 21:05 mentions never block on gears."""
        while not self._stop_event.is_set():
            try:
                self._maybe_run_damine_comment_permission()
            except Exception as exc:
                logger.warning(
                    "Damine 21:00/22:00 permission watcher failed: %s", exc, exc_info=True
                )
            if not self._stop_event.is_set():
                try:
                    self._maybe_run_damine_2105_winner_mentions()
                except Exception as exc:
                    logger.warning(
                        "Damine 21:05 winner mention watcher failed: %s", exc, exc_info=True
                    )
            now_w = kst_now()
            fast_window = (
                (now_w.hour == 20 and now_w.minute >= 55)
                or (now_w.hour == 21 and (now_w.minute <= 2 or now_w.minute >= 55))
                or (now_w.hour == 22 and now_w.minute <= 2)
            )
            self._stop_event.wait(1.0 if fast_window else 5.0)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            for store_id in self.store_ids:
                if self._stop_event.is_set():
                    break
                self.tick_store_once(store_id)
            if not self._stop_event.is_set() and self._mode != "v3_fastapi_hub":
                try:
                    self._maybe_run_daily_backup()
                except Exception as exc:
                    logger.warning("Daily SQLite backup check failed: %s", exc, exc_info=True)
            if not self._stop_event.is_set() and self._mode != "v3_fastapi_hub":
                try:
                    self._maybe_run_damine_comment_permission()
                except Exception as exc:
                    logger.warning(
                        "Damine 21:00/21:30 permission check failed: %s", exc, exc_info=True
                    )
            if not self._stop_event.is_set() and self._mode != "v3_fastapi_hub":
                try:
                    self._maybe_run_damine_2105_winner_mentions()
                except Exception as exc:
                    logger.warning(
                        "Damine 21:05 winner mention check failed: %s", exc, exc_info=True
                    )
            if not self._stop_event.is_set():
                try:
                    self._maybe_run_channel_session_watchdog()
                except Exception as exc:
                    logger.warning(
                        "Channel session watchdog check failed: %s", exc, exc_info=True
                    )
            if not self._stop_event.is_set():
                try:
                    self._maybe_run_storage_janitor()
                except Exception as exc:
                    logger.warning("Storage janitor check failed: %s", exc, exc_info=True)
            self._stop_event.wait(self._tick_interval_sec)

    def tick_store_once(self, store_id: str) -> dict[str, Any] | None:
        from nnos.hub.services.closing_service import is_damine_2105_priority_window

        if is_damine_2105_priority_window(self):
            return None
        with self._lock:
            engine = self._engines.get(store_id)
        if engine is None:
            return None
        gear = engine.pick_next_due_gear()
        if gear is None:
            return None
        lock_keys = self._gear_session_lock_keys(store_id, gear)
        acquired_locks: list[threading.RLock] = []
        for lock_key in lock_keys:
            lock = self._get_channel_session_lock(*lock_key)
            if not lock.acquire(blocking=False):
                for prev in reversed(acquired_locks):
                    prev.release()
                return None
            acquired_locks.append(lock)
        gear_label = str(getattr(gear, "label", "") or getattr(gear, "gear_id", "") or "")
        with self._lock:
            self._active_gear_labels[store_id] = gear_label
        try:
            result = engine.run_gear(gear)
        finally:
            with self._lock:
                if self._active_gear_labels.get(store_id) == gear_label:
                    self._active_gear_labels.pop(store_id, None)
            for lock in reversed(acquired_locks):
                lock.release()
        payload = _serialize_clockwork_result(result)
        self._event_bus.publish("clockwork_finished", store_id, payload)
        if payload["changed_count"] > 0 or payload["mutated"]:
            self.emit_store_mutation(store_id, f"clockwork_tick_{gear.gear_id}", payload=payload)
        return payload

    def trigger_gear(self, store_id: str, gear_id: str | None = None) -> dict[str, Any]:
        with self._lock:
            engine = self._engines.get(store_id)
        if engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        gear = None
        gears = tuple(getattr(engine, "_gears", ()))
        if gear_id:
            for candidate in gears:
                if candidate.gear_id == gear_id:
                    gear = candidate
                    break
            if gear is None:
                raise KeyError(f"Unknown gear_id: {gear_id}")
        else:
            gear = engine.pick_next_due_gear() or (gears[0] if gears else None)
        if gear is None:
            return {"executed": False, "detail": "No gear available"}
        from contextlib import ExitStack

        lock_keys = self._gear_session_lock_keys(store_id, gear)
        if not lock_keys:
            ch = "band" if getattr(gear, "uses_band_cdp", False) else "bunjang"
            lock_keys = [(store_id, ch, "default")]
        if getattr(gear, "uses_band_cdp", False) and (store_id, "band", "slot2") not in lock_keys:
            lock_keys.append((store_id, "band", "slot2"))
        gear_label = str(getattr(gear, "label", "") or getattr(gear, "gear_id", "") or "")
        with self._lock:
            self._active_gear_labels[store_id] = gear_label
        try:
            with ExitStack() as stack:
                for lk in lock_keys:
                    stack.enter_context(self._acquire_channel_session_lock(*lk))
                result = engine.run_gear(gear)
        finally:
            with self._lock:
                if self._active_gear_labels.get(store_id) == gear_label:
                    self._active_gear_labels.pop(store_id, None)
        payload = _serialize_clockwork_result(result, executed=True)
        self._event_bus.publish("clockwork_finished", store_id, payload)
        if payload["changed_count"] > 0 or payload["mutated"]:
            self.emit_store_mutation(store_id, f"clockwork_{gear.gear_id}", payload=payload)
        return payload

    def trigger_gear_async(self, store_id: str, gear_id: str | None = None) -> dict[str, Any]:
        """Launch clockwork gear in background thread so HTTP POST returns immediately."""
        with self._lock:
            engine = self._engines.get(store_id)
            if engine is None:
                raise KeyError(f"Unknown store_id: {store_id}")
            active_set = getattr(self, "_clockwork_running_stores", None)
            if active_set is None:
                active_set = set()
                self._clockwork_running_stores = active_set
            if store_id in active_set:
                return {
                    "accepted": True,
                    "running": True,
                    "already_running": True,
                    "store_id": store_id,
                    "gear_id": gear_id or "auto",
                }
            active_set.add(store_id)

        def _bg() -> None:
            try:
                self.trigger_gear(store_id, gear_id=gear_id)
            except Exception as exc:
                logger.warning("Async clockwork run failed for %s (%s): %s", store_id, gear_id, exc)
            finally:
                with self._lock:
                    getattr(self, "_clockwork_running_stores", set()).discard(store_id)
                try:
                    from nnos.v3_server.cache import get_hub_cache

                    get_hub_cache().invalidate_store(store_id)
                except Exception:
                    pass

        threading.Thread(
            target=_bg,
            name=f"nnos-cw-{store_id}",
            daemon=True,
        ).start()
        return {
            "accepted": True,
            "running": True,
            "already_running": False,
            "store_id": store_id,
            "gear_id": gear_id or "auto",
        }

    def health_snapshot(self) -> dict[str, Any]:
        with self._lock:
            engines_copy = dict(self._engines)
            probe_cache = dict(getattr(self, "_band_probe_cache", {}) or {})
            active_labels = dict(getattr(self, "_active_gear_labels", {}) or {})
        stores_info: dict[str, Any] = {}
        band_session_alerts: list[dict[str, Any]] = []
        for store_id, engine in engines_copy.items():
            active_lbl = active_labels.get(store_id, "")
            try:
                info = dict(engine.telemetry_status(active_gear_label=active_lbl))
            except TypeError:
                info = dict(engine.telemetry_status())
            cached_entry = probe_cache.get(store_id)
            if isinstance(cached_entry, tuple) and len(cached_entry) >= 2 and isinstance(cached_entry[1], list):
                acct_list = list(cached_entry[1])
            elif isinstance(cached_entry, dict):
                acct_list = list(cached_entry.get("accounts") or [])
            else:
                acct_list = []
            if not acct_list:
                try:
                    acct_list = list(self.probe_band_sessions(store_id, force_refresh=False))
                except Exception:
                    acct_list = []
            if acct_list:
                band_total = len(acct_list)
                band_connected = sum(1 for a in acct_list if bool(a.get("connected")))
                for a in acct_list:
                    if not a.get("connected"):
                        band_session_alerts.append(
                            {
                                "store_id": store_id,
                                "account_id": str(a.get("account_id") or "default"),
                                "status": str(a.get("status") or "로그아웃"),
                            }
                        )
            else:
                band_total = 0
                band_connected = 0
            info["band_connected"] = band_connected
            info["band_total"] = band_total
            stores_info[store_id] = info
        return {
            "ok": True,
            "mode": self._mode,
            "uptime_sec": self.uptime_sec,
            "subscribers": self._event_bus.subscriber_count,
            "stores": stores_info,
            "band_session_alerts": band_session_alerts,
        }

    def get_clockwork_status(self, store_id: str, *, activity_limit: int = 20) -> dict[str, Any]:
        """Return autonomous clockwork telemetry, registered gears, and recent activity."""
        with self._lock:
            engine = self._engines.get(store_id)
            active_lbl = str(getattr(self, "_active_gear_labels", {}).get(store_id, "") or "")
        if engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        try:
            status = dict(engine.telemetry_status(active_gear_label=active_lbl))
        except TypeError:
            status = dict(engine.telemetry_status())
        gears = [
            {
                "gear_id": str(g.gear_id),
                "label": str(g.label),
                "interval_sec": int(g.interval_sec),
                "priority": int(g.priority),
                "channel_scope": str(g.channel_scope),
                "uses_band_cdp": bool(g.uses_band_cdp),
            }
            for g in tuple(getattr(engine, "_gears", ()))
        ]
        limit = max(1, int(activity_limit))
        recent = _normalize_activity_items(engine.recent_activity(limit=limit))
        aos_health = (
            engine.autonomous_os_health()
            if callable(getattr(engine, "autonomous_os_health", None))
            else {}
        )
        return {
            "store_id": store_id,
            "telemetry": status,
            "autonomous_os": aos_health,
            "gears": gears,
            "recent_activity": recent,
        }

    def get_exceptions(self, store_id: str) -> dict[str, Any]:
        """Return actionable exception items for mobile approval/triage."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        now = kst_now()
        exceptions = MissionControlReadRepository(runtime.db).read_exceptions_only()
        items = [asdict(item) for item in exceptions]
        return {
            "store_id": store_id,
            "captured_at": now.isoformat(),
            "count": len(items),
            "items": items,
        }

    def get_mission_control(self, store_id: str) -> dict[str, Any]:
        """Return full Mission Control snapshot for the mobile command dashboard."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
            engine = self._engines.get(store_id)
        if runtime is None or engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        now = kst_now()
        ledger_data = MissionControlReadRepository(runtime.db).read_ledger_data(now)
        from nnos.ledger.store_snapshot import read_store_snapshot

        with runtime.db.read_connection() as conn:
            ssot = read_store_snapshot(conn, now=now)
        clockwork_info = self.get_clockwork_status(store_id, activity_limit=15)
        inv_counts = dict(ledger_data.inventory.counts)
        inv_counts.update(
            {
                "total": ssot.total_skus,
                "active": ssot.active_skus,
                "sold": ssot.sold_skus,
                "both": ssot.both,
                "bunjang_only": ssot.bunjang_only,
                "band_only": ssot.band_only,
                "unlisted": ssot.unlisted,
            }
        )
        bj_dict = asdict(ledger_data.bunjang_status)
        bj_dict["active_count"] = ssot.bunjang_active
        bj_dict["hidden_or_reserved_count"] = ssot.bunjang_hidden
        bj_dict["last_synced_at"] = ssot.bunjang_last_synced_at
        return {
            "store_id": store_id,
            "captured_at": ledger_data.captured_at.isoformat(),
            "month": ledger_data.captured_at.month,
            "inventory": {
                "counts": inv_counts,
                "revenue_krw": ledger_data.inventory.revenue_krw,
                "cost_krw": ledger_data.inventory.cost_krw,
                "net_margin_krw": ledger_data.inventory.net_margin_krw,
            },
            "budgets": [
                {
                    "bucket": b.bucket,
                    "committed_micro_usd": b.committed_micro_usd,
                    "limit_micro_usd": b.limit_micro_usd,
                    "spent_usd": round(b.spent_usd, 4),
                    "limit_usd": round(b.limit_usd, 4),
                    "utilization_percent": b.utilization_percent,
                    "mode": b.mode,
                }
                for b in ledger_data.budgets
            ],
            "channel_health": [asdict(c) for c in ledger_data.channel_health],
            "business": asdict(ledger_data.business),
            "portfolio": [asdict(p) for p in ledger_data.portfolio],
            "bunjang": bj_dict,
            "band": asdict(ledger_data.band_status),
            "karrot_channels": {"sold_count": ledger_data.karrot_month_sold_count, "revenue_krw": ledger_data.karrot_month_revenue_krw},
            "offline_channels": {"sold_count": ledger_data.offline_month_sold_count, "revenue_krw": ledger_data.offline_month_revenue_krw},
            "other_channels": {
                "sold_count": max(0, ledger_data.other_month_sold_count - ledger_data.karrot_month_sold_count - ledger_data.offline_month_sold_count),
                "revenue_krw": max(0, ledger_data.other_month_revenue_krw - ledger_data.karrot_month_revenue_krw - ledger_data.offline_month_revenue_krw),


            },
            "combined_month_revenue_krw": (
                ledger_data.bunjang_status.sold_30d_revenue_krw
                + ledger_data.band_status.sold_30d_revenue_krw
                + ledger_data.other_month_revenue_krw
            ),
            "daily_sales_14d": [asdict(row) for row in ledger_data.daily_platform_sales],
            "ops_health": {
                "need_hide_count": ledger_data.ops_need_hide_count,
                "grace_7d_ready_count": ledger_data.ops_grace_7d_ready_count,
                "double_sale_warning_count": ledger_data.ops_double_sale_warning_count,
            },
            "exception_count": len(ledger_data.exceptions),
            "exceptions_preview": [asdict(item) for item in ledger_data.exceptions[:10]],
            "action_inventory": {
                "stale": [asdict(x) for x in ledger_data.stale_inventory],
                "high_views": [asdict(x) for x in ledger_data.high_view_inventory],
                "dirty": [asdict(x) for x in ledger_data.dirty_inventory],
            },
            "clockwork": clockwork_info,
        }

    def get_store_summary(self, store_id: str) -> dict[str, Any]:
        with self._lock:
            runtime = self._runtimes.get(store_id)
            engine = self._engines.get(store_id)
        if runtime is None or engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")

        now = kst_now()
        today_str = now.date().isoformat()
        with runtime.db.read_connection() as conn:
            bj, bd = read_platform_status_snapshots(conn, now)
            daily = read_daily_platform_sales(conn, now, days=now.day)
            other_cnt, other_rev = read_other_channel_month_sales(conn, today_str)
            karrot_cnt, karrot_rev = read_karrot_month_sales(conn, today_str)
            offline_cnt, offline_rev = read_offline_month_sales(conn, today_str)
            ops_health = read_ops_health_summary(conn, today_str)

        clockwork_status = dict(engine.telemetry_status())
        clockwork_status["recent_activity"] = _normalize_activity_items(
            engine.recent_activity(limit=12)
        )
        return {
            "store_id": store_id,
            "month": now.month,
            "bunjang": asdict(bj),
            "band": asdict(bd),
            "karrot_channels": {"sold_count": karrot_cnt, "revenue_krw": karrot_rev},

            "offline_channels": {"sold_count": offline_cnt, "revenue_krw": offline_rev},

            "other_channels": {

                "sold_count": max(0, other_cnt - karrot_cnt - offline_cnt),

                "revenue_krw": max(0, other_rev - karrot_rev - offline_rev),

            },
            "combined_month_revenue_krw": (
                bj.sold_30d_revenue_krw + bd.sold_30d_revenue_krw + other_rev
            ),
            "daily_sales_14d": [asdict(row) for row in daily],
            "ops_health": ops_health,
            "clockwork": clockwork_status,
        }

    def confirm_remote_sale(
        self,
        store_id: str,
        *,
        sku_id: str,
        sold_price_krw: int,
        channel_code: str = "karrot",
        hide_bunjang: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        if isinstance(sold_price_krw, bool) or not isinstance(sold_price_krw, int):
            raise TypeError("sold_price_krw must be an integer KRW amount")
        if sold_price_krw < 0:
            raise ValueError("sold_price_krw must be >= 0")

        norm_ch = str(channel_code or "karrot").strip().upper()
        if norm_ch == "DIRECT":
            norm_ch = "DIRECT_CHAT"
        effective_price = sold_price_krw
        if effective_price <= 0:
            try:
                with runtime.db.read_connection() as conn:
                    prow = conn.execute(
                        "SELECT base_list_price_krw FROM skus WHERE sku_id = ? LIMIT 1;",
                        (sku_id,),
                    ).fetchone()
                    if prow is not None and int(prow["base_list_price_krw"] or 0) > 0:
                        effective_price = int(prow["base_list_price_krw"])
            except Exception:
                pass
        if effective_price <= 0:
            raise ValueError("sold_price_krw must be > 0")

        record_fn = getattr(runtime, "record_manual_sale_outcome", None) or getattr(
            runtime, "record_sale_outcome", None
        )
        if not callable(record_fn):
            raise RuntimeError("Runtime does not expose record_manual_sale_outcome")

        result = record_fn(
            sku_id,
            final_sold_price_krw=effective_price,
            channel_code=norm_ch,
        )
        sold_price_krw = effective_price
        channel_code = norm_ch.lower()
        hide_summary: dict[str, Any] = {}
        bunjang_hide_failed = False
        if hide_bunjang and str(channel_code).lower() != "bunjang":
            hide_fn = getattr(runtime, "hide_bunjang_skus", None)
            if callable(hide_fn):
                try:
                    raw_hide = hide_fn([sku_id])
                    if isinstance(raw_hide, dict):
                        hide_summary = dict(raw_hide)
                        if hide_summary.get("error") or hide_summary.get("ok") is False:
                            bunjang_hide_failed = True
                except Exception as exc:
                    hide_summary = {"error": str(exc)}
                    bunjang_hide_failed = True

        payload = {
            "sku_id": sku_id,
            "sold_price_krw": sold_price_krw,
            "channel_code": channel_code,
            "bunjang_hide": hide_summary,
            "bunjang_hide_failed": bunjang_hide_failed,
            "recorded": bool(result is not None),
        }
        self._event_bus.publish("sale_confirmed", store_id, payload)
        self.emit_store_mutation(store_id, "sale_confirmed", sku_id=sku_id, payload=payload)
        return payload


    def get_inventory_catalog(
        self,
        store_id: str,
        *,
        query: str = "",
        state: str = "ALL",
        channel: str = "ALL",
        limit: int = 120,
        include_photos: bool = True,
    ) -> dict[str, Any]:
        """Return Server-PC authoritative unified inventory list for 24/7 Web management."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        q = str(query or "").strip()
        st = str(state or "ALL").strip().upper()
        ch = str(channel or "ALL").strip().upper()
        if ch not in {"ALL", "BOTH", "BUNJANG_ONLY", "BAND_ONLY", "UNLISTED"}:
            ch = "ALL"
        cap = max(1, min(int(limit or 120), 1000))

        where_clauses = ["s.state != 'LIQUIDATED'"]
        params: list[Any] = []
        if st == "ACTIVE":
            where_clauses.append(
                "s.state IN ('ANALYZED', 'LISTED', 'ROTATING', 'DRAFT', 'SOURCED', 'PHOTOGRAPHED')"
            )
        elif st == "SOLD":
            where_clauses.append("s.state = 'SOLD'")
        if q:
            like = f"%{q}%"
            where_clauses.append(
                "(s.title LIKE ? OR s.brand LIKE ? OR s.sku_code LIKE ? "
                "OR s.category LIKE ? OR s.size LIKE ?)"
            )
            params.extend([like, like, like, like, like])
        where_sql = " AND ".join(where_clauses)

        from nnos.ledger.store_snapshot import (
            existing_table_names,
            has_band_sql,
            has_bunjang_sql,
            read_store_snapshot,
        )

        with runtime.db.read_connection() as conn:
            existing_tables = existing_table_names(conn)
            ssot = read_store_snapshot(
                conn,
                now=kst_now(),
                state_filter=st,
                query=q,
                existing_tables=existing_tables,
            )
            band_select_sql = (
                """
                       EXISTS (
                           SELECT 1 FROM cross_channel_links AS ccl
                           JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
                           WHERE ccl.sku_id = s.sku_id
                             AND UPPER(ccl.channel_code) = 'BAND'
                              AND UPPER(COALESCE(bp.post_status, '')) NOT IN (
                                  'SOLD', 'DELETED', 'ENDED', 'CANCELLED', 'DISMISSED', 'NOTICE'
                              )
                       ) AS band_ledger_active,
                       COALESCE(
                           (
                               SELECT ccl.remote_url FROM cross_channel_links AS ccl
                               JOIN band_ledger_posts AS bp ON bp.band_pid = ccl.remote_pid
                               WHERE ccl.sku_id = s.sku_id
                                 AND UPPER(ccl.channel_code) = 'BAND'
                                  AND UPPER(COALESCE(bp.post_status, '')) NOT IN (
                                      'SOLD', 'DELETED', 'ENDED', 'CANCELLED', 'DISMISSED', 'NOTICE'
                                  )
                               ORDER BY ccl.verified_at DESC LIMIT 1
                           ),
                           ''
                       ) AS band_link_url,
                """
                if {"cross_channel_links", "band_ledger_posts"}.issubset(existing_tables)
                else "0 AS band_ledger_active, '' AS band_link_url,"
            )
            band_rot_sql = (
                """
                       COALESCE(
                           (
                               SELECT MAX(brs.exposure_count)
                               FROM band_rotation_state AS brs
                               WHERE brs.sku_id = s.sku_id
                           ),
                           0
                       ) AS band_exposure_count,
                """
                if "band_rotation_state" in existing_tables
                else "0 AS band_exposure_count,"
            )
            has_bunjang_sql_expr = has_bunjang_sql("s")
            has_band_sql_expr = has_band_sql("s", existing_tables)
            channel_filter_sql = {
                "BOTH": " AND state != 'SOLD' AND has_bunjang AND has_band",
                "BUNJANG_ONLY": " AND state != 'SOLD' AND has_bunjang AND NOT has_band",
                "BAND_ONLY": " AND state != 'SOLD' AND NOT has_bunjang AND has_band",
                "UNLISTED": " AND state != 'SOLD' AND NOT has_bunjang AND NOT has_band",
            }.get(ch, "")
            rows = conn.execute(
                f"""
                WITH scoped_items AS (
                    SELECT s.sku_id, s.sku_code, s.title, s.brand, s.size, s.category,
                           s.state, s.base_list_price_krw, s.sourcing_cost_krw,
                           s.final_sold_price, s.sold_channel, s.sold_at, s.updated_at,
                           s.attributes_json,
                           {has_bunjang_sql_expr} AS has_bunjang,
                           {has_band_sql_expr} AS has_band,
                           EXISTS (
                               SELECT 1 FROM channel_listings AS cl
                               WHERE cl.sku_id = s.sku_id
                                 AND LOWER(cl.channel_code) = 'bunjang'
                                 AND cl.listing_status = 'ACTIVE'
                           ) AS bunjang_active,
                           COALESCE(
                               (
                                   SELECT cl.remote_listing_id FROM channel_listings AS cl
                                   WHERE cl.sku_id = s.sku_id
                                     AND LOWER(cl.channel_code) = 'bunjang'
                                     AND COALESCE(cl.remote_listing_id, '') != ''
                            ORDER BY CASE WHEN cl.listing_status = 'ACTIVE' THEN 0 ELSE 1 END,
                                     cl.updated_at DESC
                                   LIMIT 1
                               ),
                               ''
                           ) AS bunjang_pid,
                           COALESCE(
                               (
                                   SELECT CASE
                                       WHEN cl.listing_status IN ('DELISTED', 'DELIST_QUEUED')
                                           THEN 1
                                       WHEN COALESCE(
                                           json_extract(cl.channel_payload_json, '$.hidden'), 0
                                       ) = 1 THEN 1
                                       WHEN COALESCE(
                                    json_extract(
                                        cl.channel_payload_json, '$.bunjang_hidden'
                                    ), 0
                                       ) = 1 THEN 1
                                       ELSE 0
                                   END
                                   FROM channel_listings AS cl
                                   WHERE cl.sku_id = s.sku_id
                                     AND LOWER(cl.channel_code) = 'bunjang'
                                   ORDER BY cl.updated_at DESC LIMIT 1
                               ),
                               CAST(
                                   COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), 0)
                                   AS INTEGER
                               )
                           ) AS bunjang_hidden,
                           EXISTS (
                               SELECT 1 FROM channel_listings AS clb
                               WHERE clb.sku_id = s.sku_id
                                 AND LOWER(clb.channel_code) = 'band'
                                 AND clb.listing_status IN ('ACTIVE', 'RESERVED')
                           ) AS band_listing_active,
                           COALESCE(
                               (
                                   SELECT clb.remote_url FROM channel_listings AS clb
                                   WHERE clb.sku_id = s.sku_id
                                     AND LOWER(clb.channel_code) = 'band'
                                     AND clb.listing_status IN ('ACTIVE', 'RESERVED')
                                     AND COALESCE(clb.remote_url, '') != ''
                                   ORDER BY clb.updated_at DESC LIMIT 1
                               ),
                               ''
                           ) AS band_listing_url,
                           {band_select_sql}
                           {band_rot_sql}
                           (
                               SELECT COUNT(*) FROM sku_media AS sm WHERE sm.sku_id = s.sku_id
                           ) AS media_count,
                           EXISTS (
                               SELECT 1 FROM channel_listings AS clm
                               WHERE clm.sku_id = s.sku_id
                                 AND LOWER(clm.channel_code) = 'bunjang'
                                 AND (
                                     COALESCE(
                                         json_extract(
                                             clm.channel_payload_json, '$.bunjang_image_url'
                                         ), ''
                                     ) != ''
                                     OR COALESCE(
                                         json_array_length(
                                             json_extract(clm.channel_payload_json, '$.image_urls')
                                         ), 0
                                     ) > 0
                                 )
                           ) AS has_bunjang_remote_photo
                    FROM skus AS s
                    WHERE {where_sql}
                )
                SELECT * FROM scoped_items
                WHERE 1=1{channel_filter_sql}
                ORDER BY
                    CASE WHEN state = 'SOLD' THEN 1 ELSE 0 END ASC,
                    updated_at DESC
                LIMIT ?;
                """,
                (*params, cap),
            ).fetchall()

        items = []
        for r in rows:
            sid_val = str(r["sku_id"] or "")
            media_cnt = int(r["media_count"] or 0)
            has_remote_fallback = bool(
                r["has_bunjang_remote_photo"]
                or r["band_listing_active"]
                or r["band_ledger_active"]
            )
            effective_photo_count = media_cnt if media_cnt > 0 else (1 if has_remote_fallback else 0)
            has_photo = effective_photo_count > 0
            photos = (
                [
                    {
                        "index": idx,
                        "thumb_url": f"/api/stores/{store_id}/media/sku/{sid_val}/{idx}?size=thumb",
                        "orig_url": f"/api/stores/{store_id}/media/sku/{sid_val}/{idx}?size=orig",
                    }
                    for idx in range(effective_photo_count)
                ]
                if include_photos and has_photo and sid_val
                else []
            )
            try:
                attrs_dict = json.loads(str(r["attributes_json"] or "{}"))
                if not isinstance(attrs_dict, dict):
                    attrs_dict = {}
            except Exception:
                attrs_dict = {}
            bunjang_sync_dirty = bool(attrs_dict.get("bunjang_sync_dirty"))
            bunjang_remote_absent = bool(attrs_dict.get("bunjang_remote_absent"))
            bunjang_remote_title = str(attrs_dict.get("bunjang_remote_title") or "").strip()
            try:
                bunjang_remote_price_krw = int(attrs_dict.get("bunjang_remote_price_krw") or 0)
            except (TypeError, ValueError):
                bunjang_remote_price_krw = 0
            bunjang_metrics_synced_at = str(attrs_dict.get("bunjang_metrics_synced_at") or "")
            title_val = str(r["title"] or "상품명 미상")
            price_val = int(r["base_list_price_krw"] or 0)
            band_url = str(r["band_listing_url"] or r["band_link_url"] or "")
            band_exp = int(r["band_exposure_count"] or 0)
            is_terminal = str(r["state"] or "").upper() in {"SOLD", "LIQUIDATED"}
            bunjang_drift = bool(
                not is_terminal
                and not bunjang_sync_dirty
                and not bunjang_remote_absent
                and (
                    (bunjang_remote_title and bunjang_remote_title != title_val)
                    or (bunjang_remote_price_krw > 0 and bunjang_remote_price_krw != price_val)
                )
            )
            band_active = bool(
                not is_terminal and (r["band_listing_active"] or r["band_ledger_active"])
            )
            items.append(
                {
                    "sku_id": sid_val,
                    "sku_code": str(r["sku_code"] or ""),
                    "title": title_val,
                    "brand": str(r["brand"] or ""),
                    "size": str(r["size"] or "Free"),
                    "category": str(r["category"] or ""),
                    "state": str(r["state"] or ""),
                    "price_krw": price_val,
                    "sourcing_cost_krw": int(r["sourcing_cost_krw"] or 0),
                    "sold_price_krw": int(r["final_sold_price"] or 0),
                    "sold_channel": str(r["sold_channel"] or "").lower(),
                    "sold_at": str(r["sold_at"] or ""),
                    "updated_at": str(r["updated_at"] or ""),
                    "bunjang_active": bool(r["bunjang_active"]),
                    "bunjang_pid": str(r["bunjang_pid"] or ""),
                    "bunjang_hidden": bool(r["bunjang_hidden"]),
                    "bunjang_sync_dirty": bunjang_sync_dirty,
                    "bunjang_remote_absent": bunjang_remote_absent,
                    "bunjang_remote_title": bunjang_remote_title,
                    "bunjang_remote_price_krw": bunjang_remote_price_krw,
                    "bunjang_drift": bunjang_drift,
                    "bunjang_metrics_synced_at": bunjang_metrics_synced_at,
                    "band_active": band_active,
                    "band_post_url": band_url,
                    "band_exposure_count": band_exp,
                    "photo_count": effective_photo_count if has_photo and sid_val else 0,
                    "photos": photos,
                    "thumbnail_url": (
                        f"/api/stores/{store_id}/media/sku/{sid_val}/0?thumb=1"
                        if has_photo and sid_val
                        else ""
                    ),
                }
            )
        return {
            "store_id": store_id,
            "query": q,
            "state": st,
            "channel": ch,
            "counts": {
                "total": ssot.total_skus,
                "active": ssot.active_skus,
                "sold": ssot.sold_skus,
                "karrot_sold": ssot.karrot_sold_skus,
                "channel_all": ssot.channel_all,
                "both": ssot.both,
                "bunjang_only": ssot.bunjang_only,
                "band_only": 0,
                "unlinked_band_posts": ssot.unlinked_band_posts,
                "unlisted": ssot.unlisted,
                "bunjang_active": ssot.bunjang_active,
                "bunjang_hidden": ssot.bunjang_hidden,
                "bunjang_last_synced_at": ssot.bunjang_last_synced_at,
                "remote_absent": sum(1 for it in items if it.get("bunjang_remote_absent")),
                "bunjang_drift": sum(1 for it in items if it.get("bunjang_drift")),
                "bunjang_dirty": sum(
                    1
                    for it in items
                    if it.get("bunjang_sync_dirty")
                    and str(it.get("state") or "").upper() not in {"SOLD", "LIQUIDATED"}
                ),
                "pending_analyzed": sum(
                    1
                    for it in items
                    if str(it.get("state") or "").upper()
                    in {"SOURCED", "PHOTOGRAPHED", "ANALYZED", "DRAFT"}
                ),
            },
            "items": items,
        }

    def set_clockwork_paused(self, store_id: str, *, paused: bool) -> dict[str, Any]:
        """Pause or resume autonomous clockwork scheduling for ``store_id``."""
        with self._lock:
            engine = self._engines.get(store_id)
        if engine is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        if paused:
            pause_fn = getattr(engine, "pause", None)
            if callable(pause_fn):
                pause_fn()
            else:
                engine._paused = True  # type: ignore[attr-defined]
        else:
            resume_fn = getattr(engine, "resume", None)
            if callable(resume_fn):
                resume_fn()
            else:
                engine._paused = False  # type: ignore[attr-defined]
        telemetry = dict(engine.telemetry_status())
        payload = {
            "store_id": store_id,
            "paused": bool(paused),
            "telemetry": telemetry,
        }
        self._event_bus.publish("clockwork_state_changed", store_id, payload)
        return payload

    def handle_exception_action(
        self,
        store_id: str,
        *,
        item_id: str = "",
        action: str,
        price_krw: int | None = None,
    ) -> dict[str, Any]:
        """Execute a remote exception triage action mirroring desktop ExceptionQueueView."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")

        action_key = str(action or "").strip()
        if action_key not in {
            "confirm_sold",
            "confirm_bid",
            "hide",
            "dismiss",
            "requeue",
            "release_unlisted",
            "release_all_unlisted",
        }:
            raise ValueError(f"Unsupported exception action: {action_key}")

        now = kst_now()
        ledger_data = MissionControlReadRepository(runtime.db).read_ledger_data(now)
        entries_by_id = {entry.item_id: entry for entry in ledger_data.exceptions}

        if action_key == "release_all_unlisted":
            released = 0
            failures: list[str] = []
            ordered = sorted(
                ledger_data.exceptions,
                key=lambda item: 0 if item.kind == "outbox" else 1,
            )
            listing_repo = ListingRepository(runtime.db)
            sku_repo = SkuRepository(runtime.db)
            for bulk_entry in ordered:
                if (
                    not bulk_entry.reconcile_required
                    or bulk_entry.kind not in {"listing", "outbox"}
                    or bulk_entry.channel_code is None
                ):
                    continue
                if bulk_entry.kind == "outbox" and bulk_entry.job_id is None:
                    continue
                if bulk_entry.kind == "listing" and (
                    bulk_entry.listing_id is None
                    or listing_repo.get_listing(bulk_entry.listing_id) is None
                ):
                    continue
                try:
                    sku_repo.release_unlisted_reconcile(
                        bulk_entry.sku_id,
                        ChannelCode(bulk_entry.channel_code),
                        listing_id=(
                            bulk_entry.listing_id if bulk_entry.kind == "listing" else None
                        ),
                        job_id=(bulk_entry.job_id if bulk_entry.kind == "outbox" else None),
                        actor="mobile_web_bulk_release",
                    )
                    released += 1
                except ValueError as exc:
                    failures.append(str(exc))
            payload = {
                "action": action_key,
                "released_count": released,
                "failures": failures,
            }
            self._event_bus.publish("exception_resolved", store_id, payload)
            if released > 0:
                self.emit_store_mutation(
                    store_id, "exception_release_all_unlisted", payload=payload
                )
            return payload

        entry = entries_by_id.get(item_id)
        if entry is None:
            raise KeyError(f"Unknown exception item_id: {item_id}")

        if action_key in {"confirm_sold", "confirm_bid"}:
            if action_key == "confirm_bid":
                if isinstance(price_krw, bool) or not isinstance(price_krw, int):
                    raise ValueError("price_krw must be an integer KRW amount for confirm_bid")
                final_price: int | None = price_krw
            else:
                final_price = (
                    price_krw
                    if isinstance(price_krw, int) and not isinstance(price_krw, bool)
                    else entry.price_krw
                )
            if final_price is None or final_price < 0:
                raise ValueError("No valid final price available for confirmation")
            channel = ChannelCode(entry.channel_code or "band")
            uow = LedgerUnitOfWork(runtime.db)
            evidence_lines = entry.evidence.splitlines()
            uow.record_sold_and_lock_channels(
                SoldTransitionCommand(
                    sku_id=entry.sku_id,
                    sold_channel=channel,
                    final_sold_price=final_price,
                    actor="mobile_web_command",
                    sold_account_id="default",
                    winning_listing_id=entry.listing_id,
                    sold_reference_url=next(
                        (part for part in evidence_lines if part.startswith("http")),
                        None,
                    ),
                    price_source="MOBILE_WEB_CONFIRMATION",
                    winning_bidder_name=(
                        evidence_lines[0] if entry.kind == "bid" and evidence_lines else ""
                    ),
                    winning_comment_text=(
                        evidence_lines[1]
                        if entry.kind == "bid" and len(evidence_lines) > 1
                        else ""
                    ),
                )
            )
            detail = f"판매 확정 ({final_price:,}원)"
        elif action_key == "hide":
            hide_fn = getattr(runtime, "hide_bunjang_skus", None)
            if callable(hide_fn) and entry.sku_id:
                try:
                    with self._acquire_channel_session_lock(store_id, "bunjang", "default"):
                        hide_fn([entry.sku_id])
                except Exception as exc:
                    logger.warning(
                        "예외 숨김 처리 중 번장 숨김 호출 경고 (%s): %s",
                        entry.sku_id,
                        exc,
                    )
            now_iso = now.isoformat(timespec="seconds")
            with runtime.db.write_transaction() as conn:
                if entry.listing_id:
                    conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = 'DELISTED',
                            error_detail = '',
                            updated_at = ?
                        WHERE listing_id = ?;
                        """,
                        (now_iso, entry.listing_id),
                    )
                if entry.job_id:
                    conn.execute(
                        """
                        UPDATE outbox_jobs
                        SET status = 'DONE',
                            lease_expires_at = NULL,
                            locked_by = NULL,
                            last_error = '',
                            updated_at = ?
                        WHERE job_id = ?;
                        """,
                        (now_iso, entry.job_id),
                    )
            detail = "연결 상품 숨김 및 예외 해제 완료"
        elif action_key == "dismiss":
            now_iso = now.isoformat(timespec="seconds")
            with runtime.db.write_transaction() as conn:
                if entry.listing_id:
                    conn.execute(
                        """
                        UPDATE channel_listings
                        SET listing_status = CASE
                                WHEN listing_status = 'RECONCILE_REQUIRED' THEN 'ACTIVE'
                                ELSE listing_status
                            END,
                            error_detail = '',
                            updated_at = ?
                        WHERE listing_id = ?;
                        """,
                        (now_iso, entry.listing_id),
                    )
                if entry.job_id:
                    conn.execute(
                        """
                        UPDATE outbox_jobs
                        SET status = 'DONE',
                            lease_expires_at = NULL,
                            locked_by = NULL,
                            last_error = '',
                            updated_at = ?
                        WHERE job_id = ?;
                        """,
                        (now_iso, entry.job_id),
                    )
                if entry.kind == "bid" and entry.sku_id:
                    conn.execute(
                        """
                        UPDATE band_rotation_state
                        SET highest_bid_krw = NULL,
                            winning_bidder_name = NULL,
                            winning_comment_text = NULL,
                            updated_at = ?
                        WHERE sku_id = ?;
                        """,
                        (now_iso, entry.sku_id),
                    )
            detail = "예외 항목 무시(해제) 완료"
        elif action_key == "requeue":
            if entry.job_id is None:
                raise ValueError("No outbox job_id available to requeue")
            OutboxRepository(runtime.db).requeue_for_reconcile(entry.job_id)
            detail = f"재시도 큐 복구 ({entry.job_id})"
        else:
            if not entry.reconcile_required or entry.channel_code is None:
                raise ValueError("Item is not eligible for release_unlisted")
            SkuRepository(runtime.db).release_unlisted_reconcile(
                entry.sku_id,
                ChannelCode(entry.channel_code),
                listing_id=entry.listing_id,
                job_id=entry.job_id,
                actor="mobile_web_command",
            )
            detail = "미등록 출고 보류 해제 완료"

        payload = {
            "action": action_key,
            "item_id": item_id,
            "sku_id": entry.sku_id,
            "ok": True,
            "detail": detail,
        }
        self._event_bus.publish("exception_resolved", store_id, payload)
        self.emit_store_mutation(store_id, f"exception_{action_key}", payload=payload)
        return payload


    def get_pickup_sold(
        self,
        store_id: str,
        *,
        channel: str = "band",
        period: str = "7d",
        target_date: str = "",
    ) -> dict[str, Any]:
        """Return sold items for mobile in-store pickup with photo URLs and buyer groups."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        return list_sold_pickup_items(
            runtime.db,
            store_id=store_id,
            channel=channel,
            period=period,
            target_date=target_date,
            captured_at=kst_now(),
        )

    def toggle_pickup_mark(
        self,
        store_id: str,
        *,
        channel_code: str,
        item_key: str,
        picked_up: bool,
    ) -> dict[str, Any]:
        """Persist mobile store pickup checkbox state and broadcast SSE update."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        result = set_pickup_mark(
            runtime.db,
            channel_code=channel_code,
            item_key=item_key,
            picked_up=bool(picked_up),
        )
        payload = {"store_id": store_id, **result}
        self._event_bus.publish("pickup_updated", store_id, payload)
        self.emit_store_mutation(store_id, "pickup_toggle", payload=payload)
        return payload

    def cancel_pickup_sale(
        self,
        store_id: str,
        *,
        channel_code: str = "band",
        item_key: str,
        sku_id: str = "",
        reason: str = "노쇼/판매불가",
    ) -> dict[str, Any]:
        """Record a mobile pickup sale cancellation, revert SKU state, and broadcast SSE."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        now_iso = kst_now().isoformat(timespec="seconds")
        with runtime.db.write_transaction() as conn:
            res = record_pickup_cancellation_on_conn(
                conn,
                channel_code=channel_code,
                item_key=item_key,
                sku_id=sku_id,
                reason=reason,
                cancelled_at=now_iso,
            )
        bunjang_unhidden = False
        bunjang_error = ""
        norm_sku = str(res.get("sku_id") or "").strip()
        unhide_fn = getattr(runtime, "set_bunjang_hidden_batch", None)
        if norm_sku and callable(unhide_fn):
            try:
                with self._acquire_channel_session_lock(store_id, "bunjang", "default"):
                    unhide_res = unhide_fn([norm_sku], hidden=False)
                bunjang_unhidden = bool(
                    isinstance(unhide_res, dict)
                    and (unhide_res.get("updated") or unhide_res.get("ok"))
                )
            except Exception as exc:
                bunjang_error = str(exc)
                logger.warning("cancel_pickup_sale bunjang unhide failed for %s: %s", norm_sku, exc)
        payload = {
            "store_id": store_id,
            **res,
            "bunjang_unhidden": bunjang_unhidden,
            "bunjang_error": bunjang_error,
        }
        self._event_bus.publish("pickup_updated", store_id, payload)
        self.emit_store_mutation(
            store_id,
            "pickup_cancel_sale",
            sku_id=norm_sku,
            payload=payload,
        )
        return payload

    def _consolidated_storage_db(self) -> Any:
        with self._lock:
            runtime = self._runtimes.get("damine") or next(iter(self._runtimes.values()), None)
        if runtime is None:
            raise KeyError("No store runtime available for consolidated marks")
        return runtime.db

    @staticmethod
    def _rewrite_consolidated_media_url(url: str, store_id: str) -> str:
        raw = str(url or "").strip()
        prefix = f"/api/stores/{store_id}/media/"
        if raw.startswith(prefix):
            return f"/api/consolidated/media/{store_id}/" + raw[len(prefix) :]
        return raw

    def get_consolidated_buyer_view(
        self,
        *,
        period: str = "7d",
        target_date: str = "",
    ) -> dict[str, Any]:
        """Return Band-only buyer-grouped view merging damine + ninety_nine with 2-stage status."""
        now = kst_now()
        with self._lock:
            store_runtimes = [
                (sid, self._runtimes[sid])
                for sid in ("damine", "ninety_nine")
                if sid in self._runtimes
            ]
        storage_db = self._consolidated_storage_db()
        nn_marks = read_consolidated_marks(storage_db, source_store="ninety_nine")

        merged_items: list[dict[str, Any]] = []
        for sid, runtime in store_runtimes:
            snap = list_sold_pickup_items(
                runtime.db,
                store_id=sid,
                channel="band",
                period=period,
                target_date=target_date,
                captured_at=now,
            )
            store_label = "다미네옷가게" if sid == "damine" else "나인티나인"
            for raw_item in snap.get("items") or []:
                item = dict(raw_item)
                item_key = str(item.get("item_key") or "").strip()
                item["source_store"] = sid
                item["store_label"] = store_label
                if item.get("thumbnail_url"):
                    item["thumbnail_url"] = self._rewrite_consolidated_media_url(
                        str(item["thumbnail_url"]), sid
                    )
                if isinstance(item.get("photo_urls"), list):
                    item["photo_urls"] = [
                        self._rewrite_consolidated_media_url(str(u), sid)
                        for u in item["photo_urls"]
                    ]
                if isinstance(item.get("photos"), list):
                    rewritten_photos = []
                    for entry in item["photos"]:
                        if isinstance(entry, str):
                            rewritten_photos.append(
                                self._rewrite_consolidated_media_url(entry, sid)
                            )
                        elif isinstance(entry, dict):
                            cp = dict(entry)
                            for k in ("thumb_url", "orig_url", "url"):
                                if cp.get(k):
                                    cp[k] = self._rewrite_consolidated_media_url(str(cp[k]), sid)
                            rewritten_photos.append(cp)
                        else:
                            rewritten_photos.append(entry)
                    item["photos"] = rewritten_photos
                is_cancelled = bool(item.get("cancelled"))
                if is_cancelled:
                    item["nn_picked_up"] = None
                    item["consolidated_picked_up"] = False
                    item["picked_up"] = False
                    item["display_stage"] = "cancelled"
                    item["can_toggle"] = False
                elif sid == "damine":
                    damine_done = bool(item.get("picked_up"))
                    item["nn_picked_up"] = None
                    item["consolidated_picked_up"] = damine_done
                    item["picked_up"] = damine_done
                    item["display_stage"] = "done" if damine_done else "ready"
                    item["can_toggle"] = True
                else:
                    nn_done = bool(item.get("picked_up"))
                    c_done = bool(nn_marks.get(item_key, False)) if nn_done else False
                    item["nn_picked_up"] = nn_done
                    item["consolidated_picked_up"] = c_done
                    item["picked_up"] = c_done
                    if not nn_done:
                        item["display_stage"] = "waiting_nn"
                        item["can_toggle"] = False
                    elif c_done:
                        item["display_stage"] = "done"
                        item["can_toggle"] = True
                    else:
                        item["display_stage"] = "ready"
                        item["can_toggle"] = True
                merged_items.append(item)

        stage_order = {"ready": 0, "waiting_nn": 1, "done": 2, "cancelled": 3}
        buckets: dict[str, list[dict[str, Any]]] = {}
        for it in merged_items:
            buyer = str(it.get("buyer_nickname") or "").strip() or "미확인 구매자"
            buckets.setdefault(buyer, []).append(it)

        groups: list[dict[str, Any]] = []
        for buyer, b_items in buckets.items():
            b_items.sort(
                key=lambda x: (
                    stage_order.get(str(x.get("display_stage") or "ready"), 9),
                    str(x.get("sold_at") or ""),
                ),
            )
            # Within same stage, newest sold_at first
            ready_list = sorted(
                [x for x in b_items if x["display_stage"] == "ready"],
                key=lambda x: str(x.get("sold_at") or ""),
                reverse=True,
            )
            wait_list = sorted(
                [x for x in b_items if x["display_stage"] == "waiting_nn"],
                key=lambda x: str(x.get("sold_at") or ""),
                reverse=True,
            )
            done_list = sorted(
                [x for x in b_items if x["display_stage"] == "done"],
                key=lambda x: str(x.get("sold_at") or ""),
                reverse=True,
            )
            cancel_list = sorted(
                [x for x in b_items if x["display_stage"] == "cancelled"],
                key=lambda x: str(x.get("sold_at") or ""),
                reverse=True,
            )
            ordered = ready_list + wait_list + done_list + cancel_list
            done_cnt = len(done_list)
            ready_cnt = len(ready_list)
            wait_cnt = len(wait_list)
            cancel_cnt = len(cancel_list)
            active_cnt = len(ordered) - cancel_cnt
            damine_cnt = sum(1 for x in ordered if x["source_store"] == "damine")
            nn_cnt = sum(1 for x in ordered if x["source_store"] == "ninety_nine")
            subtotal = sum(
                int(x.get("sold_price_krw") or 0)
                for x in ordered
                if x["display_stage"] != "cancelled"
            )
            latest_sold = max((str(x.get("sold_at") or "") for x in ordered), default="")
            groups.append(
                {
                    "buyer_nickname": buyer,
                    "item_count": len(ordered),
                    "active_count": active_cnt,
                    "cancelled_count": cancel_cnt,
                    "done_count": done_cnt,
                    "ready_count": ready_cnt,
                    "waiting_nn_count": wait_cnt,
                    "remaining_count": ready_cnt + wait_cnt,
                    "all_done": active_cnt > 0 and done_cnt == active_cnt,
                    "damine_count": damine_cnt,
                    "nn_count": nn_cnt,
                    "subtotal_krw": subtotal,
                    "latest_sold_at": latest_sold,
                    "items": ordered,
                }
            )

        incomplete = [g for g in groups if not g["all_done"]]
        complete = [g for g in groups if g["all_done"]]
        incomplete.sort(
            key=lambda g: (
                1 if g["ready_count"] > 0 else 0,
                str(g["latest_sold_at"]),
                g["item_count"],
            ),
            reverse=True,
        )
        complete.sort(
            key=lambda g: (str(g["latest_sold_at"]), g["item_count"]),
            reverse=True,
        )
        ordered_groups = incomplete + complete
        ordered_items = [it for g in ordered_groups for it in g["items"]]

        done_total = sum(1 for x in ordered_items if x["display_stage"] == "done")
        ready_total = sum(1 for x in ordered_items if x["display_stage"] == "ready")
        wait_total = sum(1 for x in ordered_items if x["display_stage"] == "waiting_nn")
        revenue_total = sum(
            int(x.get("sold_price_krw") or 0)
            for x in ordered_items
            if x["display_stage"] != "cancelled"
        )

        return {
            "channel": "band",
            "period": str(period or "7d").strip().lower(),
            "target_date": str(target_date or "").strip(),
            "captured_at": now.isoformat(),
            "total_count": len(ordered_items),
            "done_count": done_total,
            "ready_count": ready_total,
            "waiting_nn_count": wait_total,
            "buyer_count": len(ordered_groups),
            "total_revenue_krw": revenue_total,
            "buyer_groups": ordered_groups,
            "items": ordered_items,
        }

    def toggle_consolidated_pickup(
        self,
        *,
        source_store: str,
        item_key: str,
        picked_up: bool,
    ) -> dict[str, Any]:
        """Toggle pickup completion from the Consolidated Buyer View with 2-stage NN lock."""
        src = str(source_store or "").strip().lower()
        key = str(item_key or "").strip()
        if src not in ("damine", "ninety_nine"):
            raise ValueError(f"Unsupported source_store: {source_store!r}")
        if not key:
            raise ValueError("item_key is required")

        if src == "damine":
            res = self.toggle_pickup_mark(
                "damine",
                channel_code="band",
                item_key=key,
                picked_up=bool(picked_up),
            )
            return {
                **res,
                "source_store": "damine",
                "display_stage": "done" if res.get("picked_up") else "ready",
            }

        with self._lock:
            nn_runtime = self._runtimes.get("ninety_nine")
        if nn_runtime is None:
            raise KeyError("Unknown store_id: ninety_nine")

        nn_done = is_band_item_picked_up(nn_runtime.db, item_key=key)
        if not nn_done:
            raise PermissionError(
                "나인티나인 매장에서 아직 픽업 완료되지 않은 상품입니다. "
                "나인티 픽업 후 처리할 수 있습니다."
            )

        storage_db = self._consolidated_storage_db()
        res = set_consolidated_mark(
            storage_db,
            source_store="ninety_nine",
            item_key=key,
            picked_up=bool(picked_up),
        )
        payload = {
            **res,
            "store_id": "all",
            "display_stage": "done" if res.get("picked_up") else "ready",
        }
        self._event_bus.publish("pickup_updated", "all", payload)
        return payload

    def _resolve_media_roots(self, runtime: Any) -> list[Path]:
        roots: list[Path] = []
        storage = getattr(runtime, "storage", None)
        if storage is not None:
            for attr in (
                "app_root",
                "hot_media_root",
                "cold_archive_root",
                "hot_root",
                "cold_root",
                "data_root",
            ):
                val = getattr(storage, attr, None)
                if val:
                    roots.append(Path(val))
        db = getattr(runtime, "db", None)
        db_path = getattr(db, "db_path", None)
        if db_path:
            p = Path(db_path)
            if p.parent:
                roots.append(p.parent)
                if p.parent.parent:
                    roots.append(p.parent.parent)
        deduped: list[Path] = []
        seen: set[str] = set()
        for r in roots:
            key = str(r.resolve())
            if key not in seen:
                seen.add(key)
                deduped.append(r)
        return deduped

    def get_media_image(
        self,
        store_id: str,
        *,
        kind: str,
        entity_id: str,
        index: int = 0,
        size: str = "thumb",
        prefer_webp: bool = False,
    ) -> tuple[bytes, str]:
        """Serve resized thumbnail or original image bytes for a SKU or Band post."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        norm_kind = str(kind or "").strip().lower()
        mem_key = (store_id, norm_kind, entity_id, int(index), str(size or "thumb"), bool(prefer_webp))
        if str(size or "thumb").lower() == "thumb":
            with self._lock:
                mem_cache = getattr(self, "_entity_thumb_lru", None)
                if mem_cache is not None and mem_key in mem_cache:
                    val = mem_cache[mem_key]
                    mem_cache.move_to_end(mem_key)
                    return val
        allowed_roots = self._resolve_media_roots(runtime)
        candidate_paths: list[str] = []
        if norm_kind == "sku":
            slots = list_sku_media_candidates(runtime.db, entity_id)
            if not slots:
                paths = list_sku_media_files(runtime.db, entity_id)
                slots = [[p] for p in paths]
            if 0 <= index < len(slots):
                candidate_paths = slots[index]
        elif norm_kind == "band":
            paths = list_band_media_files(runtime.db, entity_id)
            if 0 <= index < len(paths):
                candidate_paths = [paths[index]]
            # Band learning thumbnails are shared across stores under the primary Hub data_root.
            with self._lock:
                other_runtimes = [rt for sid, rt in self._runtimes.items() if sid != store_id]
            for other_rt in other_runtimes:
                other_root = getattr(getattr(other_rt, "storage", None), "app_root", None)
                if other_root is not None:
                    resolved_other = Path(other_root).expanduser().resolve(strict=False)
                    if resolved_other not in allowed_roots:
                        allowed_roots.append(resolved_other)
        else:
            raise ValueError(f"Unsupported media kind: {kind!r}")

        mt = self._ensure_media_telemetry(store_id)
        with self._lock:
            mt["active_fetches"] = int(mt.get("active_fetches") or 0) + 1
        try:
            # Priority 1: Local synced file from Main PC (highest quality, zero network)
            safe_path: Path | None = None
            served_via = ""
            fresh_download = False
            for raw_cand in candidate_paths:
                safe_path = resolve_safe_media_path(raw_cand, allowed_roots)
                if safe_path is not None:
                    served_via = "main_pc"
                    break

            # Priority 2/3: Hub autonomous remote fetch & local cache (Band -> Bunjang CDN)
            if safe_path is None and allowed_roots:
                if norm_kind == "band":
                    remote_urls = list_band_remote_urls(runtime.db, entity_id)
                else:
                    remote_urls = list_sku_band_remote_urls(runtime.db, entity_id)
                    if not remote_urls:
                        remote_urls = list_sku_bunjang_remote_urls(runtime.db, entity_id)
                if remote_urls:
                    picked_url = (
                        remote_urls[index] if 0 <= index < len(remote_urls) else remote_urls[0]
                    )
                    hub_cache_dir = allowed_roots[0] / "media_vault" / "hub_fetched"
                    import hashlib as _hashlib
                    from urllib.parse import urlsplit as _urlsplit

                    _ext = Path(_urlsplit(str(picked_url or "").strip()).path).suffix.lower()
                    if _ext not in {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}:
                        _ext = ".jpg"
                    _raw_u = str(picked_url or "").strip().encode("utf-8")
                    _digest = _hashlib.sha256(_raw_u).hexdigest()[:32]
                    _expected = hub_cache_dir / f"{_digest}{_ext}"
                    existed_before = _expected.is_file()
                    safe_path = fetch_and_cache_remote_image(picked_url, hub_cache_dir)
                    if safe_path is not None:
                        served_via = "hub_fetched"
                        fresh_download = not existed_before

            now_hhmmss = kst_now().strftime("%H:%M:%S")
            if safe_path is None:
                with self._lock:
                    mt["missing_count"] = int(mt.get("missing_count") or 0) + 1
                    mt["last_source"] = "missing"
                    mt["last_at"] = now_hhmmss
                    mt["last_detail"] = f"사진 미확보 ({norm_kind}:{entity_id})"
                    mt["last_kind"] = norm_kind
                    mt["last_entity_id"] = entity_id
                logger.warning(
                    "Media not accessible: kind=%s id=%s idx=%s raw=%r roots=%s",
                    norm_kind,
                    entity_id,
                    index,
                    candidate_paths,
                    [str(r) for r in allowed_roots],
                )
                raise FileNotFoundError(
                    f"Media file not accessible: {norm_kind}/{entity_id}/{index}"
                )

            with self._lock:
                if served_via == "hub_fetched":
                    mt["hub_fetched_served"] = int(mt.get("hub_fetched_served") or 0) + 1
                    if fresh_download:
                        mt["hub_downloaded"] = int(mt.get("hub_downloaded") or 0) + 1
                    mt["last_source"] = "hub_fetched"
                    mt["last_detail"] = (
                        f"서버 자체 수집 완료 ({safe_path.name})"
                        if fresh_download
                        else f"서버 자체 캐시 서빙 ({safe_path.name})"
                    )
                else:
                    mt["main_pc_served"] = int(mt.get("main_pc_served") or 0) + 1
                    mt["last_source"] = "main_pc"
                    mt["last_detail"] = f"메인 PC 원본 서빙 ({safe_path.name})"
                mt["last_at"] = now_hhmmss
                mt["last_kind"] = norm_kind
                mt["last_entity_id"] = entity_id
            if served_via == "hub_fetched" and fresh_download:
                self._invalidate_media_count_cache(store_id)
                self._append_live_op(
                    source="media",
                    kind="hub_media_fetch",
                    message=f"서버 자체 사진 수집·저장 ({norm_kind}:{entity_id})",
                    store_id=store_id,
                )
            thumb_cache = (allowed_roots[0] / ".thumb_cache") if allowed_roots else None
            rendered = render_media_bytes(
                safe_path,
                size=size,
                cache_dir=thumb_cache,
                prefer_webp=prefer_webp,
            )
            if str(size or "thumb").lower() == "thumb":
                from collections import OrderedDict

                with self._lock:
                    mem_cache = getattr(self, "_entity_thumb_lru", None)
                    if mem_cache is None:
                        mem_cache = OrderedDict()
                        self._entity_thumb_lru = mem_cache
                    mem_cache[mem_key] = rendered
                    mem_cache.move_to_end(mem_key)
                    while len(mem_cache) > 256:
                        mem_cache.popitem(last=False)
            return rendered
        finally:
            with self._lock:
                mt["active_fetches"] = max(0, int(mt.get("active_fetches") or 0) - 1)

    def get_band_media_remote_fallback(
        self,
        store_id: str,
        *,
        band_pid: str,
        index: int = 0,
    ) -> str:
        """Return remote HTTPS thumbnail URL for a Band post when local file is not synced yet."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            return ""
        urls = list_band_remote_urls(runtime.db, band_pid)
        if not urls:
            return ""
        if 0 <= index < len(urls):
            return urls[index]
        return urls[0]


    def _default_band_scan_job(self, store_id: str) -> dict[str, Any]:
        return {
            "store_id": store_id,
            "status": "IDLE",
            "mode": "incremental",
            "progress_current": 0,
            "progress_total": 0,
            "progress_pct": 0,
            "message": "대기 중",
            "started_at": "",
            "finished_at": "",
            "result_summary": "",
            "error": "",
        }

    def _probe_band_accounts_uncached(
        self,
        runtime: Any,
    ) -> list[dict[str, Any]]:
        open_fn = getattr(runtime, "open_channel_login", None)
        slots = (("default", "밴드 계정 1"), ("slot2", "밴드 계정 2"))
        accounts: list[dict[str, Any]] = []
        for account_id, label in slots:
            status_text = "상태 미확인"
            connected = False
            if callable(open_fn):
                try:
                    raw = str(open_fn("band", f"status:{account_id}") or "").strip()
                    if raw:
                        status_text = raw
                        connected = (
                            (
                                "로그인됨" in raw
                                or "세션 유효" in raw
                                or "세션 저장" in raw
                                or "온디맨드" in raw
                            )
                            and ("미확인" not in raw)
                            and ("필요" not in raw)
                            and ("만료" not in raw)
                        )
                except Exception as exc:
                    status_text = f"확인 불가 ({exc})"
            accounts.append(
                {
                    "account_id": account_id,
                    "label": label,
                    "status": status_text,
                    "connected": connected,
                }
            )
        return accounts

    def _swr_cached_probe(
        self,
        *,
        cache: dict[str, tuple[float, Any]],
        refreshing: set[str],
        key: str,
        loader: Any,
        thread_prefix: str,
        fallback: Any,
        force_refresh: bool = False,
        ttl_sec: float = 30.0,
    ) -> Any:
        now = time.monotonic()
        with self._lock:
            cached = cache.get(key)
            if cached is not None and (now - cached[0]) < ttl_sec and not force_refresh:
                return cached[1]
            if not key:
                return fallback
            if key not in refreshing:
                refreshing.add(key)

                def _bg_probe() -> None:
                    try:
                        refreshed = loader()
                        with self._lock:
                            cache[key] = (time.monotonic(), refreshed)
                        self._event_bus.publish(
                            "ledger_changed",
                            key,
                            {
                                "store_id": key,
                                "action": f"{thread_prefix}_refreshed",
                                "cache_refresh": True,
                            },
                        )
                    except Exception as exc:
                        logger.debug(
                            "Background %s failed for %s: %s", thread_prefix, key, exc
                        )
                    finally:
                        with self._lock:
                            refreshing.discard(key)

                threading.Thread(
                    target=_bg_probe,
                    name=f"{thread_prefix}-{key}",
                    daemon=True,
                ).start()
            return cached[1] if cached is not None else fallback

    def _probe_band_accounts(
        self,
        runtime: Any,
        *,
        store_id: str = "",
        force_refresh: bool = False,
        ttl_sec: float = 30.0,
    ) -> list[dict[str, Any]]:
        result = self._swr_cached_probe(
            cache=self._band_probe_cache,
            refreshing=self._band_probe_refreshing,
            key=str(store_id or "").strip(),
            loader=lambda: self._probe_band_accounts_uncached(runtime),
            thread_prefix="nnos-band-probe",
            fallback=[
                {
                    "account_id": account_id,
                    "label": label,
                    "status": "warming",
                    "connected": False,
                }
                for account_id, label in (("default", "밴드 계정 1"), ("slot2", "밴드 계정 2"))
            ],
            force_refresh=force_refresh,
            ttl_sec=ttl_sec,
        )
        return [dict(a) for a in result]

    def get_band_accounts(
        self, store_id: str, *, refresh: bool = False
    ) -> dict[str, Any]:
        """Return the latest Band account status without waiting for Chrome probes."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        accounts = self._probe_band_accounts(
            runtime,
            store_id=store_id,
            force_refresh=refresh,
        )
        warming = any(str(account.get("status") or "") == "warming" for account in accounts)
        return {
            "store_id": store_id,
            "status": "warming" if warming else "ready",
            "accounts": accounts,
        }

    def _probe_bunjang_status_uncached(self, runtime: Any) -> tuple[bool, str]:
        open_fn = getattr(runtime, "open_channel_login", None)
        if not callable(open_fn):
            return False, ""
        try:
            raw_bj = str(open_fn("bunjang", "status:default") or "").strip()
            logged_in = bool(
                raw_bj
                and (
                    "로그인됨" in raw_bj
                    or "세션 유효" in raw_bj
                    or "세션 저장" in raw_bj
                    or "온디맨드" in raw_bj
                )
                and ("미확인" not in raw_bj)
                and ("필요" not in raw_bj)
                and ("만료" not in raw_bj)
            )
            return logged_in, raw_bj
        except Exception as exc:
            logger.debug("Bunjang session probe skipped: %s", exc)
            return False, ""

    def _probe_bunjang_status(
        self,
        runtime: Any,
        *,
        store_id: str,
        ttl_sec: float = 30.0,
    ) -> tuple[bool, str]:
        if not isinstance(getattr(self, "_bunjang_probe_cache", None), dict):
            self._bunjang_probe_cache = {}
        if not isinstance(getattr(self, "_bunjang_probe_refreshing", None), set):
            self._bunjang_probe_refreshing = set()
        return self._swr_cached_probe(
            cache=self._bunjang_probe_cache,
            refreshing=self._bunjang_probe_refreshing,
            key=str(store_id or "").strip(),
            loader=lambda: self._probe_bunjang_status_uncached(runtime),
            thread_prefix="nnos-bj-probe",
            fallback=(False, "warming"),
            ttl_sec=ttl_sec,
        )

    def _compute_media_inventory_counts(self, roots: list[Path]) -> dict[str, int]:
        vault_files = 0
        synced_files = 0
        hub_fetched_files = 0
        thumb_cache_files = 0
        if roots:
            vault_dir = roots[0] / "media_vault"
            if vault_dir.is_dir():
                try:
                    vault_files = sum(1 for p in vault_dir.iterdir() if p.is_file())
                except OSError:
                    pass
            synced_dir = roots[0] / "synced_media"
            if synced_dir.is_dir():
                try:
                    synced_files = sum(1 for p in synced_dir.rglob("*") if p.is_file())
                except OSError:
                    pass
            hub_dir = vault_dir / "hub_fetched"
            if hub_dir.is_dir():
                try:
                    hub_fetched_files = sum(1 for p in hub_dir.iterdir() if p.is_file())
                except OSError:
                    pass
            thumb_dir = roots[0] / ".thumb_cache"
            if thumb_dir.is_dir():
                try:
                    thumb_cache_files = sum(1 for p in thumb_dir.iterdir() if p.is_file())
                except OSError:
                    pass
        return {
            "vault_files": vault_files,
            "synced_files": synced_files,
            "main_pc_vault_files": vault_files + synced_files,
            "hub_fetched_files": hub_fetched_files,
            "thumb_cache_files": thumb_cache_files,
        }

    def _invalidate_media_count_cache(self, store_id: str) -> None:
        prefix = f"{store_id}:"
        with self._lock:
            dead = [k for k in self._media_count_cache if k.startswith(prefix)]
            for k in dead:
                self._media_count_cache.pop(k, None)

    def _get_cached_media_inventory_counts(
        self,
        store_id: str,
        roots: list[Path],
        *,
        ttl_sec: float = 90.0,
    ) -> dict[str, int]:
        key = f"{store_id}:{roots[0] if roots else ''}"
        now = time.monotonic()
        with self._lock:
            cached = self._media_count_cache.get(key)
            if cached is not None:
                if (now - cached[0]) < ttl_sec:
                    return dict(cached[1])
                if key not in self._media_count_refreshing:
                    self._media_count_refreshing.add(key)
                    roots_copy = list(roots)

                    def _bg_count() -> None:
                        try:
                            counts = self._compute_media_inventory_counts(roots_copy)
                            with self._lock:
                                self._media_count_cache[key] = (time.monotonic(), counts)
                        except Exception as exc:
                            logger.debug("Background media count failed for %s: %s", key, exc)
                        finally:
                            with self._lock:
                                self._media_count_refreshing.discard(key)

                    threading.Thread(
                        target=_bg_count,
                        name=f"nnos-media-count-{store_id}",
                        daemon=True,
                    ).start()
                return dict(cached[1])

        counts = self._compute_media_inventory_counts(roots)
        with self._lock:
            self._media_count_cache[key] = (time.monotonic(), counts)
        return dict(counts)

    def _build_storage_janitor(self) -> Any:
        from nnos.hub.storage_janitor import HubStorageJanitor

        store_roots: list[Path] = []
        with self._lock:
            runtimes = list(self._runtimes.values())
        for rt in runtimes:
            db_obj = getattr(rt, "db", None)
            db_path = getattr(db_obj, "db_path", None) or getattr(db_obj, "path", None)
            if db_path is not None and str(db_path) != ":memory:":
                p = Path(db_path)
                store_root = p.parent.parent if p.parent.name.lower() == "ledger" else p.parent
                store_roots.append(store_root)
        data_root = getattr(self, "_data_root", None)
        if data_root is None:
            data_root = store_roots[0].parent if store_roots else Path.cwd()
        return HubStorageJanitor(Path(data_root), store_roots=store_roots)

    def get_storage_status(self) -> dict[str, Any]:
        return self._build_storage_janitor().inspect()

    def run_storage_cleanup(self, *, dry_run: bool = False) -> dict[str, Any]:
        res = self._build_storage_janitor().cleanup(dry_run=dry_run)
        if not dry_run and int(res.get("removed_files") or 0) > 0:
            self._append_live_op(
                source="hub",
                kind="storage_cleanup",
                message=(
                    f"서버 디스크 정리 완료 · {res['removed_files']}개 파일 삭제 "
                    f"({res['freed_mb']} MB 확보 · 여유 {res['disk_free_gb']} GB)"
                ),
            )
        return res

    def _maybe_run_storage_janitor(self) -> dict[str, Any] | None:
        interval_sec = 6 * 3600.0
        now_mono = time.monotonic()
        last = float(getattr(self, "_last_storage_janitor_mono", 0.0) or 0.0)
        if last == 0.0 and (now_mono - self._started_at) < 180.0:
            return None
        if last > 0.0 and (now_mono - last) < interval_sec:
            return None
        with self._lock:
            active = getattr(self, "_janitor_thread", None)
            if active is not None and active.is_alive():
                return None
            self._last_storage_janitor_mono = now_mono

            def _bg() -> None:
                try:
                    self.run_storage_cleanup(dry_run=False)
                except Exception as exc:
                    logger.warning("Storage janitor background run failed: %s", exc)
                finally:
                    with self._lock:
                        self._janitor_thread = None

            t = threading.Thread(
                target=_bg,
                name="nnos-storage-janitor",
                daemon=True,
            )
            self._janitor_thread = t
            t.start()
        return {"started": True}

    def get_ai_usage_summary(self, store_id: str | None = None) -> dict[str, Any]:
        from nnos.ledger.ai_usage_summary import read_ai_usage_summary

        with self._lock:
            if store_id:
                rt = self._runtimes.get(store_id)
                if rt is None:
                    raise KeyError(f"Unknown store_id: {store_id}")
                targets = [(store_id, rt)]
            else:
                targets = list(self._runtimes.items())

        per_store: dict[str, dict[str, Any]] = {}
        totals: dict[str, dict[str, Any]] = {}
        for win in ("today", "last_7d", "last_30d"):
            totals[win] = {
                "calls": 0,
                "cache_hits": 0,
                "cache_hit_pct": 0.0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
                "cost_usd": 0.0,
                "cost_krw": 0,
            }
        cache_totals = {
            "response_cache_entries": 0,
            "response_cache_hits": 0,
            "vision_cache_entries": 0,
        }
        for sid, rt in targets:
            db = getattr(rt, "db", None)
            if db is None:
                continue
            with db.read_connection() as conn:
                snap = read_ai_usage_summary(conn)
            per_store[sid] = snap
            for win in ("today", "last_7d", "last_30d"):
                src_w = snap.get(win) or {}
                dst_w = totals[win]
                dst_w["calls"] += int(src_w.get("calls") or 0)
                dst_w["cache_hits"] += int(src_w.get("cache_hits") or 0)
                dst_w["prompt_tokens"] += int(src_w.get("prompt_tokens") or 0)
                dst_w["completion_tokens"] += int(src_w.get("completion_tokens") or 0)
                dst_w["total_tokens"] += int(src_w.get("total_tokens") or 0)
                dst_w["cost_usd"] = round(
                    dst_w["cost_usd"] + float(src_w.get("cost_usd") or 0.0), 4
                )
                dst_w["cost_krw"] += int(src_w.get("cost_krw") or 0)
            cs = snap.get("cache_stats") or {}
            cache_totals["response_cache_entries"] += int(cs.get("response_cache_entries") or 0)
            cache_totals["response_cache_hits"] += int(cs.get("response_cache_hits") or 0)
            cache_totals["vision_cache_entries"] += int(cs.get("vision_cache_entries") or 0)

        for win in ("today", "last_7d", "last_30d"):
            c = totals[win]["calls"]
            totals[win]["cache_hit_pct"] = (
                round((totals[win]["cache_hits"] / c) * 100.0, 1) if c > 0 else 0.0
            )

        return {
            "captured_at": kst_now().isoformat(timespec="seconds"),
            "store_id": store_id or "all",
            **totals,
            "cache_stats": cache_totals,
            "stores": per_store,
        }

    def get_build_id(self) -> str:
        """Return short git commit SHA for client cache/version mismatch detection."""
        if self._cached_build_id is not None:
            return self._cached_build_id
        build_id = "dev"
        try:
            import subprocess as _subprocess

            repo_root = Path(__file__).resolve().parents[3]
            res = _subprocess.run(
                ["git", "rev-parse", "--short", "HEAD"],
                cwd=str(repo_root),
                capture_output=True,
                text=True,
                timeout=2.0,
                check=False,
            )
            if res.returncode == 0 and res.stdout.strip():
                build_id = res.stdout.strip()
        except Exception:
            pass
        self._cached_build_id = build_id
        return build_id

    def get_band_scan_status(self, store_id: str) -> dict[str, Any]:
        """Return current or last Band scan job status for ``store_id``."""
        with self._lock:
            if store_id not in self._runtimes:
                raise KeyError(f"Unknown store_id: {store_id}")
            job = self._band_scan_jobs.get(store_id)
            return dict(job) if job is not None else self._default_band_scan_job(store_id)

    def get_band_overview(self, store_id: str, *, limit: int = 40) -> dict[str, Any]:
        """Return Band monitor snapshot (active/reserved/sold), login status, and scan job."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        snapshot = read_band_monitor_snapshot(
            runtime.db,
            store_id=store_id,
            captured_at=kst_now(),
            limit_per_bucket=limit,
        )
        accounts = self._probe_band_accounts(runtime, store_id=store_id)
        if any(str(acc.get("status") or "") == "warming" for acc in accounts):
            accounts = self._probe_band_accounts_uncached(runtime)
            with self._lock:
                self._band_probe_cache[store_id] = (time.monotonic(), list(accounts))
        snapshot["accounts"] = accounts
        snapshot["scan_job"] = self.get_band_scan_status(store_id)
        from nnos.ledger.store_snapshot import read_store_snapshot

        with runtime.db.read_connection() as conn:
            ssot = read_store_snapshot(conn, now=kst_now())
        snapshot["store_snapshot"] = {
            "band_active": ssot.band_active,
            "band_reserved": ssot.band_reserved,
            "band_sold": ssot.band_sold,
            "band_last_synced_at": ssot.band_last_synced_at,
            "both": ssot.both,
            "band_only": 0,
            "unlinked_band_posts": ssot.unlinked_band_posts,
        }
        return snapshot

    def resolve_unconfirmed_band_post(
        self,
        store_id: str,
        band_pid: str,
        *,
        action: str,
        buyer_nickname: str = "",
        sold_price_krw: int | None = None,
    ) -> dict[str, Any]:
        """Confirm an unconfirmed Band bid into SOLD ledger (no Band comment) or dismiss it."""
        from nnos.ledger.mobile_band_repo import resolve_unconfirmed_band_post as _resolve_band

        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        res = _resolve_band(
            runtime.db,
            band_pid=band_pid,
            action=action,
            buyer_nickname=buyer_nickname,
            sold_price_krw=sold_price_krw,
        )
        payload = {"store_id": store_id, **res}
        self._event_bus.publish("band_updated", store_id, payload)
        if res.get("post_status") == "SOLD":
            self._event_bus.publish("pickup_updated", store_id, payload)
        self.emit_store_mutation(store_id, f"band_unconfirmed_{action}", payload=payload)
        return payload

    def start_band_scan(
        self,
        store_id: str,
        *,
        mode: str = "incremental",
        days: int = 3,
    ) -> dict[str, Any]:
        """Trigger a background Band scan with real-time SSE progress updates."""
        norm_mode = str(mode or "incremental").strip().lower()
        if norm_mode not in {"incremental", "full", "reconcile"}:
            raise ValueError(f"Unsupported band scan mode: {mode!r}")
        scan_days = max(1, min(30, int(days)))

        with self._lock:
            runtime = self._runtimes.get(store_id)
            if runtime is None:
                raise KeyError(f"Unknown store_id: {store_id}")
            if is_damine_lockout_now(store_id) or is_damine_lockout_window_kst():
                job = {
                    **self._default_band_scan_job(store_id),
                    "status": "SKIPPED_LOCKOUT",
                    "mode": norm_mode,
                    "message": "다미네 21:00/21:30 마감 락아웃 보호 구간입니다.",
                    "finished_at": kst_now().isoformat(timespec="seconds"),
                }
                self._band_scan_jobs[store_id] = job
                return dict(job)
            existing = self._band_scan_jobs.get(store_id)
            if existing is not None and existing.get("status") == "RUNNING":
                return dict(existing)

            job = {
                "store_id": store_id,
                "status": "RUNNING",
                "mode": norm_mode,
                "progress_current": 0,
                "progress_total": 100,
                "progress_pct": 5,
                "message": "밴드 스캔 시작 중...",
                "started_at": kst_now().isoformat(timespec="seconds"),
                "finished_at": "",
                "result_summary": "",
                "error": "",
            }
            self._band_scan_jobs[store_id] = job

        self._event_bus.publish("band_scan_progress", store_id, dict(job))
        self._append_live_op(
            source="band",
            kind="band_scan_start",
            message=f"밴드 스캔 시작 ({norm_mode}, {scan_days}일)",
            store_id=store_id,
        )

        def _on_progress(current: int, total: int, message: str) -> None:
            tot = max(1, int(total or 0))
            cur = max(0, int(current or 0))
            pct = min(99, max(5, int(round((cur / tot) * 100))))
            with self._lock:
                state = self._band_scan_jobs.get(store_id)
                if state is None:
                    return
                state["progress_current"] = cur
                state["progress_total"] = tot
                state["progress_pct"] = pct
                state["message"] = str(message or "밴드 스캔 진행 중...")
                snap = dict(state)
            self._event_bus.publish("band_scan_progress", store_id, snap)

        def _worker() -> None:
            from contextlib import ExitStack

            from nnos.channels.band.shell_band.band_session import suppress_band_tab_pruning

            _scan_stack = ExitStack()
            try:
                _scan_stack.enter_context(suppress_band_tab_pruning())
                _scan_stack.enter_context(
                    self._acquire_channel_session_lock(store_id, "band", "default")
                )
                _scan_stack.enter_context(
                    self._acquire_channel_session_lock(store_id, "band", "slot2")
                )
                summary = ""
                if norm_mode == "reconcile":
                    fn = getattr(runtime, "reconcile_band_sales_and_hide_bunjang", None)
                    if not callable(fn):
                        raise RuntimeError("밴드 판매확정·번장숨김 서비스가 연결되지 않았습니다.")
                    res = fn(progress_callback=_on_progress)
                    if isinstance(res, dict):
                        sold_n = int(res.get("sold_count", res.get("confirmed_count", 0)) or 0)
                        hid_n = int(res.get("hidden_count", 0) or 0)
                        summary = f"판매확정 {sold_n}건 · 번장 숨김 {hid_n}건"
                    else:
                        summary = "밴드 판매확정·번장숨김 동기화 완료"
                else:
                    if norm_mode == "full":
                        fn = getattr(runtime, "import_band_30d_ledger", None)
                        if not callable(fn):
                            fn = getattr(runtime, "import_band_incremental_ledger", None)
                    else:
                        fn = getattr(runtime, "import_band_incremental_ledger", None)
                        if not callable(fn):
                            fn = getattr(runtime, "import_band_30d_ledger", None)
                    if callable(fn):
                        try:
                            res = fn(
                                days=scan_days,
                                background=True,
                                progress_callback=_on_progress,
                            )
                        except TypeError:
                            res = fn(days=scan_days, background=True)
                        data = res if isinstance(res, dict) else {}
                        total = int(data.get("total_posts", 0) or 0)
                        matched = int(data.get("matched_skus", 0) or 0)
                        sold_synced = int(data.get("band_sold_synced", 0) or 0)
                        summary = (
                            f"밴드 {scan_days}일 스캔 {total}건 · "
                            f"매칭 {matched}건 · 판매승격 {sold_synced}건"
                        )
                    else:
                        res = self.trigger_gear(store_id, gear_id="band_incremental_sync")
                        summary = str(res.get("summary") or res.get("detail") or "밴드 스캔 완료")

                ssot_reconcile = self._reconcile_band_ledger_ssot(runtime)

                with self._lock:
                    state = self._band_scan_jobs[store_id]
                    state["status"] = "COMPLETED"
                    state["progress_pct"] = 100
                    state["message"] = summary or "밴드 스캔 완료"
                    state["result_summary"] = summary or "밴드 스캔 완료"
                    state["ssot_reconcile"] = ssot_reconcile
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("band_scan_finished", store_id, snap)
                self.emit_store_mutation(store_id, f"band_scan_{norm_mode}", payload=snap)
            except Exception as exc:
                logger.exception("Mobile Band scan failed for store=%s", store_id)
                with self._lock:
                    state = self._band_scan_jobs[store_id]
                    state["status"] = "FAILED"
                    state["error"] = str(exc)
                    state["message"] = f"스캔 실패: {exc}"
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("band_scan_finished", store_id, snap)
            finally:
                _scan_stack.close()

        threading.Thread(
            target=_worker,
            name=f"nnos-band-scan-{store_id}",
            daemon=True,
        ).start()
        return dict(job)


    def _default_rotation_job(self, store_id: str) -> dict[str, Any]:
        return {
            "store_id": store_id,
            "status": "IDLE",
            "requested_count": 0,
            "queued_count": 0,
            "failed_count": 0,
            "progress_current": 0,
            "progress_total": 0,
            "progress_pct": 0,
            "message": "대기 중",
            "started_at": "",
            "finished_at": "",
            "result_summary": "",
            "error": "",
        }

    def get_rotation_publish_status(self, store_id: str) -> dict[str, Any]:
        """Return current or last mobile Band rotation publish job state."""
        with self._lock:
            if store_id not in self._runtimes:
                raise KeyError(f"Unknown store_id: {store_id}")
            job = self._rotation_jobs.get(store_id)
            return dict(job) if job is not None else self._default_rotation_job(store_id)

    @staticmethod
    def _find_matching_main_feed_card(
        page: Any,
        title_query: str,
        *,
        max_scrolls: int = 4,
    ) -> tuple[Any | None, str, dict[str, Any]]:
        """Structurally locate the newest post card matching ``title_query`` on BAND main feed."""
        needle = str(title_query or "").strip()

        # Wait up to ~8s for BAND main-feed post cards (each has '표정짓기' / '댓글쓰기').
        for _ in range(16):
            try:
                ready = page.evaluate(
                    """() => {
                        const txt = (document.body && document.body.innerText) || '';
                        return txt.includes('표정짓기') || txt.includes('댓글쓰기');
                    }"""
                )
                if ready:
                    break
            except Exception:
                break
            try:
                page.wait_for_timeout(500)
            except Exception:
                break

        last_info: dict[str, Any] = {}
        for _scroll_idx in range(max(1, max_scrolls)):
            try:
                info = page.evaluate(
                    """(query) => {
                        const q = String(query || '').trim().toLowerCase();
                        document.querySelectorAll('[data-nnos-target-card]').forEach(
                            el => el.removeAttribute('data-nnos-target-card')
                        );
                        // Every BAND main-feed post card has a '표정짓기' action control.
                        const anchors = Array.from(
                            document.querySelectorAll('button, a, span, div')
                        ).filter(el => {
                            if (el.children.length > 3) return false;
                            const t = (el.innerText || '').trim();
                            return t === '표정짓기';
                        });

                        const cards = [];
                        const seen = new Set();
                        for (const anchor of anchors) {
                            let cur = anchor.parentElement;
                            let best = null;
                            let depth = 0;
                            while (cur && cur !== document.body && depth < 12) {
                                const txt = (cur.innerText || '');
                                const reactionCount = (txt.match(/표정짓기/g) || []).length;
                                if (reactionCount > 1) break;
                                if (txt.includes('표정짓기') && txt.includes('댓글쓰기')) {
                                    best = cur;
                                }
                                cur = cur.parentElement;
                                depth += 1;
                            }
                            if (best && !seen.has(best)) {
                                seen.add(best);
                                cards.push(best);
                            }
                        }

                        const samples = [];
                        let matchedIndex = -1;
                        let cardUrl = '';
                        for (let i = 0; i < cards.length; i++) {
                            const card = cards[i];
                            const txt = (card.innerText || '').replace(/\\s+/g, ' ').trim();
                            if (samples.length < 5 && txt) samples.push(txt.slice(0, 100));
                            if (matchedIndex === -1 && (!q || txt.toLowerCase().includes(q))) {
                                card.setAttribute('data-nnos-target-card', '1');
                                matchedIndex = i;
                                const link = card.querySelector('a[href*="/post/"]');
                                if (link && link.href) cardUrl = link.href;
                            }
                        }
                        return {
                            matched: matchedIndex >= 0,
                            matched_index: matchedIndex,
                            card_url: cardUrl,
                            card_count: cards.length,
                            sample_card_texts: samples,
                            current_url: location.href,
                            page_title: document.title || '',
                            body_snippet: ((document.body && document.body.innerText) || '')
                                .replace(/\\s+/g, ' ')
                                .trim()
                                .slice(0, 260),
                        };
                    }""",
                    needle,
                )
            except Exception as exc:
                last_info = {"eval_error": f"{type(exc).__name__}: {exc}"}
                break

            if isinstance(info, dict):
                last_info = info
                if info.get("matched"):
                    loc = page.locator('[data-nnos-target-card="1"]')
                    if loc.count() > 0:
                        return loc.first, str(info.get("card_url") or ""), info
            try:
                page.evaluate("window.scrollBy(0, 1200)")
                page.wait_for_timeout(700)
            except Exception:
                break

        return None, "", last_info

    def test_damine_winner_mention(
        self,
        store_id: str,
        *,
        post_url: str = "",
        title_query: str = "Test",
        buyer_nickname: str = "",
        winning_price_krw: int | None = None,
        dry_run: bool = False,
        require_mention_tag: bool = True,
        skip_if_already_posted: bool = False,
        allow_seller_bids: bool = True,
    ) -> dict[str, Any]:
        """Run a single-post winner @mention test on Damine's main all-posts feed (Account 1)."""
        from nnos.channels.band.shell_band.band_accounts import BandAccounts
        from nnos.channels.band.shell_band.band_session import acquire_band_page
        from nnos.channels.band.shell_band.band_winner_mention import (
            DAMINE_MAIN_FEED_URL,
            WinnerMentionTarget,
            assert_damine_leader_scope,
            expand_all_card_comments,
            extract_live_winner_from_scope,
            post_winner_mention_comment,
            post_winner_mention_in_card,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        if is_damine_lockout_now(store_id):
            return {
                "ok": False,
                "status": "SKIPPED_LOCKOUT",
                "error": "다미네 21:00/21:30 마감 락아웃 보호 구간입니다.",
            }

        band_root = self._resolve_store_band_root(store_id)
        accounts_store = BandAccounts(band_root)
        loaded_accounts = accounts_store.load()
        account = next((item for item in loaded_accounts if item.id == "default"), None)
        if account is None:
            raise RuntimeError("다미네 밴드 계정 1(default) 프로필을 찾을 수 없습니다.")
        seller_identities = [
            str(item.identity or "").strip()
            for item in loaded_accounts
            if str(item.identity or "").strip()
        ]

        session = accounts_store.session(account)
        explicit_url = str(post_url or "").strip()
        nick = str(buyer_nickname or "").strip().lstrip("@")
        price = int(winning_price_krw) if winning_price_krw is not None else 0
        live_winner: dict[str, Any] = {}

        from playwright.sync_api import sync_playwright

        with (
            self._acquire_channel_session_lock(store_id, "band", "default"),
            session.on_demand(background=True) as state,
            sync_playwright() as playwright,
        ):
            if not state.get("connected"):
                raise RuntimeError("다미네 밴드 계정 1 전용 Chrome 연결을 확인하지 못했습니다.")
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            try:
                page = acquire_band_page(
                    browser.contexts[0],
                    explicit_url or DAMINE_MAIN_FEED_URL,
                )
                page.set_default_timeout(15_000)

                if explicit_url:
                    page.goto(explicit_url, wait_until="domcontentloaded")
                    try:
                        page.wait_for_selector(
                            '[data-viewname="DPostCommentMainView"], textarea, button:has-text("댓글쓰기")',
                            timeout=6500,
                        )
                    except Exception:
                        pass
                    try:
                        page.wait_for_timeout(700)
                    except Exception:
                        pass
                    try:
                        expand_all_card_comments(page, page)
                    except Exception:
                        pass
                    if not nick or price <= 0:
                        live_winner = extract_live_winner_from_scope(
                            page,
                            seller_identities=seller_identities,
                            allow_seller_bids=bool(allow_seller_bids),
                        )
                        if not nick:
                            nick = str(live_winner.get("buyer_nickname") or "").strip()
                        if price <= 0:
                            price = int(live_winner.get("winning_price_krw") or 0)
                    if not nick or price <= 0:
                        return {
                            "ok": True,
                            "status": "SKIPPED",
                            "post_url": explicit_url,
                            "buyer_nickname": nick,
                            "winning_price_krw": price,
                            "error": "유효한 입찰 댓글이 없어 건너뛰었습니다.",
                            "live_winner": live_winner,
                        }
                    target = WinnerMentionTarget(
                        post_uid=explicit_url.rstrip("/").rsplit("/", 1)[-1],
                        post_url=explicit_url,
                        title=title_query or "단건 테스트",
                        buyer_nickname=nick,
                        winning_price_krw=price,
                    )
                    result = post_winner_mention_comment(
                        page,
                        target,
                        require_mention_tag=bool(require_mention_tag),
                        dry_run=bool(dry_run),
                        skip_if_already_posted=bool(skip_if_already_posted),
                        seller_identities=seller_identities,
                        already_loaded=True,
                        max_attempts=3,
                    )
                else:
                    # Always operate on BAND's main all-posts feed (not /my/post).
                    page.goto(DAMINE_MAIN_FEED_URL, wait_until="domcontentloaded")
                    try:
                        page.wait_for_timeout(1200)
                    except Exception:
                        pass
                    card, card_url, feed_diag = self._find_matching_main_feed_card(
                        page, title_query
                    )
                    if card is None:
                        snippet = str(feed_diag.get("body_snippet") or "")
                        if (
                            ("회원가입" in snippet and "로그인" in snippet)
                            or "멤버만 볼 수 있습니다" in snippet
                        ):
                            return {
                                "ok": False,
                                "status": "AUTH_REQUIRED",
                                "error": (
                                    "다미네 계정 1 밴드 로그인이 풀려 있습니다. "
                                    "24시간 서버 PC에서 계정 1을 1회 로그인해 주세요."
                                ),
                                "diagnostics": feed_diag,
                            }
                        return {
                            "ok": False,
                            "status": "FAILED",
                            "error": (
                                f"밴드 메인 전체글에서 '{title_query}' 게시물을 찾지 못했습니다."
                            ),
                            "diagnostics": feed_diag,
                        }

                    # Expand compact comment previews and load-more buttons before parsing.
                    expand_all_card_comments(page, card)

                    if not nick or price <= 0:
                        live_winner = extract_live_winner_from_scope(
                            card,
                            seller_identities=seller_identities,
                            allow_seller_bids=bool(allow_seller_bids),
                        )
                        if not nick:
                            nick = str(live_winner.get("buyer_nickname") or "").strip()
                        if price <= 0:
                            price = int(live_winner.get("winning_price_krw") or 0)

                    resolved_url = card_url or DAMINE_MAIN_FEED_URL
                    if not nick or price <= 0:
                        return {
                            "ok": True,
                            "status": "SKIPPED",
                            "post_url": resolved_url,
                            "buyer_nickname": nick,
                            "winning_price_krw": price,
                            "error": "유효한 입찰 댓글이 없어 건너뛰었습니다.",
                            "live_winner": live_winner,
                            "diagnostics": feed_diag,
                        }

                    target = WinnerMentionTarget(
                        post_uid=resolved_url.rstrip("/").rsplit("/", 1)[-1],
                        post_url=resolved_url,
                        title=title_query or "단건 테스트",
                        buyer_nickname=nick,
                        winning_price_krw=price,
                    )
                    result = post_winner_mention_in_card(
                        page,
                        card,
                        target,
                        require_mention_tag=bool(require_mention_tag),
                        dry_run=bool(dry_run),
                        skip_if_already_posted=bool(skip_if_already_posted),
                        seller_identities=seller_identities,
                    )
            finally:
                browser.close()

        ok = result.status in {"POSTED", "DRY_RUN", "SKIPPED"}
        payload: dict[str, Any] = {
            "ok": ok,
            "status": result.status,
            "post_url": result.post_url,
            "buyer_nickname": result.buyer_nickname,
            "winning_price_krw": result.winning_price_krw,
            "amount_token": result.amount_token,
            "comment_text": result.comment_text,
            "mention_selected": result.mention_selected,
            "error": result.error,
            "diagnostics": result.diagnostics,
            "live_winner": live_winner,
        }
        self._append_live_op(
            source="band",
            kind="damine_winner_mention_test",
            message=(
                f"다미네 낙찰 댓글 테스트 [{result.status}] "
                f"{result.comment_text or result.buyer_nickname}"
            ),
            store_id=store_id,
        )
        return payload

    def get_rotation_candidates(
        self,
        store_id: str,
        *,
        sort_by: str = "ai",
        limit: int = 200,
        search: str = "",
        include_unlisted: bool = True,
        include_photos: bool = True,
    ) -> dict[str, Any]:
        """Return Band rotation candidates using Legacy OS tiering, sold guards, and pricing."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        pricers = getattr(self, "_band_pricers", None)
        if pricers is None:
            pricers = {}
            self._band_pricers = pricers
        pricer = pricers.get(store_id)
        if pricer is None:
            from nnos.intelligence.band_market_pricer import BandLearnedPricer

            pricer = BandLearnedPricer(runtime.db)
            pricers[store_id] = pricer
        data = list_bunjang_rotation_candidates(
            runtime.db,
            store_id=store_id,
            sort_by=sort_by,
            limit=limit,
            search=search,
            include_unlisted=include_unlisted,
            include_photos=include_photos,
            pricer=pricer,
            captured_at=kst_now(),
        )
        data["damine_lockout"] = is_damine_lockout_now(store_id)
        data["publish_job"] = self.get_rotation_publish_status(store_id)
        return data

    def update_rotation_start_prices(
        self,
        store_id: str,
        *,
        sku_ids: list[str],
        start_price_krw: int | None = None,
        discount_pct: float | None = None,
    ) -> dict[str, Any]:
        """Update or reset Band starting prices for selected rotation SKUs and notify UI."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        clean_ids = list(
            dict.fromkeys(str(s).strip() for s in (sku_ids or []) if str(s or "").strip())
        )
        if not clean_ids:
            raise ValueError("최소 1개 이상의 상품을 선택해 주세요.")
        updated = update_skus_band_start_price(
            runtime.db,
            clean_ids,
            start_price_krw=start_price_krw,
            discount_pct=discount_pct,
        )
        self.emit_store_mutation(
            store_id,
            "rotation_start_price_updated",
            sku_id=clean_ids[0] if len(clean_ids) == 1 else None,
            payload={
                "updated_count": updated,
                "start_price_krw": start_price_krw,
                "discount_pct": discount_pct,
            },
        )
        return {
            "ok": True,
            "store_id": store_id,
            "updated_count": updated,
            "start_price_krw": start_price_krw,
            "discount_pct": discount_pct,
        }

    def start_rotation_publish(
        self,
        store_id: str,
        *,
        sku_ids: list[str],
        schedule_date: str = "",
        start_time: str = "10:00",
        interval_minutes: int = 0,
        start_price_krw: int | None = None,
        account_mode: str = "both",
    ) -> dict[str, Any]:
        """Start background Bunjang -> Band Chrome CDP reservation publish with SSE progress."""
        cleaned_ids = list(
            dict.fromkeys(str(s).strip() for s in (sku_ids or []) if str(s or "").strip())
        )
        if not cleaned_ids:
            raise ValueError("최소 1개 이상의 상품을 선택해 주세요.")
        if len(cleaned_ids) > 60:
            raise ValueError("한 번에 최대 60개까지 예약 발행할 수 있습니다.")

        norm_acct = str(account_mode or "both").strip().lower()
        if norm_acct == "both":
            band_accounts: tuple[str, ...] = ("default", "slot2")
        elif norm_acct in {"default", "slot2"}:
            band_accounts = (norm_acct,)
        else:
            raise ValueError(f"Unsupported account_mode: {account_mode!r}")

        interval = 0
        start_h, start_m = 10, 0
        raw_time = str(start_time or "10:00").strip()
        if ":" in raw_time:
            parts_t = raw_time.split(":", 1)
            start_h = max(0, min(23, int(parts_t[0])))
            start_m = max(0, min(59, int(parts_t[1])))

        price_override = (
            int(start_price_krw)
            if start_price_krw is not None and int(start_price_krw) > 0
            else None
        )

        with self._lock:
            runtime = self._runtimes.get(store_id)
            if runtime is None:
                raise KeyError(f"Unknown store_id: {store_id}")
            if is_damine_lockout_now(store_id) or is_damine_lockout_window_kst():
                job = {
                    **self._default_rotation_job(store_id),
                    "status": "SKIPPED_LOCKOUT",
                    "requested_count": len(cleaned_ids),
                    "message": "다미네 21:00 마감 / 22:00 비상 열기 락아웃 보호 구간입니다.",
                    "finished_at": kst_now().isoformat(timespec="seconds"),
                }
                self._rotation_jobs[store_id] = job
                return dict(job)
            existing = self._rotation_jobs.get(store_id)
            if existing is not None and existing.get("status") == "RUNNING":
                return dict(existing)

            job = {
                "store_id": store_id,
                "status": "RUNNING",
                "requested_count": len(cleaned_ids),
                "queued_count": 0,
                "failed_count": 0,
                "progress_current": 0,
                "progress_total": len(cleaned_ids),
                "progress_pct": 5,
                "message": f"밴드 예약 발행 준비 중 ({len(cleaned_ids)}건)...",
                "started_at": kst_now().isoformat(timespec="seconds"),
                "finished_at": "",
                "result_summary": "",
                "error": "",
            }
            self._rotation_jobs[store_id] = job

        self._event_bus.publish("band_rotation_progress", store_id, dict(job))

        def _on_progress(current: int, total: int, message: str) -> None:
            tot = max(1, len(cleaned_ids))
            cur = min(tot, max(0, int(current or 0)))
            pct = min(99, max(5, int(round((cur / tot) * 100))))
            with self._lock:
                state = self._rotation_jobs.get(store_id)
                if state is None:
                    return
                state["progress_current"] = cur
                state["progress_total"] = tot
                state["progress_pct"] = pct
                state["message"] = str(message or f"예약 발행 진행 중 ({cur}/{tot})")
                snap = dict(state)
            self._event_bus.publish("band_rotation_progress", store_id, snap)

        def _worker() -> None:
            try:
                if price_override is not None:
                    update_skus_band_start_price(runtime.db, cleaned_ids, price_override)

                enqueue_fn = getattr(runtime, "enqueue_band_channeling_reservations", None)
                if not callable(enqueue_fn):
                    raise RuntimeError("밴드 예약 발행 서비스가 연결되지 않았습니다.")

                policy = None
                try:
                    from nnos.services.cashflow_models import CashflowPolicy

                    policy = CashflowPolicy(
                        band_accounts=band_accounts,
                        band_start_hour_kst=start_h,
                        band_start_minute_kst=start_m,
                        band_interval_minutes=interval,
                        band_schedule_date_kst=str(schedule_date or "").strip() or None,
                        band_price_override_krw=price_override,
                    )
                except Exception:
                    policy = None

                from contextlib import ExitStack

                def _run_wave(wave_sku_ids: list[str]) -> dict[str, Any]:
                    with ExitStack() as lock_stack:
                        for acct_id in band_accounts:
                            lock_stack.enter_context(
                                self._acquire_channel_session_lock(store_id, "band", acct_id)
                            )
                        res = enqueue_fn(
                            wave_sku_ids,
                            policy=policy,
                            direct_shell=True,
                            allow_excluded=True,
                            progress_callback=_on_progress,
                        )
                    return res if isinstance(res, dict) else {}

                data = _run_wave(cleaned_ids)
                total_queued_entries: list[dict[str, str]] = [
                    {
                        "sku_id": str(q.get("sku_id") or ""),
                        "account_id": str(q.get("account_id") or "default"),
                    }
                    for q in (data.get("queued") or ())[:60]
                    if isinstance(q, dict)
                ]
                succeeded_ids: set[str] = {
                    q["sku_id"] for q in total_queued_entries if q["sku_id"]
                }
                latest_failed_map: dict[str, str] = {}
                for entry in data.get("failed") or ():
                    if isinstance(entry, dict):
                        sid_f = str(entry.get("sku_id") or "").strip()
                        err_f = str(entry.get("error") or entry.get("reason") or "").strip()
                        if sid_f and sid_f not in succeeded_ids:
                            latest_failed_map[sid_f] = err_f or "밴드 예약 실패"

                def _is_retryable_failure(err_text: str) -> bool:
                    low = str(err_text or "").lower()
                    if any(
                        tok in low
                        for tok in (
                            "로그인",
                            "인증",
                            "auth.band.us",
                            "락아웃",
                            "판매완료",
                            "찾을 수 없",
                        )
                    ):
                        return False
                    return True

                for wave_idx, backoff_sec in enumerate((3.0, 6.0), start=1):
                    retry_ids = [
                        sid_f
                        for sid_f, err_f in latest_failed_map.items()
                        if sid_f not in succeeded_ids and _is_retryable_failure(err_f)
                    ]
                    if not retry_ids:
                        break
                    if is_damine_lockout_now(store_id) or is_damine_lockout_window_kst():
                        break
                    _on_progress(
                        len(succeeded_ids),
                        len(cleaned_ids),
                        f"실패 {len(retry_ids)}건 자동 재시도 준비 중 ({wave_idx}/2회차)...",
                    )
                    time.sleep(backoff_sec)
                    wave_data = _run_wave(retry_ids)
                    for q in (wave_data.get("queued") or ())[:60]:
                        if isinstance(q, dict):
                            q_sid = str(q.get("sku_id") or "").strip()
                            if q_sid and q_sid not in succeeded_ids:
                                succeeded_ids.add(q_sid)
                                total_queued_entries.append(
                                    {
                                        "sku_id": q_sid,
                                        "account_id": str(q.get("account_id") or "default"),
                                    }
                                )
                                latest_failed_map.pop(q_sid, None)
                    for entry in wave_data.get("failed") or ():
                        if isinstance(entry, dict):
                            sid_f = str(entry.get("sku_id") or "").strip()
                            err_f = str(entry.get("error") or entry.get("reason") or "").strip()
                            if sid_f and sid_f not in succeeded_ids:
                                latest_failed_map[sid_f] = err_f or latest_failed_map.get(sid_f, "밴드 예약 실패")

                queued_cnt = len(total_queued_entries)
                failed_entries = [
                    {"sku_id": sid_f, "error": err_f}
                    for sid_f, err_f in latest_failed_map.items()
                    if sid_f not in succeeded_ids
                ]
                failed_cnt = len(failed_entries)
                raw_rejected = list(data.get("skipped_ineligible") or ()) + list(
                    data.get("blocked") or ()
                )
                rejected_entries = [
                    {
                        "sku_id": str(entry.get("sku_id") or ""),
                        "error": str(
                            entry.get("reason") or entry.get("error") or "밴드 예약 대상 제외"
                        ).strip(),
                    }
                    if isinstance(entry, dict)
                    else {"sku_id": "", "error": str(entry).strip()}
                    for entry in raw_rejected
                    if not isinstance(entry, dict) or str(entry.get("sku_id") or "") not in succeeded_ids
                ]
                combined_failed = failed_entries + rejected_entries
                raw_messages = data.get("messages") or ()
                msg_entries = [
                    str(m).strip()
                    for m in (raw_messages if isinstance(raw_messages, (list, tuple)) else ())[:20]
                    if str(m).strip()
                ]
                queued_entries = total_queued_entries
                first_reason = next(
                    (e["error"] for e in combined_failed if e.get("error")),
                    msg_entries[0] if msg_entries else "",
                )
                rejected_zero = queued_cnt == 0 and (failed_cnt > 0 or len(rejected_entries) > 0)
                if rejected_zero:
                    job_status = "FAILED"
                    eff_failed_cnt = max(failed_cnt, len(combined_failed))
                    err_msg = first_reason or "예약 가능한 상품이 없습니다."
                    summary = f"밴드 예약 발행 실패: {err_msg[:120]}"
                else:
                    job_status = "COMPLETED"
                    eff_failed_cnt = failed_cnt
                    err_msg = first_reason if failed_cnt > 0 else ""
                    summary = (
                        f"밴드 예약 발행 완료: 성공 {queued_cnt}건"
                        + (f" · 실패 {failed_cnt}건" if failed_cnt > 0 else "")
                        + (f" · 제외 {len(rejected_entries)}건" if rejected_entries else "")
                        + (
                            f" ({first_reason[:120]})"
                            if first_reason and (failed_cnt > 0 or rejected_entries)
                            else ""
                        )
                    )

                ssot_reconcile = self._reconcile_band_ledger_ssot(runtime)

                with self._lock:
                    state = self._rotation_jobs[store_id]
                    state["status"] = job_status
                    state["queued_count"] = queued_cnt
                    state["failed_count"] = eff_failed_cnt
                    state["failed"] = combined_failed
                    state["messages"] = msg_entries
                    state["queued"] = queued_entries
                    state["error"] = err_msg
                    state["progress_current"] = len(cleaned_ids)
                    state["progress_pct"] = 100
                    state["message"] = summary
                    state["result_summary"] = summary
                    state["ssot_reconcile"] = ssot_reconcile
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("band_rotation_finished", store_id, snap)
                self.emit_store_mutation(store_id, "band_rotation_publish", payload=snap)
            except Exception as exc:
                logger.exception("Mobile Band rotation publish failed for store=%s", store_id)
                with self._lock:
                    state = self._rotation_jobs[store_id]
                    state["status"] = "FAILED"
                    state["error"] = str(exc)
                    state["message"] = f"예약 발행 실패: {exc}"
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("band_rotation_finished", store_id, snap)

        threading.Thread(
            target=_worker,
            name=f"nnos-band-rotation-{store_id}",
            daemon=True,
        ).start()
        return dict(job)



    @staticmethod
    def _default_bunjang_publish_job(store_id: str) -> dict[str, Any]:
        return {
            "store_id": store_id,
            "status": "IDLE",
            "mode": "instant",
            "requested_count": 0,
            "progress_current": 0,
            "progress_total": 0,
            "progress_pct": 0,
            "message": "",
            "started_at": "",
            "finished_at": "",
            "result_summary": "",
            "error": "",
        }


    @staticmethod
    def _default_bunjang_sync_job(store_id: str) -> dict[str, Any]:
        return {
            "store_id": store_id,
            "status": "IDLE",
            "message": "",
            "started_at": "",
            "finished_at": "",
            "result_summary": "",
            "error": "",
        }

    def get_bunjang_sync_status(self, store_id: str) -> dict[str, Any]:
        with self._lock:
            if store_id not in self._runtimes:
                raise KeyError(f"Unknown store_id: {store_id}")
            job = self._bunjang_sync_jobs.get(store_id)
            return dict(job) if job is not None else self._default_bunjang_sync_job(store_id)

    def start_bunjang_full_sync(
        self,
        store_id: str,
        *,
        mode: str = "full",
        days: int = 30,
    ) -> dict[str, Any]:
        """Run Bunjang sync/maintenance on the 24h Server PC under session lock."""
        norm_mode = str(mode or "full").strip().lower()
        if norm_mode not in {
            "full",
            "sold_30d",
            "sold",
            "live",
            "push_dirty",
            "queue",
            "cleanup_grace",
        }:
            raise ValueError(f"Unsupported bunjang sync mode: {mode!r}")
        days_clamped = max(1, min(365, int(days or 30)))
        mode_labels = {
            "full": f"서버 PC 번개장터 전체 동기화 ({days_clamped}일 판매완료 포함) 진행 중...",
            "sold_30d": f"서버 PC 번개장터 {days_clamped}일 판매완료 동기화 진행 중...",
            "sold": f"서버 PC 번개장터 {days_clamped}일 판매완료 동기화 진행 중...",
            "live": "서버 PC 번개장터 활성/숨김 목록 동기화 진행 중...",
            "push_dirty": "서버 PC 번개장터 수정 미반영 일괄 반영 중...",
            "queue": "서버 PC 번개장터 등록대기열 동기화 중...",
            "cleanup_grace": "서버 PC 밴드 판매완료 번장 유예 정리 중...",
        }
        with self._lock:
            runtime = self._runtimes.get(store_id)
            if runtime is None:
                raise KeyError(f"Unknown store_id: {store_id}")
            existing = self._bunjang_sync_jobs.get(store_id)
            if existing is not None and existing.get("status") == "RUNNING":
                return dict(existing)
            job = {
                "store_id": store_id,
                "mode": norm_mode,
                "days": days_clamped,
                "status": "RUNNING",
                "message": mode_labels[norm_mode],
                "started_at": kst_now().isoformat(timespec="seconds"),
                "finished_at": "",
                "result_summary": "",
                "result": {},
                "error": "",
            }
            self._bunjang_sync_jobs[store_id] = job

        self._event_bus.publish("bunjang_sync_progress", store_id, dict(job))
        logger.info("Server PC Bunjang sync (%s) started for store=%s", norm_mode, store_id)
        self._append_live_op(
            source="bunjang",
            kind=f"bunjang_sync_start_{norm_mode}",
            message=mode_labels[norm_mode],
            store_id=store_id,
        )

        def _worker() -> None:
            parts_summary: list[str] = []
            result_payload: dict[str, Any] = {"mode": norm_mode, "days": days_clamped}
            try:
                with self._acquire_channel_session_lock(store_id, "bunjang", "default"):
                    if norm_mode in {"full", "live"}:
                        live_fn = getattr(runtime, "sync_bunjang_live_listings", None)
                        if callable(live_fn):
                            live_res = live_fn()
                            result_payload["live"] = live_res
                            if isinstance(live_res, dict):
                                cnt = live_res.get(
                                    "total",
                                    live_res.get("synced", live_res.get("updated", "OK")),
                                )
                                parts_summary.append(f"활성/숨김 동기화 완료 ({cnt})")
                            elif live_res:
                                parts_summary.append(str(live_res))
                    if norm_mode in {"full", "sold_30d", "sold"}:
                        import_fn = getattr(runtime, "import_bunjang_sold_orders", None)
                        if callable(import_fn):
                            imp_res = import_fn(days=days_clamped)
                            result_payload["sold_orders"] = imp_res
                            if isinstance(imp_res, dict):
                                tot = int(
                                    imp_res.get("total_fetched")
                                    or imp_res.get("total")
                                    or (
                                        int(imp_res.get("updated_existing") or 0)
                                        + int(imp_res.get("imported_new") or 0)
                                        + int(imp_res.get("skipped_already_sold") or 0)
                                    )
                                )
                                upd = int(imp_res.get("updated_existing") or 0)
                                imp_new = int(imp_res.get("imported_new") or 0)
                                parts_summary.append(
                                    f"번장 {days_clamped}일 판매완료 {tot}건 수집 "
                                    f"(신규 {imp_new} · 반영 {upd})"
                                )
                            elif imp_res:
                                parts_summary.append(str(imp_res))
                        sold_fn = getattr(runtime, "run_bunjang_sync_sold", None)
                        if callable(sold_fn):
                            sold_res = sold_fn()
                            result_payload["sold_sync"] = sold_res
                            if isinstance(sold_res, dict):
                                newly = int(sold_res.get("newly_sold_count") or 0)
                                pages = int(sold_res.get("scanned_pages") or 0)
                                parts_summary.append(
                                    f"판매페이지 스캔 {pages}p · 신규판매 {newly}건"
                                )
                            elif sold_res:
                                parts_summary.append(str(sold_res))
                    elif norm_mode == "push_dirty":
                        fn = getattr(runtime, "push_all_dirty_bunjang_updates", None)
                        if callable(fn):
                            res = fn()
                            result_payload["push_dirty"] = res
                            parts_summary.append(f"수정 미반영 일괄 반영 완료 ({res})")
                    elif norm_mode == "queue":
                        fn = getattr(runtime, "sync_bunjang_registration_queue", None)
                        if callable(fn):
                            res = fn()
                            result_payload["queue"] = res
                            parts_summary.append(f"등록대기열 동기화 완료 ({res})")
                    elif norm_mode == "cleanup_grace":
                        fn = getattr(runtime, "cleanup_band_sold_bunjang_after_grace", None)
                        if callable(fn):
                            res = fn()
                            result_payload["cleanup_grace"] = res
                            parts_summary.append(f"유예 정리 완료 ({res})")

                summary = " · ".join(parts_summary) or f"번개장터 동기화 완료 ({norm_mode})"
                with self._lock:
                    state = self._bunjang_sync_jobs[store_id]
                    state["status"] = "COMPLETED"
                    state["message"] = summary
                    state["result_summary"] = summary
                    state["result"] = result_payload
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                logger.info(
                    "Server PC Bunjang sync (%s) completed for store=%s: %s",
                    norm_mode,
                    store_id,
                    summary,
                )
                self._append_live_op(
                    source="bunjang",
                    kind=f"bunjang_sync_{norm_mode}",
                    message=summary,
                    store_id=store_id,
                )
                self._event_bus.publish("bunjang_sync_finished", store_id, snap)
                self.emit_store_mutation(store_id, f"bunjang_sync_{norm_mode}", payload=snap)
            except Exception as exc:
                logger.exception(
                    "Server PC Bunjang sync (%s) failed for store=%s",
                    norm_mode,
                    store_id,
                )
                with self._lock:
                    state = self._bunjang_sync_jobs[store_id]
                    state["status"] = "FAILED"
                    state["error"] = str(exc)
                    state["message"] = f"번개장터 동기화 실패: {exc}"
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("bunjang_sync_finished", store_id, snap)

        threading.Thread(
            target=_worker,
            name=f"nnos-bunjang-sync-{norm_mode}-{store_id}",
            daemon=True,
        ).start()
        return dict(job)

    def run_bunjang_remote_action(
        self,
        store_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Execute a targeted Bunjang CDP action on the 24h Server PC under session lock."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
            if runtime is None:
                raise KeyError(f"Unknown store_id: {store_id}")
        act = str(action or "").strip().lower()
        body = dict(payload or {})
        sku_ids = [
            str(s).strip()
            for s in (body.get("sku_ids") or ())
            if str(s or "").strip()
        ]
        with self._acquire_channel_session_lock(store_id, "bunjang", "default"):
            if act == "hide_skus":
                fn = getattr(runtime, "hide_bunjang_skus", None)
                if not callable(fn):
                    raise RuntimeError("hide_bunjang_skus is unavailable on Server PC")
                res = fn(sku_ids)
            elif act == "set_hidden_batch":
                fn = getattr(runtime, "set_bunjang_hidden_batch", None)
                if not callable(fn):
                    raise RuntimeError("set_bunjang_hidden_batch is unavailable on Server PC")
                res = fn(sku_ids, hidden=bool(body.get("hidden", True)))
            elif act == "delete_remote":
                fn = getattr(runtime, "delete_bunjang_remote_and_ledger", None)
                if not callable(fn):
                    raise RuntimeError(
                        "delete_bunjang_remote_and_ledger is unavailable on Server PC"
                    )
                res = fn(sku_ids)
            elif act == "push_updates":
                fn = getattr(runtime, "push_bunjang_updates", None)
                if not callable(fn):
                    raise RuntimeError("push_bunjang_updates is unavailable on Server PC")
                res = fn(sku_ids)
            elif act == "reconcile_sold_band":
                fn = getattr(runtime, "reconcile_bunjang_sold_against_band", None)
                if not callable(fn):
                    raise RuntimeError(
                        "reconcile_bunjang_sold_against_band is unavailable on Server PC"
                    )
                res = fn()
            elif act == "enqueue_band_solo":
                fn = getattr(runtime, "enqueue_band_solo_reservations", None)
                if not callable(fn):
                    raise RuntimeError(
                        "enqueue_band_solo_reservations is unavailable on Server PC"
                    )
                res = fn(sku_ids)
            elif act == "apply_optimization_proposals":
                fn = getattr(runtime, "apply_approved_optimization_proposals", None)
                if not callable(fn):
                    raise RuntimeError(
                        "apply_approved_optimization_proposals is unavailable on Server PC"
                    )
                res = fn()
            elif act == "approve_band_disposal":
                fn = getattr(runtime, "approve_band_disposal_reservations", None)
                if not callable(fn):
                    raise RuntimeError(
                        "approve_band_disposal_reservations is unavailable on Server PC"
                    )
                res = fn()
            else:
                raise ValueError(f"Unsupported bunjang remote action: {action!r}")
        self._append_live_op(
            source="bunjang",
            kind=f"bunjang_action_{act}",
            message=f"번개장터 원격 작업({act}) 완료 ({len(sku_ids)}건)",
            store_id=store_id,
        )
        self.emit_store_mutation(
            store_id,
            f"bunjang_action_{act}",
            payload={"action": act, "count": len(sku_ids)},
        )
        return {"ok": True, "action": act, "result": res}

    def reconcile_bunjang_from_remote(
        self,
        store_id: str,
        *,
        sku_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        """Align non-dirty SKU title/price with live Bunjang remote metadata."""
        from nnos.domain.entities import generate_id

        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        clean_filter = {str(s).strip() for s in (sku_ids or []) if str(s or "").strip()}
        ts = kst_now().isoformat()
        updated_ids: list[str] = []
        with runtime.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT sku_id, state, title, base_list_price_krw, attributes_json
                FROM skus
                WHERE state NOT IN ('SOLD', 'LIQUIDATED');
                """
            ).fetchall()
            for r in rows:
                sid = str(r["sku_id"])
                if clean_filter and sid not in clean_filter:
                    continue
                try:
                    attrs = json.loads(str(r["attributes_json"] or "{}"))
                    if not isinstance(attrs, dict):
                        attrs = {}
                except Exception:
                    attrs = {}
                if attrs.get("bunjang_sync_dirty") or attrs.get("bunjang_remote_absent"):
                    continue
                r_title = str(attrs.get("bunjang_remote_title") or "").strip()
                try:
                    r_price = int(attrs.get("bunjang_remote_price_krw") or 0)
                except (TypeError, ValueError):
                    r_price = 0
                cur_title = str(r["title"] or "")
                cur_price = int(r["base_list_price_krw"] or 0)
                new_title = r_title if r_title and r_title != cur_title else cur_title
                new_price = r_price if r_price > 0 and r_price != cur_price else cur_price
                if new_title == cur_title and new_price == cur_price:
                    continue
                conn.execute(
                    """
                    UPDATE skus
                    SET title = ?,
                        base_list_price_krw = ?,
                        lock_version = lock_version + 1,
                        updated_at = ?
                    WHERE sku_id = ?;
                    """,
                    (new_title, new_price, ts, sid),
                )
                conn.execute(
                    """
                    INSERT INTO sku_events (
                        event_id, sku_id, from_state, to_state,
                        event_type, actor, correlation_id, payload_json, created_at
                    ) VALUES (?, ?, ?, ?, 'SKU_EDITED', 'bunjang_reconcile', ?, ?, ?);
                    """,
                    (
                        generate_id("evt"),
                        sid,
                        str(r["state"]),
                        str(r["state"]),
                        generate_id("bjrec"),
                        json.dumps(
                            {
                                "source": "bunjang_remote",
                                "old_title": cur_title,
                                "new_title": new_title,
                                "old_price_krw": cur_price,
                                "new_price_krw": new_price,
                            },
                            ensure_ascii=False,
                        ),
                        ts,
                    ),
                )
                updated_ids.append(sid)
        if updated_ids:
            self.emit_store_mutation(
                store_id,
                "ledger_changed",
                payload={"action": "bunjang_reconcile_from_remote", "count": len(updated_ids)},
            )
        return {"ok": True, "store_id": store_id, "updated_count": len(updated_ids)}

    def archive_absent_or_pending_skus(
        self,
        store_id: str,
        *,
        sku_ids: list[str] | None = None,
        include_pending: bool = False,
    ) -> dict[str, Any]:
        """Archive remote-absent ghost SKUs or stale ANALYZED pending SKUs as LIQUIDATED."""
        from nnos.domain.entities import generate_id

        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        clean_filter = {str(s).strip() for s in (sku_ids or []) if str(s or "").strip()}
        ts = kst_now().isoformat()
        archived_ids: list[str] = []
        with runtime.db.write_transaction() as conn:
            rows = conn.execute(
                """
                SELECT sku_id, state, attributes_json
                FROM skus
                WHERE state NOT IN ('SOLD', 'LIQUIDATED');
                """
            ).fetchall()
            for r in rows:
                sid = str(r["sku_id"])
                st = str(r["state"] or "").upper()
                try:
                    attrs = json.loads(str(r["attributes_json"] or "{}"))
                    if not isinstance(attrs, dict):
                        attrs = {}
                except Exception:
                    attrs = {}
                is_absent = bool(attrs.get("bunjang_remote_absent"))
                is_pending = st in {"SOURCED", "PHOTOGRAPHED", "ANALYZED", "DRAFT"}
                if clean_filter:
                    if sid not in clean_filter:
                        continue
                elif not (is_absent or (include_pending and is_pending)):
                    continue
                conn.execute(
                    """
                    UPDATE skus
                    SET state = 'LIQUIDATED',
                        lock_version = lock_version + 1,
                        updated_at = ?
                    WHERE sku_id = ?;
                    """,
                    (ts, sid),
                )
                conn.execute(
                    """
                    UPDATE channel_listings
                    SET listing_status = 'DELISTED',
                        updated_at = ?
                    WHERE sku_id = ?
                      AND listing_status IN ('ACTIVE', 'DRAFT', 'RECONCILE_REQUIRED', 'RESERVED');
                    """,
                    (ts, sid),
                )
                conn.execute(
                    """
                    INSERT INTO sku_events (
                        event_id, sku_id, from_state, to_state,
                        event_type, actor, correlation_id, payload_json, created_at
                    ) VALUES (?, ?, ?, 'LIQUIDATED', 'SKU_LIQUIDATED', 'bunjang_reconcile', ?, ?, ?);
                    """,
                    (
                        generate_id("evt"),
                        sid,
                        st,
                        generate_id("bjarch"),
                        json.dumps(
                            {"reason": "bunjang_absent_or_pending_archive", "was_absent": is_absent},
                            ensure_ascii=False,
                        ),
                        ts,
                    ),
                )
                archived_ids.append(sid)
        if archived_ids:
            self.emit_store_mutation(
                store_id,
                "ledger_changed",
                payload={"action": "bunjang_archive_absent", "count": len(archived_ids)},
            )
        return {"ok": True, "store_id": store_id, "archived_count": len(archived_ids)}


    def get_bunjang_publish_status(self, store_id: str) -> dict[str, Any]:
        """Return current or last Server-PC Bunjang publish job status for ``store_id``."""
        with self._lock:
            if store_id not in self._runtimes:
                raise KeyError(f"Unknown store_id: {store_id}")
            job = self._bunjang_publish_jobs.get(store_id)
            return dict(job) if job is not None else self._default_bunjang_publish_job(store_id)

    def start_bunjang_publish(
        self,
        store_id: str,
        *,
        sku_ids: list[str],
        mode: str = "instant",
        batch_size: int = 50,
        submit: bool = True,
    ) -> dict[str, Any]:
        """Execute Bunjang instant/batch upload on the 24h Server PC under session lock."""
        cleaned_ids = list(
            dict.fromkeys(str(s).strip() for s in (sku_ids or []) if str(s or "").strip())
        )
        if not cleaned_ids:
            raise ValueError("최소 1개 이상의 상품을 선택해 주세요.")
        norm_mode = str(mode or "instant").strip().lower()
        if norm_mode not in {"instant", "batch"}:
            raise ValueError(f"Unsupported bunjang publish mode: {mode!r}")
        chunk_size = max(1, min(100, int(batch_size or 50)))

        with self._lock:
            runtime = self._runtimes.get(store_id)
            if runtime is None:
                raise KeyError(f"Unknown store_id: {store_id}")
            existing = self._bunjang_publish_jobs.get(store_id)
            if existing is not None and existing.get("status") == "RUNNING":
                return dict(existing)
            job = {
                "store_id": store_id,
                "status": "RUNNING",
                "mode": norm_mode,
                "requested_count": len(cleaned_ids),
                "progress_current": 0,
                "progress_total": len(cleaned_ids),
                "progress_pct": 5,
                "message": (
                    f"서버 PC 번개장터 {'즉시' if norm_mode == 'instant' else '일괄'}"
                    f" 등록 준비 중 ({len(cleaned_ids)}건)..."
                ),
                "started_at": kst_now().isoformat(timespec="seconds"),
                "finished_at": "",
                "result_summary": "",
                "error": "",
            }
            self._bunjang_publish_jobs[store_id] = job

        self._event_bus.publish("bunjang_publish_progress", store_id, dict(job))

        def _on_progress(current: int, total: int, message: str) -> None:
            tot = max(1, int(total or len(cleaned_ids)))
            cur = max(0, int(current or 0))
            pct = min(99, max(5, int(round((cur / tot) * 100))))
            with self._lock:
                state = self._bunjang_publish_jobs.get(store_id)
                if state is None:
                    return
                state["progress_current"] = cur
                state["progress_total"] = tot
                state["progress_pct"] = pct
                state["message"] = str(message or f"번개장터 등록 진행 중 ({cur}/{tot})")
                snap = dict(state)
            self._event_bus.publish("bunjang_publish_progress", store_id, snap)

        def _worker() -> None:
            try:
                with self._acquire_channel_session_lock(store_id, "bunjang", "default"):
                    if norm_mode == "instant":
                        fn = getattr(runtime, "publish_bunjang_instant", None)
                        if not callable(fn):
                            raise RuntimeError("번개장터 즉시 등록 서비스가 연결되지 않았습니다.")
                        summary = str(
                            fn(
                                cleaned_ids,
                                submit=bool(submit),
                                progress_callback=_on_progress,
                            )
                            or ""
                        ).strip()
                    else:
                        fn = getattr(runtime, "publish_bunjang_batch", None)
                        if not callable(fn):
                            raise RuntimeError("번개장터 일괄 등록 서비스가 연결되지 않았습니다.")
                        summary = str(
                            fn(
                                cleaned_ids,
                                batch_size=chunk_size,
                                submit=bool(submit),
                                progress_callback=_on_progress,
                            )
                            or ""
                        ).strip()
                with self._lock:
                    state = self._bunjang_publish_jobs[store_id]
                    state["status"] = "COMPLETED"
                    state["progress_current"] = len(cleaned_ids)
                    state["progress_pct"] = 100
                    state["message"] = summary or f"번개장터 등록 완료 ({len(cleaned_ids)}건)"
                    state["result_summary"] = state["message"]
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("bunjang_publish_finished", store_id, snap)
                self.emit_store_mutation(store_id, "bunjang_publish", payload=snap)
            except Exception as exc:
                logger.exception("Server PC Bunjang publish failed for store=%s", store_id)
                with self._lock:
                    state = self._bunjang_publish_jobs[store_id]
                    state["status"] = "FAILED"
                    state["error"] = str(exc)
                    state["message"] = f"번개장터 등록 실패: {exc}"
                    state["finished_at"] = kst_now().isoformat(timespec="seconds")
                    snap = dict(state)
                self._event_bus.publish("bunjang_publish_finished", store_id, snap)

        threading.Thread(
            target=_worker,
            name=f"nnos-bunjang-publish-{store_id}",
            daemon=True,
        ).start()
        return dict(job)


    def sync_upsert_sku(self, store_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        """Apply a SKU/listing update pushed from the Main PC workstation and broadcast SSE."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        result = upsert_sku_from_workstation(runtime.db, payload)
        sku_label = str(result.get("sku_id") or payload.get("sku_id") or "").strip()
        self._record_workstation_activity(
            store_id,
            "sku_sync",
            f"메인 PC 상품 동기화 ({sku_label or store_id})",
        )
        event_payload = {"store_id": store_id, **result}
        self._event_bus.publish("sku_synced", store_id, event_payload)
        self.emit_store_mutation(
            store_id,
            "sku_synced",
            sku_id=str(event_payload.get("sku_id") or ""),
            payload=event_payload,
        )
        return event_payload

    def sync_upsert_band_posts(
        self,
        store_id: str,
        band_posts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Apply band_ledger_posts updates pushed from the Main PC and broadcast SSE."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        result = upsert_band_posts_from_workstation(runtime.db, band_posts)
        applied = int(result.get("applied") or 0)
        if applied > 0:
            self._record_workstation_activity(
                store_id,
                "band_sync",
                f"메인 PC 밴드 장부 동기화 ({applied}건)",
            )
            event_payload = {"store_id": store_id, **result}
            self._event_bus.publish("band_posts_synced", store_id, event_payload)
            self.emit_store_mutation(store_id, "band_posts_synced", payload=event_payload)
            return event_payload
        return {"store_id": store_id, "applied": 0}

    def sync_check_missing_media(
        self,
        store_id: str,
        filenames: list[str],
    ) -> dict[str, Any]:
        """Return filenames from ``filenames`` that do not yet exist in store media_vault."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        roots = self._resolve_media_roots(runtime)
        existing: set[str] = set()
        for root in roots:
            vault_dir = root / "media_vault"
            if vault_dir.is_dir():
                try:
                    for entry in vault_dir.iterdir():
                        if entry.is_file():
                            existing.add(entry.name.lower())
                except OSError as exc:
                    logger.debug(
                        "Ignored %s in sync_check_missing_media: %s",
                        type(exc).__name__, exc,
                    )
        missing: list[str] = []
        seen: set[str] = set()
        for raw in filenames[:5000]:
            fname = Path(str(raw or "").replace("\\", "/")).name.strip()
            if not fname or Path(fname).suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
                continue
            key = fname.lower()
            if key in seen:
                continue
            seen.add(key)
            safe_key = re.sub(r"[^A-Za-z0-9_.-]+", "_", fname).lower()
            if key not in existing and safe_key not in existing:
                missing.append(fname)
        self._record_workstation_activity(
            store_id,
            "media_check",
            f"메인 PC 사진 대조 · 누락 {len(missing)}장 / 보유 {len(seen) - len(missing)}장",
            log_feed=len(missing) > 0,
        )
        return {
            "store_id": store_id,
            "exists": bool(seen) and not missing,
            "missing": missing,
            "missing_count": len(missing),
            "existing_count": len(seen) - len(missing),
        }

    def sync_upload_media(
        self,
        store_id: str,
        *,
        sku_id: str,
        filename: str,
        content_b64: str,
        sort_order: int = 0,
        shot_type: str = "FRONT",
        media_role: str = "STUDIO_SHADOW",
        is_primary: bool = True,
        media_id: str = "",
        target_folder: str = "",
    ) -> dict[str, Any]:
        """Store an uploaded photo from Main PC under store root and register in sku_media."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        clean_sku = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(sku_id or "").strip())
        if not clean_sku:
            raise ValueError("sku_id is required")
        orig_name = Path(str(filename or "photo.jpg")).name
        ext = Path(orig_name).suffix.lower() or ".jpg"
        if ext not in ALLOWED_IMAGE_EXTENSIONS:
            raise ValueError(f"Unsupported image extension: {ext!r}")
        raw_bytes = base64.b64decode(str(content_b64 or "").encode("ascii"), validate=True)
        if not raw_bytes or len(raw_bytes) > 15 * 1024 * 1024:
            raise ValueError("Image payload must be between 1 byte and 15 MB")

        roots = self._resolve_media_roots(runtime)
        if not roots:
            raise RuntimeError("No writable store data root configured")
        sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
        norm_folder = str(target_folder or "").strip().lower()
        if norm_folder == "media_vault":
            safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", orig_name)
            dest_dir = roots[0] / "media_vault"
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_file = dest_dir / safe_name
            if not dest_file.is_file():
                dest_file.write_bytes(raw_bytes)
            reg = {
                "sku_id": str(sku_id).strip(),
                "media_id": str(media_id or "").strip() or safe_name,
                "file_path": str(dest_file),
                "sha256_hex": sha256_hex,
                "backfilled": True,
            }
        else:
            dest_dir = roots[0] / "synced_media" / clean_sku
            dest_dir.mkdir(parents=True, exist_ok=True)
            safe_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", Path(orig_name).stem)[:40] or "img"
            dest_file = dest_dir / f"{safe_stem}_{sha256_hex[:10]}{ext}"
            dest_file.write_bytes(raw_bytes)

            mid = str(media_id or "").strip() or f"sync-{uuid.uuid4().hex[:16]}"
            reg = register_synced_media(
                runtime.db,
                sku_id=str(sku_id).strip(),
                media_id=mid,
                file_path=str(dest_file),
                sha256_hex=sha256_hex,
                sort_order=sort_order,
                shot_type=shot_type,
                media_role=media_role,
                is_primary=is_primary,
            )
        self._record_workstation_activity(
            store_id,
            "media_upload",
            f"메인 PC 사진 업로드 · {orig_name} ({clean_sku})",
            is_media_upload=True,
        )
        event_payload = {"store_id": store_id, **reg}
        self._event_bus.publish("media_synced", store_id, event_payload)
        self.emit_store_mutation(
            store_id,
            "media_synced",
            sku_id=str(event_payload.get("sku_id") or ""),
            payload=event_payload,
        )
        return event_payload

    def get_sync_delta(
        self,
        store_id: str,
        *,
        since: str = "",
        limit: int = 200,
    ) -> dict[str, Any]:
        """Return incremental ledger delta since ``since`` for Main PC real-time sync."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        data = read_sync_delta(runtime.db, since_iso=since, limit=limit)
        data["store_id"] = store_id
        delta_items = data.get("events") or data.get("items") or []
        delta_cnt = len(delta_items) if isinstance(delta_items, list) else 0
        self._record_workstation_activity(
            store_id,
            "delta_poll",
            f"메인 PC 증분 동기화 ({delta_cnt}건)" if delta_cnt else "메인 PC 연결 유지",
            log_feed=delta_cnt > 0,
        )
        return data

    def get_live_ops_status(self, store_id: str) -> dict[str, Any]:
        """Return real-time Main PC OS link, channel health, media pipeline, and ops board."""
        with self._lock:
            runtime = self._runtimes.get(store_id)
            engine = self._engines.get(store_id)
            ws_copy = dict(self._workstation_state)
            feed_all = list(self._live_ops_feed)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")

        now = kst_now()
        now_mono = time.monotonic()
        last_mono = float(ws_copy.get("last_seen_mono") or 0.0)
        active_sse = int(ws_copy.get("active_sse_clients") or 0)
        last_action = str(ws_copy.get("last_action") or "")
        seconds_ago = round(max(0.0, now_mono - last_mono), 1) if last_mono > 0.0 else None
        connected = bool(
            active_sse > 0
            or (
                last_action != "sse_disconnected"
                and last_mono > 0.0
                and seconds_ago is not None
                and seconds_ago <= 30.0
            )
        )
        if connected:
            ws_mode_label = (
                "메인 PC OS 상시 연결됨" if active_sse > 0 else "메인 PC OS 실시간 연결됨"
            )
        elif last_mono > 0.0:
            ws_mode_label = "메인 PC 오프라인 · 서버 단독 모드"
        else:
            ws_mode_label = "메인 PC 미연결 · 서버 단독 가동 중"

        # Channeling status: Bunjang + Band accounts
        bj_active = 0
        bj_hidden = 0
        bj_last_sync = ""
        bj_session_logged_in = False
        bj_session_status = ""
        try:
            with runtime.db.read_connection() as conn:
                bj_snap, _bd_snap = read_platform_status_snapshots(conn, now)
                bj_active = int(getattr(bj_snap, "active_count", 0) or 0)
                bj_hidden = int(getattr(bj_snap, "hidden_or_reserved_count", 0) or 0)
                bj_last_sync = str(getattr(bj_snap, "last_synced_at", "") or "")
        except Exception as exc:
            logger.debug(
                "Ignored %s reading bunjang snapshot in get_live_ops_status: %s",
                type(exc).__name__,
                exc,
            )
        bj_session_logged_in, bj_session_status = self._probe_bunjang_status(
            runtime, store_id=store_id
        )
        if bj_session_status == "warming":
            bj_session_logged_in, bj_session_status = self._probe_bunjang_status_uncached(
                runtime
            )
            with self._lock:
                self._bunjang_probe_cache[store_id] = (
                    time.monotonic(),
                    (bj_session_logged_in, bj_session_status),
                )
        bj_job = self._bunjang_sync_jobs.get(store_id) or {}
        if str(bj_job.get("status") or "").upper() == "COMPLETED":
            job_fin = str(bj_job.get("finished_at") or "")
            if job_fin and (not bj_last_sync or job_fin > bj_last_sync):
                bj_last_sync = job_fin

        band_accounts = self._probe_band_accounts(runtime, store_id=store_id)
        if any(str(acc.get("status") or "") == "warming" for acc in band_accounts):
            band_accounts = self._probe_band_accounts_uncached(runtime)
            with self._lock:
                self._band_probe_cache[store_id] = (time.monotonic(), list(band_accounts))

        # Media vault inventory + live serving telemetry (90s SWR cached — zero rglob on hot path)
        roots = self._resolve_media_roots(runtime)
        mt_peek = self._ensure_media_telemetry(store_id)
        inv_counts = self._get_cached_media_inventory_counts(store_id, roots)
        main_pc_vault_files = int(inv_counts.get("main_pc_vault_files") or 0)
        hub_fetched_files = int(inv_counts.get("hub_fetched_files") or 0)
        if (
            (main_pc_vault_files == 0 and int(mt_peek.get("main_pc_served") or 0) > 0)
            or (hub_fetched_files == 0 and int(mt_peek.get("hub_fetched_served") or 0) > 0)
        ):
            self._invalidate_media_count_cache(store_id)
            inv_counts = self._get_cached_media_inventory_counts(store_id, roots)
            main_pc_vault_files = int(inv_counts.get("main_pc_vault_files") or 0)
            hub_fetched_files = int(inv_counts.get("hub_fetched_files") or 0)

        mt = dict(self._ensure_media_telemetry(store_id))
        active_fetches = int(mt.get("active_fetches") or 0)
        last_source = str(mt.get("last_source") or "idle")
        main_pc_served = int(mt.get("main_pc_served") or 0)
        hub_fetched_served = int(mt.get("hub_fetched_served") or 0)
        if active_fetches > 0:
            source_mode = "fetching"
            source_label = f"사진 불러오는 중 ({active_fetches}건 진행)"
        elif last_source == "main_pc":
            source_mode = "main_pc"
            source_label = "메인 PC 원본 사진 서빙 중"
        elif last_source == "hub_fetched":
            source_mode = "hub_fetched"
            source_label = "서버 PC 자체 수집·캐시 가동 중"
        elif connected and main_pc_vault_files > 0:
            source_mode = "main_pc_ready"
            source_label = "메인 PC 원본 우선 대기 중"
        elif hub_fetched_files > 0:
            source_mode = "hub_ready"
            source_label = "서버 PC 자체 캐시 대기 중"
        else:
            source_mode = "standby"
            source_label = "사진 요청 대기 중 (메인 PC 우선 → 서버 자체 폴백)"

        cw_tel = dict(engine.telemetry_status()) if engine is not None else {}
        aos_health = (
            engine.autonomous_os_health()
            if engine is not None and callable(getattr(engine, "autonomous_os_health", None))
            else {}
        )
        band_scan_job = self.get_band_scan_status(store_id)
        rotation_job = self.get_rotation_publish_status(store_id)

        store_feed = [
            it for it in reversed(feed_all)
            if not it.get("store_id") or it.get("store_id") == store_id
        ][:20]

        return {
            "store_id": store_id,
            "captured_at": now.isoformat(timespec="seconds"),
            "hub_mode": self._mode,
            "hub_uptime_sec": self.uptime_sec,
            "workstation": {
                "connected": connected,
                "seconds_ago": seconds_ago,
                "last_seen_at": str(ws_copy.get("last_seen_at") or ""),
                "last_store_id": str(ws_copy.get("last_store_id") or ""),
                "last_action": str(ws_copy.get("last_action") or ""),
                "last_detail": str(ws_copy.get("last_detail") or ""),
                "total_sync_calls": int(ws_copy.get("total_sync_calls") or 0),
                "total_media_uploads": int(ws_copy.get("total_media_uploads") or 0),
                "mode_label": ws_mode_label,
            },
            "channels": {
                "bunjang": {
                    "connected": bool(bj_session_logged_in or bj_active > 0 or bj_last_sync),
                    "session_logged_in": bj_session_logged_in,
                    "session_status": bj_session_status,
                    "active_count": bj_active,
                    "hidden_count": bj_hidden,
                    "last_synced_at": bj_last_sync,
                },
                "band_accounts": band_accounts,
            },
            "media_pipeline": {
                "source_mode": source_mode,
                "source_label": source_label,
                "active_fetches": active_fetches,
                "main_pc_served": main_pc_served,
                "hub_fetched_served": hub_fetched_served,
                "hub_downloaded": int(mt.get("hub_downloaded") or 0),
                "missing_count": int(mt.get("missing_count") or 0),
                "main_pc_vault_files": main_pc_vault_files,
                "hub_fetched_files": hub_fetched_files,
                "last_source": last_source,
                "last_at": str(mt.get("last_at") or ""),
                "last_detail": str(mt.get("last_detail") or ""),
            },
            "autonomous_os": aos_health,
            "active_jobs": {
                "clockwork": {
                    "state": str(cw_tel.get("state") or "IDLE"),
                    "active_label": str(cw_tel.get("active_label") or ""),
                    "last_summary": str(cw_tel.get("last_summary") or ""),
                    "paused": bool(cw_tel.get("paused", False)),
                },
                "band_scan": band_scan_job,
                "rotation": rotation_job,
            },
            "live_feed": store_feed,
        }

    def get_hub_diagnostics(self) -> dict[str, Any]:
        """Return lightweight 24/7 hub disk, uptime, and synced media_vault diagnostics."""
        with self._lock:
            runtimes_copy = dict(self._runtimes)
        store_media: dict[str, int] = {}
        thumb_cache_count = 0
        primary_root: Path | None = None
        for sid, rt in runtimes_copy.items():
            roots = self._resolve_media_roots(rt)
            if roots and primary_root is None:
                primary_root = roots[0]
            inv_counts = self._get_cached_media_inventory_counts(sid, roots)
            store_media[sid] = int(inv_counts.get("vault_files") or 0)
            thumb_cache_count += int(inv_counts.get("thumb_cache_files") or 0)
        disk_free_gb = 0.0
        disk_total_gb = 0.0
        try:
            usage = shutil.disk_usage(primary_root or Path.cwd())
            disk_free_gb = round(usage.free / (1024**3), 1)
            disk_total_gb = round(usage.total / (1024**3), 1)
        except OSError as exc:
            logger.debug("Ignored %s in get_hub_diagnostics: %s", type(exc).__name__, exc)
        from nnos.ledger.backup_verifier import verify_sqlite_backup

        latest_backups: dict[str, dict[str, Any]] = {}
        band_session_alerts: list[dict[str, Any]] = []
        store_health: dict[str, dict[str, Any]] = {}
        for sid, rt in runtimes_copy.items():
            roots = self._resolve_media_roots(rt)
            db_size_mb = 0.0
            wal_size_mb = 0.0
            db_obj = getattr(rt, "db", None)
            db_path_raw = getattr(db_obj, "db_path", None)
            if db_path_raw:
                db_path = Path(db_path_raw)
                if db_path.is_file():
                    db_size_mb = round(db_path.stat().st_size / (1024 * 1024), 2)
                wal_path = Path(f"{db_path}-wal")
                if wal_path.is_file():
                    wal_size_mb = round(wal_path.stat().st_size / (1024 * 1024), 2)
            backup_info: dict[str, Any] = {}
            if roots:
                backup_candidates: list[tuple[Path, str]] = []
                if db_path_raw:
                    backup_candidates.append(
                        (Path(db_path_raw).parent.parent / "backups_v3", f"{sid}_*.sqlite3")
                    )
                backup_candidates.append((roots[0] / "backups" / "daily", "nnos_*.sqlite3"))
                for bdir, pattern in backup_candidates:
                    if not bdir.is_dir():
                        continue
                    files = sorted(bdir.glob(pattern), reverse=True)
                    if not files:
                        continue
                    latest = files[0]
                    verify = verify_sqlite_backup(latest)
                    backup_info = {
                        "file": latest.name,
                        "size_mb": round(latest.stat().st_size / (1024 * 1024), 2),
                        "ok": bool(verify.get("ok")),
                        "foreign_key_ok": bool(verify.get("foreign_key_ok", True)),
                    }
                    latest_backups[sid] = backup_info
                    break
            accounts = self._probe_band_accounts(rt, store_id=sid)
            connected_cnt = 0
            for acc in accounts:
                if acc.get("connected"):
                    connected_cnt += 1
                else:
                    band_session_alerts.append(
                        {
                            "store_id": sid,
                            "account_id": acc.get("account_id", ""),
                            "label": acc.get("label", ""),
                            "status": acc.get("status", "미확인"),
                        }
                    )
            store_health[sid] = {
                "db_size_mb": db_size_mb,
                "wal_size_mb": wal_size_mb,
                "backup_file": backup_info.get("file", ""),
                "backup_size_mb": backup_info.get("size_mb", 0.0),
                "backup_ok": bool(backup_info.get("ok", False)) if backup_info else None,
                "backup_fk_ok": bool(backup_info.get("foreign_key_ok", True))
                if backup_info
                else None,
                "band_connected": connected_cnt,
                "band_total": len(accounts),
            }
        if band_session_alerts:
            self._event_bus.publish(
                "band_session_alert",
                "all",
                {"alerts": band_session_alerts},
            )
        mirror_dir = os.environ.get("NNOS_GDRIVE_BACKUP_DIR", "").strip()
        return {
            "mode": self._mode,
            "uptime_sec": self.uptime_sec,
            "disk_free_gb": disk_free_gb,
            "disk_total_gb": disk_total_gb,
            "media_vault_counts": store_media,
            "thumb_cache_count": thumb_cache_count,
            "backup_mirror_dir": mirror_dir,
            "backup_mirror_exists": bool(mirror_dir and Path(mirror_dir).is_dir()),
            "latest_backups": latest_backups,
            "store_health": store_health,
            "band_session_alerts": band_session_alerts,
            "captured_at": kst_now().isoformat(timespec="seconds"),
        }

    def _resolve_store_band_root(self, store_id: str) -> Path:
        with self._lock:
            rt = self._runtimes.get(store_id)
        if rt is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        roots = self._resolve_media_roots(rt)
        if not roots:
            raise RuntimeError(f"Store data root not found for {store_id}")
        band_root = roots[0] / "band"
        band_root.mkdir(parents=True, exist_ok=True)
        return band_root

    def cleanup_stale_chrome(self) -> dict[str, Any]:
        """Safely close dedicated Band/Bunjang Chrome sessions across all mounted stores."""
        from nnos.channels.band.shell_band.band_accounts import BandAccounts
        from nnos.domain.damine_lockout import is_damine_lockout_window_kst
        from nnos.transports.chrome_guard import _GLOBAL_CHROME_LOCK

        if is_damine_lockout_window_kst():
            return {"ok": True, "skipped": "damine_lockout", "closed_sessions": 0, "errors": []}
        if not _GLOBAL_CHROME_LOCK.acquire(blocking=False):
            return {"ok": True, "skipped": "chrome_lock_busy", "closed_sessions": 0, "errors": []}
        try:
            return self._cleanup_stale_chrome_locked(BandAccounts)
        finally:
            _GLOBAL_CHROME_LOCK.release()

    def _cleanup_stale_chrome_locked(self, band_accounts_cls: Any) -> dict[str, Any]:
        BandAccounts = band_accounts_cls

        with self._lock:
            runtimes_copy = dict(self._runtimes)
        closed = 0
        errors: list[str] = []
        for sid, rt in runtimes_copy.items():
            roots = self._resolve_media_roots(rt)
            if not roots:
                continue
            band_root = roots[0] / "band"
            if not band_root.is_dir():
                continue
            store_accounts = BandAccounts(band_root)
            for account in store_accounts.load():
                session = store_accounts.session(account)
                try:
                    status = session.status()
                    if status.get("connected") or status.get("pid"):
                        session.close()
                        closed += 1
                except Exception as exc:
                    errors.append(f"{sid}:{account.id}: {exc}")
            # Also safely close any open Bunjang ProShop CDP transport on this store
            try:
                close_transports = getattr(rt, "close_transports", None)
                if callable(close_transports):
                    close_transports()
                    closed += 1
            except Exception as exc:
                errors.append(f"{sid}:transports: {exc}")
        payload = {
            "ok": len(errors) == 0,
            "closed_sessions": closed,
            "errors": errors,
        }
        self._event_bus.publish("hub_chrome_cleaned", "all", payload)
        return payload

    def _damine_comment_completed_dates(self, runtime: Any) -> dict[str, str]:
        from nnos.domain.damine_lockout import (
            DAMINE_BAND_COMMENT_CLOSE_KEY,
            DAMINE_BAND_COMMENT_OPEN_KEY,
        )
        from nnos.ledger.checkpoint_repo import CheckpointRepository

        repo = CheckpointRepository(runtime.db)
        completed: dict[str, str] = {}
        for key in (DAMINE_BAND_COMMENT_CLOSE_KEY, DAMINE_BAND_COMMENT_OPEN_KEY):
            cp = repo.get_checkpoint(key)
            if cp is not None and cp.last_planned_for_date:
                completed[key] = str(cp.last_planned_for_date)
        return completed

    def _damine_review_queue_path(self, store_id: str) -> Path:
        return self._resolve_store_band_root(store_id) / "damine_winner_review_queue.json"

    def _load_damine_review_queue(self, store_id: str) -> list[dict[str, Any]]:
        path = self._damine_review_queue_path(store_id)
        if not path.exists():
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, list):
                return [item for item in raw if isinstance(item, dict)]
        except Exception:
            logger.debug("Failed reading damine review queue: %s", path, exc_info=True)
        return []

    def _save_damine_review_queue(
        self, store_id: str, items: list[dict[str, Any]]
    ) -> None:
        path = self._damine_review_queue_path(store_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(items, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _upsert_damine_review_item(
        self, store_id: str, item: dict[str, Any]
    ) -> dict[str, Any]:
        with self._lock:
            items = self._load_damine_review_queue(store_id)
            rid = str(item.get("review_id") or "")
            items = [row for row in items if str(row.get("review_id") or "") != rid]
            items.insert(0, item)
            self._save_damine_review_queue(store_id, items[:200])
        return item

    def list_damine_winner_review_queue(
        self, store_id: str, *, include_resolved: bool = False
    ) -> dict[str, Any]:
        """Return Damine posts flagged for manual winner selection."""
        from nnos.channels.band.shell_band.band_winner_mention import (
            assert_damine_leader_scope,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            items = self._load_damine_review_queue(store_id)
        if not include_resolved:
            items = [row for row in items if str(row.get("status") or "PENDING") == "PENDING"]
        pending_count = len(
            [row for row in items if str(row.get("status") or "PENDING") == "PENDING"]
        )
        closing_status = self.get_damine_closing_status(store_id)
        unconfirmed_sold_count = closing_status.get("unconfirmed_sold_count")
        count_available = bool(closing_status.get("unconfirmed_count_available", True))
        return {
            "ok": True,
            "store_id": store_id,
            "pending_count": pending_count,
            "unconfirmed_sold_count": unconfirmed_sold_count,
            "unconfirmed_count_available": count_available,
            "total_unconfirmed_count": (
                pending_count + int(unconfirmed_sold_count)
                if count_available and unconfirmed_sold_count is not None
                else None
            ),
            "closing_status": closing_status,
            "items": items,
        }

    def _count_today_unconfirmed_band_sold(self, runtime: Any) -> int | None:
        """Count today's unconfirmed canonical Band SOLD rows; None means unsafe to decide."""
        try:
            from nnos.ledger.mobile_band_repo import count_today_unconfirmed_band_sold

            today = kst_now().date().isoformat()
            with runtime.db.read_connection() as conn:
                count = count_today_unconfirmed_band_sold(conn, today)
            if count is None:
                logger.error(
                    "Cannot count today's unconfirmed Band sales: "
                    "canonical Band ledger schema unavailable"
                )
            return count
        except Exception:
            logger.warning("Failed counting today's unconfirmed band sold", exc_info=True)
            return None

    def get_damine_closing_status(self, store_id: str) -> dict[str, Any]:
        """Return Damine 21:00 close / event-driven reopen status and unconfirmed counts."""
        from nnos.domain.damine_lockout import (
            DAMINE_BAND_COMMENT_CLOSE_KEY,
            DAMINE_BAND_COMMENT_OPEN_KEY,
        )

        with self._lock:
            runtime = self._runtimes.get(store_id)
        today = kst_now().date().isoformat()
        completed = self._damine_comment_completed_dates(runtime) if runtime is not None else {}
        close_done = str(completed.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") == today
        open_done = str(completed.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") == today
        unconfirmed_sold = (
            self._count_today_unconfirmed_band_sold(runtime) if runtime is not None else None
        )
        return {
            "date_kst": today,
            "close_done": close_done,
            "open_done": open_done,
            "comments_closed_now": bool(close_done and not open_done),
            "unconfirmed_sold_count": unconfirmed_sold,
            "unconfirmed_count_available": unconfirmed_sold is not None,
            "emergency_open_time": "22:00",
        }

    def _record_damine_comment_open_done(self, store_id: str, detail: dict[str, Any]) -> None:
        from nnos.domain.damine_lockout import DAMINE_BAND_COMMENT_OPEN_KEY
        from nnos.domain.enums import SchedulerTaskStatus
        from nnos.ledger.checkpoint_repo import CheckpointRepository

        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            return
        now_dt = kst_now()
        now_iso = now_dt.isoformat(timespec="seconds")
        try:
            CheckpointRepository(runtime.db).upsert_checkpoint(
                DAMINE_BAND_COMMENT_OPEN_KEY,
                status=SchedulerTaskStatus.SUCCEEDED,
                last_planned_for_date=now_dt.date().isoformat(),
                last_started_at=now_iso,
                last_succeeded_at=now_iso,
                detail=detail,
            )
        except Exception:
            logger.warning("Failed recording Damine comment open checkpoint", exc_info=True)

    def _check_damine_unconfirmed_and_maybe_reopen(
        self,
        store_id: str,
        *,
        trigger_sync: bool = True,
        source: str = "2105_auto",
    ) -> dict[str, Any]:
        """Run Band sold sync, check unconfirmed winners, and reopen comments iff 0 remain."""
        from nnos.hub.services.closing_service import check_damine_unconfirmed_and_maybe_reopen

        return check_damine_unconfirmed_and_maybe_reopen(
            self, store_id, trigger_sync=trigger_sync, source=source
        )
        from nnos.domain.damine_lockout import BAND_PERMISSION_ALL_MEMBERS

        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            return {"ok": False, "error": f"Unknown store_id: {store_id}"}

        sync_ok = True
        sync_error = ""
        if trigger_sync:
            sync_fn = getattr(runtime, "sync_band_sold", None) or getattr(
                runtime, "run_band_scan", None
            )
            if callable(sync_fn):
                try:
                    sync_fn(days=1)
                except TypeError:
                    try:
                        sync_fn()
                    except Exception as exc:
                        sync_ok = False
                        sync_error = f"{type(exc).__name__}: {exc}"
                except Exception as exc:
                    sync_ok = False
                    sync_error = f"{type(exc).__name__}: {exc}"

        q_info = self.list_damine_winner_review_queue(store_id, include_resolved=False)
        pending_review = int(q_info.get("pending_count") or 0)
        if q_info.get("unconfirmed_count_available") is False or (
            "unconfirmed_sold_count" in q_info
            and q_info.get("unconfirmed_sold_count") is None
        ):
            alert_payload = {
                "source": source,
                "pending_count": pending_review,
                "unconfirmed_sold_count": None,
                "total_unconfirmed_count": None,
                "message": (
                    "미확인 판매 건수를 확인할 수 없어 댓글 재오픈을 보류했습니다. "
                    "원장 상태를 확인해 주세요."
                ),
            }
            self._event_bus.publish(
                "damine_unconfirmed_winner_alert", "damine", alert_payload
            )
            return {
                "ok": False,
                "reopened": False,
                "reason": "UNCONFIRMED_COUNT_UNAVAILABLE",
                "sync_ok": sync_ok,
                "sync_error": sync_error,
                **alert_payload,
            }
        unconfirmed_sold = int(q_info.get("unconfirmed_sold_count") or 0)
        total_unconfirmed = pending_review + unconfirmed_sold

        if total_unconfirmed > 0:
            alert_payload = {
                "source": source,
                "pending_count": pending_review,
                "unconfirmed_sold_count": unconfirmed_sold,
                "total_unconfirmed_count": total_unconfirmed,
                "message": (
                    f"미확인 낙찰자 {total_unconfirmed}건(수동확인 {pending_review}건)이 남아 "
                    "댓글 오픈이 보류되었습니다. 확인 후 처리해 주세요 (22:00 비상 자동 오픈)."
                ),
            }
            self._event_bus.publish("damine_unconfirmed_winner_alert", "damine", alert_payload)
            return {
                "ok": True,
                "reopened": False,
                "reason": "UNCONFIRMED_WINNERS_PENDING",
                "sync_ok": sync_ok,
                "sync_error": sync_error,
                **alert_payload,
            }

        reopen_res = self.set_damine_band_comment_permission(
            store_id,
            target_label=BAND_PERMISSION_ALL_MEMBERS,
        )
        reopened = bool(isinstance(reopen_res, dict) and reopen_res.get("ok", True))
        if reopened:
            self._record_damine_comment_open_done(
                store_id,
                {"permission": BAND_PERMISSION_ALL_MEMBERS, "source": source},
            )
            self._event_bus.publish(
                "closing_result",
                "damine",
                {
                    "source": source,
                    "reopened": True,
                    "message": (
                        "낙찰 멘션·판매완료 동기화 완료(미확인 0건) → "
                        "다미네 밴드 댓글 자동 오픈 완료"
                    ),
                },
            )
        return {
            "ok": reopened,
            "reopened": reopened,
            "sync_ok": sync_ok,
            "sync_error": sync_error,
            "total_unconfirmed_count": 0,
            "reopen_result": reopen_res,
        }

    def resolve_damine_winner_review_item(
        self,
        store_id: str,
        review_id: str,
        *,
        action: str = "post",
        buyer_nickname: str = "",
        winning_price_krw: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Resolve one manual-review post by posting @winner price or skipping."""
        from nnos.channels.band.shell_band.band_winner_mention import (
            assert_damine_leader_scope,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            items = self._load_damine_review_queue(store_id)
            target_item = next(
                (row for row in items if str(row.get("review_id") or "") == str(review_id)),
                None,
            )
        if target_item is None:
            raise KeyError(f"Review item not found: {review_id}")

        norm_action = str(action or "post").strip().lower()
        if norm_action == "skip":
            with self._lock:
                items = self._load_damine_review_queue(store_id)
                for row in items:
                    if str(row.get("review_id") or "") == str(review_id):
                        row["status"] = "SKIPPED"
                        row["resolved_at"] = kst_now().isoformat()
                self._save_damine_review_queue(store_id, items)
            auto_reopen_triggered = False
            with self._lock:
                remaining = [
                    row
                    for row in self._load_damine_review_queue(store_id)
                    if str(row.get("status") or "PENDING") == "PENDING"
                ]
            closing = self.get_damine_closing_status(store_id)
            if (
                not remaining
                and closing.get("comments_closed_now")
                and closing.get("unconfirmed_count_available", True)
            ):
                auto_reopen_triggered = True
                threading.Thread(
                    target=self._check_damine_unconfirmed_and_maybe_reopen,
                    kwargs={
                        "store_id": store_id,
                        "trigger_sync": True,
                        "source": "review_skipped",
                    },
                    name="hub-damine-review-reopen",
                    daemon=True,
                ).start()
            return {
                "ok": True,
                "review_id": review_id,
                "status": "SKIPPED",
                "auto_reopen_triggered": auto_reopen_triggered,
            }

        if norm_action != "post":
            raise ValueError(f"Unsupported review action: {action!r}")

        nick = str(buyer_nickname or target_item.get("suggested_buyer") or "").strip().lstrip("@")
        price = (
            int(winning_price_krw)
            if winning_price_krw is not None and int(winning_price_krw) > 0
            else int(target_item.get("suggested_price_krw") or 0)
        )
        if not nick or price <= 0:
            raise ValueError("수동 확정 시 buyer_nickname과 winning_price_krw(>0)가 필요합니다.")

        post_url = str(target_item.get("post_url") or "").strip()
        raw_title = str(target_item.get("title") or "").strip()
        if raw_title.startswith("[멘션 실패 재확인]"):
            raw_title = raw_title[len("[멘션 실패 재확인]") :].strip()
        title_query = raw_title[:30]
        res = self.test_damine_winner_mention(
            store_id,
            post_url=post_url,
            title_query=title_query,
            buyer_nickname=nick,
            winning_price_krw=price,
            dry_run=dry_run,
            require_mention_tag=True,
            skip_if_already_posted=True,
            allow_seller_bids=False,
        )
        if res.get("status") in {"POSTED", "SKIPPED"} and not dry_run:
            with self._lock:
                items = self._load_damine_review_queue(store_id)
                for row in items:
                    if str(row.get("review_id") or "") == str(review_id):
                        row["status"] = "RESOLVED"
                        row["resolved_at"] = kst_now().isoformat()
                        row["selected_buyer"] = nick
                        row["selected_price_krw"] = price
                        row["mention_status"] = res.get("status")
                self._save_damine_review_queue(store_id, items)
        auto_reopen_triggered = False
        if not dry_run and res.get("status") in {"POSTED", "SKIPPED"}:
            with self._lock:
                remaining = [
                    row
                    for row in self._load_damine_review_queue(store_id)
                    if str(row.get("status") or "PENDING") == "PENDING"
                ]
            closing = self.get_damine_closing_status(store_id)
            if (
                not remaining
                and closing.get("comments_closed_now")
                and closing.get("unconfirmed_count_available", True)
            ):
                auto_reopen_triggered = True
                threading.Thread(
                    target=self._check_damine_unconfirmed_and_maybe_reopen,
                    kwargs={
                        "store_id": store_id,
                        "trigger_sync": True,
                        "source": "review_resolved",
                    },
                    name="hub-damine-review-reopen",
                    daemon=True,
                ).start()
        return {
            "ok": bool(res.get("ok")),
            "review_id": review_id,
            "auto_reopen_triggered": auto_reopen_triggered,
            "result": res,
        }

    def run_damine_auto_close_winner_mentions(
        self,
        store_id: str,
        *,
        dry_run: bool = False,
        max_posts: int = 300,
        max_posts_per_account: int = 60,
        target_date: str = "",
        max_tabs: int = 2,
        use_uploader_urls: bool = True,
    ) -> dict[str, Any]:
        """Scan Damine uploader post URLs (up to 2 tabs in Account 1) and post @mentions."""
        import random

        from nnos.channels.band.shell_band.band_accounts import BandAccounts
        from nnos.channels.band.shell_band.band_session import suppress_band_tab_pruning
        from nnos.channels.band.shell_band.band_winner_mention import (
            DAMINE_MAIN_FEED_URL,
            DAMINE_MAX_POSTS_PER_UPLOADER,
            DAMINE_PARALLEL_TABS,
            DAMINE_UPLOADER_POST_URLS,
            WinnerMentionTarget,
            assert_damine_leader_scope,
            expand_all_card_comments,
            extract_band_card_date,
            extract_live_winner_from_scope,
            is_damine_notice_card_text,
            parse_post_starting_price_krw,
            post_winner_mention_in_card,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        if is_damine_lockout_now(store_id) and not dry_run:
            return {
                "ok": False,
                "status": "SKIPPED_LOCKOUT",
                "error": "다미네 21:00/21:30 마감 락아웃 보호 구간입니다.",
            }

        band_root = self._resolve_store_band_root(store_id)
        accounts_store = BandAccounts(band_root)
        loaded_accounts = accounts_store.load()
        account = next((item for item in loaded_accounts if item.id == "default"), None)
        if account is None:
            raise RuntimeError("다미네 밴드 계정 1(default) 프로필을 찾을 수 없습니다.")
        seller_identities = [
            str(item.identity or "").strip()
            for item in loaded_accounts
            if str(item.identity or "").strip()
        ]
        session = accounts_store.session(account)

        today_kst = kst_now().date()
        target_day = today_kst
        if str(target_date or "").strip():
            from datetime import date as _date

            target_day = _date.fromisoformat(str(target_date).strip())

        total_limit = max(1, min(600, int(max_posts or 600)))
        per_uploader_limit = max(
            1,
            min(600, int(max_posts_per_account or DAMINE_MAX_POSTS_PER_UPLOADER)),
        )
        tab_pool_size = max(1, min(4, int(max_tabs or DAMINE_PARALLEL_TABS)))
        feed_urls: list[str] = (
            list(DAMINE_UPLOADER_POST_URLS)
            if use_uploader_urls
            else [DAMINE_MAIN_FEED_URL]
        )

        card_js = r"""() => {
            const buttons = Array.from(document.querySelectorAll('button, a'));
            const cards = [];
            const seen = new Set();
            for (const btn of buttons) {
                const label = (btn.innerText || '').trim();
                if (label !== '댓글쓰기' && label !== '표정짓기') continue;
                let cur = btn.closest('article.cContentsCard._postMainWrap, article.cContentsCard, article, div.cCard');
                if (!cur) {
                    cur = btn.parentElement;
                    for (let depth = 0; cur && depth < 12; depth++) {
                        const t = (cur.innerText || '');
                        if (
                            t.includes('표정짓기')
                            && t.includes('댓글쓰기')
                            && t.length < 15000
                        ) {
                            const rect = cur.getBoundingClientRect();
                            if (rect.height >= 120 && rect.width >= 300) {
                                break;
                            }
                        }
                        cur = cur.parentElement;
                    }
                }
                if (cur && !seen.has(cur)) {
                    seen.add(cur);
                    cards.push(cur);
                }
            }
            return cards.map((card, idx) => {
                card.setAttribute('data-nnos-batch-idx', String(idx));
                const link = card.querySelector('a[href*="/post/"]');
                const cntBtn = card.querySelector('button.comment._commentCountBtn span.count, button.comment._commentCountBtn');
                const cntMatch = cntBtn ? (cntBtn.textContent || '').match(/(\d+)/) : null;
                const hasCommentView = !!card.querySelector('[data-viewname="DCommentView"]');
                return {
                    idx,
                    url: link && link.href ? link.href : '',
                    comment_badge_count: cntMatch ? parseInt(cntMatch[1], 10) : 0,
                    has_cnt_btn: !!cntBtn,
                    has_comment_view: hasCommentView,
                    text: (card.innerText || '')
                        .replace(/\s+/g, ' ').trim().slice(0, 600),
                };
            });
        }"""

        posted = 0
        skipped = 0
        queued_review = 0
        failed = 0
        tie_count = 0
        tie_events: list[dict[str, Any]] = []
        cutoff_hit = False
        global_seen_urls: set[str] = set()
        details: list[dict[str, Any]] = []
        uploader_summaries: list[dict[str, Any]] = []

        def _is_cutoff() -> bool:
            if dry_run:
                return False
            now_kst = kst_now()
            return now_kst.hour == 21 and now_kst.minute >= 57

        from playwright.sync_api import sync_playwright

        with (
            self._acquire_channel_session_lock(store_id, "band", "default"),
            session.on_demand(background=True) as state,
            suppress_band_tab_pruning(),
            sync_playwright() as playwright,
        ):
            if not state.get("connected"):
                raise RuntimeError("다미네 밴드 계정 1 전용 Chrome 연결을 확인하지 못했습니다.")
            browser = playwright.chromium.connect_over_cdp(state["endpoint"])
            ctx = browser.contexts[0]
            opened_tabs: list[Any] = []
            try:
                pending_urls = list(feed_urls)
                active_slots: list[dict[str, Any]] = []

                def _launch_slot(feed_url: str, tab: Any | None = None) -> dict[str, Any]:
                    use_existing = tab is not None
                    if use_existing:
                        try:
                            if tab.is_closed():
                                use_existing = False
                        except Exception:
                            use_existing = False
                    page = tab if use_existing else ctx.new_page()
                    if not use_existing:
                        opened_tabs.append(page)
                    page.set_default_timeout(15_000)
                    page.goto(feed_url, wait_until="domcontentloaded")
                    return {
                        "feed_url": feed_url,
                        "page": page,
                        "initialized": False,
                        "reopened_once": False,
                        "scrolls": 0,
                        "consecutive_old": 0,
                        "stagnant_scrolls": 0,
                        "last_card_count": 0,
                        "local_seen": set(),
                        "inspected_keys": set(),
                        "first_post_date": "",
                        "status": "ACTIVE",
                        "posted": 0,
                        "skipped": 0,
                        "queued_review": 0,
                        "failed": 0,
                    }

                def _record_summary(slot: dict[str, Any]) -> None:
                    uploader_summaries.append(
                        {
                            "feed_url": slot["feed_url"],
                            "status": slot["status"],
                            "first_post_date": slot["first_post_date"],
                            "scanned_posts": len(slot["local_seen"]),
                            "posted": slot["posted"],
                            "skipped": slot["skipped"],
                            "queued_review": slot["queued_review"],
                            "failed": slot["failed"],
                        }
                    )

                while pending_urls and len(active_slots) < tab_pool_size:
                    slot_new = _launch_slot(pending_urls.pop(0))
                    active_slots.append(slot_new)
                    try:
                        slot_new["page"].wait_for_timeout(350)
                    except Exception:
                        pass

                if active_slots:
                    try:
                        active_slots[0]["page"].wait_for_timeout(1300)
                    except Exception:
                        pass

                while active_slots:
                    if _is_cutoff():
                        cutoff_hit = True
                        break
                    if len(global_seen_urls) >= total_limit:
                        break

                    next_round: list[dict[str, Any]] = []
                    for slot in active_slots:
                        if _is_cutoff():
                            cutoff_hit = True
                            slot["status"] = "CUTOFF"
                            _record_summary(slot)
                            continue

                        page = slot["page"]
                        try:
                            if page.is_closed():
                                raise RuntimeError("TargetClosedError")
                            page.bring_to_front()
                        except Exception:
                            if not slot.get("reopened_once"):
                                slot["reopened_once"] = True
                                fresh = ctx.new_page()
                                opened_tabs.append(fresh)
                                fresh.set_default_timeout(15_000)
                                fresh.goto(slot["feed_url"], wait_until="domcontentloaded")
                                slot["page"] = fresh
                                slot["initialized"] = False
                                page = fresh
                        if not slot["initialized"]:
                            try:
                                page.wait_for_selector(
                                    'button:has-text("댓글쓰기"), button:has-text("표정짓기"), '
                                    'a[href*="/post/"]',
                                    timeout=6500,
                                )
                                page.wait_for_timeout(350)
                            except Exception:
                                try:
                                    page.wait_for_timeout(1200)
                                except Exception:
                                    pass
                            slot["initialized"] = True

                        try:
                            card_meta = page.evaluate(card_js)
                        except Exception as exc:
                            is_closed = "TargetClosed" in type(exc).__name__
                            if is_closed and not slot.get("reopened_once"):
                                slot["reopened_once"] = True
                                fresh = ctx.new_page()
                                opened_tabs.append(fresh)
                                fresh.set_default_timeout(15_000)
                                fresh.goto(slot["feed_url"], wait_until="domcontentloaded")
                                slot["page"] = fresh
                                slot["initialized"] = False
                                next_round.append(slot)
                                continue
                            slot["status"] = f"ERROR: {type(exc).__name__}"
                            slot["failed"] += 1
                            failed += 1
                            _record_summary(slot)
                            if pending_urls:
                                next_round.append(_launch_slot(pending_urls.pop(0), tab=None))
                            continue

                        if not isinstance(card_meta, list) or not card_meta:
                            slot["status"] = "SKIPPED_EMPTY"
                            _record_summary(slot)
                            if pending_urls:
                                next_round.append(_launch_slot(pending_urls.pop(0), tab=page))
                            continue

                        # Fast early-exit on first non-notice post date:
                        # Skip immediately if newest post is already older than target_day.
                        if slot["scrolls"] == 0:
                            first_day = None
                            for m in card_meta:
                                txt = str(m.get("text") or "").strip()
                                if is_damine_notice_card_text(txt):
                                    continue
                                first_day = extract_band_card_date(txt, today_kst=today_kst)
                                if first_day is not None:
                                    slot["first_post_date"] = first_day.isoformat()
                                    break
                            if first_day is not None and first_day < target_day:
                                slot["status"] = "SKIPPED_NO_TARGET_POSTS"
                                _record_summary(slot)
                                if pending_urls:
                                    next_round.append(_launch_slot(pending_urls.pop(0), tab=page))
                                continue

                        done_slot = False
                        for meta in card_meta:
                            if (
                                len(slot["local_seen"]) >= per_uploader_limit
                                or len(global_seen_urls) >= total_limit
                            ):
                                done_slot = True
                                break
                            url = str(meta.get("url") or "").strip()
                            card_text = str(meta.get("text") or "").strip()
                            key = url or f"{slot['feed_url']}#{meta.get('idx')}:{card_text[:40]}"
                            if (
                                key in slot["inspected_keys"]
                                or key in slot["local_seen"]
                                or key in global_seen_urls
                            ):
                                continue
                            slot["inspected_keys"].add(key)
                            if is_damine_notice_card_text(card_text):
                                continue

                            card_day = extract_band_card_date(card_text, today_kst=today_kst)
                            if card_day is not None and card_day > target_day:
                                slot["consecutive_old"] = 0
                                continue
                            if card_day is None or card_day < target_day:
                                slot["consecutive_old"] += 1
                                if slot["consecutive_old"] >= 4:
                                    done_slot = True
                                    break
                                continue

                            slot["consecutive_old"] = 0
                            slot["local_seen"].add(key)
                            global_seen_urls.add(key)

                            badge_cnt = int(meta.get("comment_badge_count") or 0)
                            if (
                                badge_cnt == 0
                                and meta.get("has_cnt_btn")
                                and not meta.get("has_comment_view")
                            ):
                                skipped += 1
                                slot["skipped"] += 1
                                details.append(
                                    {
                                        "post_url": url,
                                        "status": "SKIPPED",
                                        "comment_count": 0,
                                        "badge_comment_count": 0,
                                        "reason": "유효 입찰 없음",
                                    }
                                )
                                continue

                            card = page.locator(f'[data-nnos-batch-idx="{meta["idx"]}"]').first
                            expand_all_card_comments(page, card, max_clicks=25)
                            start_price = parse_post_starting_price_krw(
                                card_text, default_krw=5_000
                            )
                            live = extract_live_winner_from_scope(
                                card,
                                seller_identities=seller_identities,
                                allow_seller_bids=False,
                                starting_price_krw=start_price,
                                expected_comment_count=badge_cnt,
                            )
                            used_post_fallback = False
                            if (
                                url
                                and badge_cnt > int(live.get("comment_count") or 0)
                            ):
                                fb_page = ctx.new_page()
                                try:
                                    fb_page.set_default_timeout(8_000)
                                    fb_page.goto(url, wait_until="domcontentloaded")
                                    fb_page.wait_for_timeout(600)
                                    expand_all_card_comments(fb_page, fb_page, max_clicks=25)
                                    fb_live = extract_live_winner_from_scope(
                                        fb_page,
                                        seller_identities=seller_identities,
                                        allow_seller_bids=False,
                                        starting_price_krw=start_price,
                                        expected_comment_count=badge_cnt,
                                    )
                                    if int(fb_live.get("comment_count") or 0) >= int(
                                        live.get("comment_count") or 0
                                    ):
                                        live = fb_live
                                        used_post_fallback = True
                                except Exception as fb_exc:
                                    logger.debug("Post URL comment fallback failed (%s): %s", url, fb_exc)
                                finally:
                                    try:
                                        fb_page.close()
                                    except Exception:
                                        pass
                            if live.get("already_posted"):
                                skipped += 1
                                slot["skipped"] += 1
                                details.append(
                                    {
                                        "post_url": url,
                                        "status": "SKIPPED",
                                        "comment_count": int(live.get("comment_count") or 0),
                                        "badge_comment_count": badge_cnt,
                                        "reason": "이미 낙찰 댓글 완료",
                                    }
                                )
                                continue

                            if live.get("needs_review"):
                                queued_review += 1
                                slot["queued_review"] += 1
                                post_uid = (
                                    url.rstrip("/").rsplit("/", 1)[-1]
                                    if url
                                    else f"feed-{meta['idx']}"
                                )
                                review_id = f"{target_day.isoformat()}-{post_uid}"
                                review_item = {
                                    "review_id": review_id,
                                    "status": "PENDING",
                                    "post_url": url,
                                    "title": card_text[:100],
                                    "starting_price_krw": start_price,
                                    "suggested_buyer": live.get("buyer_nickname") or "",
                                    "suggested_price_krw": int(
                                        live.get("winning_price_krw") or start_price
                                    ),
                                    "review_reason": str(live.get("review_reason") or ""),
                                    "candidates": live.get("candidates") or [],
                                    "extracted_comments": live.get("extracted_comments") or [],
                                    "created_at": kst_now().isoformat(),
                                }
                                if not dry_run:
                                    self._upsert_damine_review_item(store_id, review_item)
                                details.append(
                                    {
                                        "post_url": url,
                                        "status": "NEEDS_REVIEW",
                                        "review_id": review_id,
                                        "review_reason": review_item["review_reason"],
                                        "candidates": review_item["candidates"],
                                    }
                                )
                                continue

                            if not live.get("has_winner"):
                                skipped += 1
                                slot["skipped"] += 1
                                skip_item: dict[str, Any] = {
                                    "post_url": url,
                                    "status": "SKIPPED",
                                    "comment_count": int(live.get("comment_count") or 0),
                                    "badge_comment_count": badge_cnt,
                                    "reason": "유효 입찰 없음",
                                }
                                if dry_run:
                                    skip_item["extracted_comments"] = (
                                        live.get("extracted_comments") or []
                                    )[:4]
                                    if live.get("debug_comment_html"):
                                        skip_item["debug_html"] = str(
                                            live["debug_comment_html"]
                                        )[:220]
                                details.append(skip_item)
                                continue

                            if live.get("tie_detected"):
                                tie_count += 1
                                tie_info = {
                                    "post_url": url,
                                    "title": card_text[:80],
                                    "buyer_nickname": str(live.get("buyer_nickname") or ""),
                                    "winning_price_krw": int(live.get("winning_price_krw") or 0),
                                    "tied_bidders": list(live.get("tied_bidders") or []),
                                    "tie_rule_applied": str(live.get("tie_rule_applied") or ""),
                                    "tie_summary": str(live.get("tie_summary") or ""),
                                }
                                tie_events.append(tie_info)
                                logger.info(
                                    "[damine-2105] tie-break applied (%s): %s",
                                    url,
                                    tie_info["tie_summary"],
                                )

                            target = WinnerMentionTarget(
                                post_uid=url.rstrip("/").rsplit("/", 1)[-1] if url else "",
                                post_url=url or slot["feed_url"],
                                title=card_text[:60],
                                buyer_nickname=str(live["buyer_nickname"]),
                                winning_price_krw=int(live["winning_price_krw"]),
                            )
                            from nnos.channels.band.shell_band.band_winner_mention import (
                                post_winner_mention_comment,
                            )

                            def _post_via_fresh_post_page(
                                mention_target: WinnerMentionTarget,
                            ) -> Any:
                                fb_post_page = ctx.new_page()
                                try:
                                    fb_post_page.set_default_timeout(15_000)
                                    return post_winner_mention_comment(
                                        fb_post_page,
                                        mention_target,
                                        require_mention_tag=True,
                                        dry_run=dry_run,
                                        skip_if_already_posted=True,
                                        seller_identities=seller_identities,
                                        max_attempts=3,
                                    )
                                finally:
                                    try:
                                        fb_post_page.close()
                                    except Exception:
                                        pass

                            if used_post_fallback and url:
                                res = _post_via_fresh_post_page(target)
                            else:
                                res = post_winner_mention_in_card(
                                    page,
                                    card,
                                    target,
                                    require_mention_tag=True,
                                    dry_run=dry_run,
                                    skip_if_already_posted=True,
                                    seller_identities=seller_identities,
                                    max_attempts=3,
                                )
                                if res.status == "FAILED" and url:
                                    logger.info(
                                        "[damine-2105] in-card mention failed (%s), "
                                        "retrying on fresh post URL: %s",
                                        res.error,
                                        url,
                                    )
                                    res = _post_via_fresh_post_page(target)
                            if res.status in {"POSTED", "DRY_RUN"}:
                                posted += 1
                                slot["posted"] += 1
                            elif res.status == "SKIPPED":
                                skipped += 1
                                slot["skipped"] += 1
                            else:
                                failed += 1
                                slot["failed"] += 1
                            details.append(
                                {
                                    "post_url": res.post_url,
                                    "title": card_text[:100],
                                    "starting_price_krw": start_price,
                                    "status": res.status,
                                    "buyer_nickname": res.buyer_nickname,
                                    "winning_price_krw": res.winning_price_krw,
                                    "comment_text": res.comment_text,
                                    "mention_selected": res.mention_selected,
                                    "error": res.error,
                                    "candidates": list(live.get("candidates") or []),
                                    "extracted_comments": list(
                                        live.get("extracted_comments") or []
                                    ),
                                    "diagnostics": dict(res.diagnostics or {}),
                                }
                            )
                            if not dry_run:
                                page.wait_for_timeout(int(random.uniform(1200, 2200)))

                        slot["scrolls"] += 1
                        if len(card_meta) == slot["last_card_count"]:
                            slot["stagnant_scrolls"] += 1
                        else:
                            slot["stagnant_scrolls"] = 0
                            slot["last_card_count"] = len(card_meta)

                        if (
                            done_slot
                            or slot["scrolls"] >= 60
                            or slot["stagnant_scrolls"] >= 4
                            or len(slot["local_seen"]) >= per_uploader_limit
                        ):
                            slot["status"] = "DONE"
                            _record_summary(slot)
                            if pending_urls:
                                next_round.append(_launch_slot(pending_urls.pop(0), tab=page))
                        else:
                            try:
                                page.evaluate("window.scrollBy(0, 2200)")
                                page.wait_for_timeout(550)
                            except Exception:
                                try:
                                    page.mouse.wheel(0, 1800)
                                    page.wait_for_timeout(450)
                                except Exception:
                                    pass
                            next_round.append(slot)

                    active_slots = next_round
            finally:
                for tab in opened_tabs:
                    try:
                        tab.close()
                    except Exception:
                        pass
                browser.close()

        return {
            "ok": failed == 0,
            "store_id": store_id,
            "date_kst": target_day.isoformat(),
            "dry_run": dry_run,
            "mode": "uploader_urls_4tab" if use_uploader_urls else "main_feed",
            "uploader_count": len(feed_urls),
            "parallel_tabs": tab_pool_size,
            "max_posts_per_account": per_uploader_limit,
            "scanned_today_posts": len(global_seen_urls),
            "posted": posted,
            "skipped": skipped,
            "queued_review": queued_review,
            "failed": failed,
            "tie_count": tie_count,
            "tie_events": tie_events,
            "cutoff_hit": cutoff_hit,
            "uploader_summaries": uploader_summaries,
            "details": details[:600],
        }

    @staticmethod
    def _gear_session_lock_key(store_id: str, gear_id: str) -> tuple[str, str, str] | None:
        gid = str(gear_id or "").strip().lower()
        if "bunjang" in gid:
            return (store_id, "bunjang", "default")
        if "band" in gid:
            return (store_id, "band", "default")
        return None

    @staticmethod
    def _gear_session_lock_keys(store_id: str, gear: Any) -> list[tuple[str, str, str]]:
        scope = str(getattr(gear, "channel_scope", "") or "").strip().lower()
        gid = str(getattr(gear, "gear_id", "") or "").strip().lower()
        keys: list[tuple[str, str, str]] = []
        if scope == "both":
            keys.append((store_id, "bunjang", "default"))
            keys.append((store_id, "band", "default"))
        elif scope == "band" or "band" in gid or bool(getattr(gear, "uses_band_cdp", False)):
            keys.append((store_id, "band", "default"))
        elif scope == "bunjang" or "bunjang" in gid:
            keys.append((store_id, "bunjang", "default"))
        return keys

    def _get_channel_session_lock(
        self,
        store_id: str,
        channel: str,
        account_id: str = "default",
    ) -> threading.RLock:
        key = (
            str(store_id or "").strip().lower(),
            str(channel or "").strip().lower(),
            str(account_id or "default").strip().lower(),
        )
        guard = getattr(self, "_channel_session_lock_guard", None)
        if guard is None:
            guard = getattr(self, "_lock", None) or threading.RLock()
            self._channel_session_lock_guard = guard
        locks = getattr(self, "_channel_session_locks", None)
        if locks is None:
            locks = {}
            self._channel_session_locks = locks
        with guard:
            lock = locks.get(key)
            if lock is None:
                lock = threading.RLock()
                locks[key] = lock
            return lock

    @contextmanager
    def _acquire_channel_session_lock(
        self,
        store_id: str,
        channel: str,
        account_id: str = "default",
    ):
        lock = self._get_channel_session_lock(store_id, channel, account_id)
        lock.acquire()
        try:
            yield
        finally:
            lock.release()

    def check_all_channel_sessions(
        self,
        *,
        ensure_damine_permission_tab: bool = True,
        notify_on_logout: bool = False,
    ) -> dict[str, Any]:
        """Inspect all 6 store/channel Chrome sessions without colliding with active jobs."""
        from nnos.channels.band.shell_band.band_accounts import BandAccounts
        from nnos.channels.band.shell_band.band_permission import MEMBER_PERMISSION_URL

        store_labels = {"ninety_nine": "나인티", "damine": "다미네"}
        sessions: list[dict[str, Any]] = []
        dropped_labels: list[str] = []

        with self._lock:
            store_items = list(self._runtimes.items())

        for sid, runtime in store_items:
            slabel = store_labels.get(sid, sid)
            open_fn = getattr(runtime, "open_channel_login", None)

            # 1) Bunjang ProShop session
            bj_lock = self._get_channel_session_lock(sid, "bunjang", "default")
            if not bj_lock.acquire(blocking=False):
                sessions.append(
                    {
                        "store_id": sid,
                        "channel": "bunjang",
                        "account_id": "default",
                        "label": f"{slabel} 번장",
                        "status": "BUSY",
                        "logged_in": True,
                        "busy": True,
                    }
                )
            else:
                try:
                    raw = (
                        str(open_fn("bunjang", "status:default") or "").strip()
                        if callable(open_fn)
                        else ""
                    )
                    logged_in = bool(
                        raw
                        and (
                            "로그인됨" in raw
                            or "세션 유효" in raw
                            or "온디맨드" in raw
                        )
                        and ("미확인" not in raw)
                        and ("필요" not in raw)
                        and ("만료" not in raw)
                    )
                    if not logged_in:
                        dropped_labels.append(f"{slabel} 번장")
                    sessions.append(
                        {
                            "store_id": sid,
                            "channel": "bunjang",
                            "account_id": "default",
                            "label": f"{slabel} 번장",
                            "status": raw or "로그인 필요",
                            "logged_in": logged_in,
                            "busy": False,
                        }
                    )
                except Exception as exc:
                    dropped_labels.append(f"{slabel} 번장")
                    sessions.append(
                        {
                            "store_id": sid,
                            "channel": "bunjang",
                            "account_id": "default",
                            "label": f"{slabel} 번장",
                            "status": f"확인 불가 ({exc})",
                            "logged_in": False,
                            "busy": False,
                        }
                    )
                finally:
                    bj_lock.release()

            # 2) Band Account 1 (default) & Account 2 (slot2)
            band_root = self._resolve_store_band_root(sid)
            accounts_store = BandAccounts(band_root)
            loaded_accounts = {a.id: a for a in accounts_store.load()}
            for acc_id, acc_short in (("default", "밴드1"), ("slot2", "밴드2")):
                full_label = f"{slabel} {acc_short}"
                bd_lock = self._get_channel_session_lock(sid, "band", acc_id)
                if not bd_lock.acquire(blocking=False):
                    sessions.append(
                        {
                            "store_id": sid,
                            "channel": "band",
                            "account_id": acc_id,
                            "label": full_label,
                            "status": "BUSY",
                            "logged_in": True,
                            "busy": True,
                        }
                    )
                    continue
                try:
                    account = loaded_accounts.get(acc_id)
                    bs_state: dict[str, Any] = {}
                    if account is not None:
                        bs_session = accounts_store.session(account)
                        bs_state = bs_session.status()
                        if (
                            ensure_damine_permission_tab
                            and sid == "damine"
                            and acc_id == "default"
                            and bs_state.get("logged_in_page")
                            and not bs_state.get("permission_tab_ready")
                        ):
                            restored = bs_session.ensure_permission_tab(MEMBER_PERMISSION_URL)
                            bs_state["permission_tab_ready"] = bool(
                                restored.get("permission_tab_ready")
                            )
                    raw = (
                        str(open_fn("band", f"status:{acc_id}") or "").strip()
                        if callable(open_fn)
                        else ""
                    )
                    ondemand_idle = bool(
                        bs_state.get("session_valid")
                        and not bs_state.get("connected")
                    )
                    if ondemand_idle:
                        raw = str(
                            bs_state.get("status_label") or "대기 중 (온디맨드)"
                        )
                    logged_in = bool(
                        bs_state.get("logged_in_page")
                        or ondemand_idle
                        or (
                            raw
                            and (
                                "로그인됨" in raw
                                or "세션 유효" in raw
                                or "온디맨드" in raw
                            )
                            and ("미확인" not in raw)
                            and ("필요" not in raw)
                            and ("만료" not in raw)
                        )
                    )
                    if not logged_in:
                        dropped_labels.append(full_label)
                    entry: dict[str, Any] = {
                        "store_id": sid,
                        "channel": "band",
                        "account_id": acc_id,
                        "label": full_label,
                        "status": raw or ("로그인됨" if logged_in else "로그인 필요"),
                        "logged_in": logged_in,
                        "connected": bool(bs_state.get("connected", False)),
                        "idle": bool(bs_state.get("idle", False)),
                        "session_valid": bool(bs_state.get("session_valid", False)),
                        "auth_wall": bool(bs_state.get("auth_wall", False)),
                        "open_band_tabs": int(bs_state.get("open_band_tabs") or 0),
                        "busy": False,
                    }
                    if sid == "damine" and acc_id == "default":
                        entry["permission_tab_ready"] = bool(
                            bs_state.get("permission_tab_ready", False)
                        )
                    sessions.append(entry)
                except Exception as exc:
                    dropped_labels.append(full_label)
                    sessions.append(
                        {
                            "store_id": sid,
                            "channel": "band",
                            "account_id": acc_id,
                            "label": full_label,
                            "status": f"확인 불가 ({exc})",
                            "logged_in": False,
                            "busy": False,
                        }
                    )
                finally:
                    bd_lock.release()

        snapshot = {
            "checked_at": kst_now().isoformat(timespec="seconds"),
            "total_sessions": len(sessions),
            "logged_in_count": sum(1 for s in sessions if s.get("logged_in")),
            "dropped_count": len(dropped_labels),
            "dropped_labels": dropped_labels,
            "sessions": sessions,
        }
        with self._lock:
            self._session_watchdog_snapshot = snapshot

        if notify_on_logout and dropped_labels:
            alert_key = "|".join(sorted(dropped_labels))
            now_mono = time.monotonic()
            should_alert = (
                alert_key != self._session_watchdog_last_alert_key
                or (now_mono - self._session_watchdog_last_alert_mono) >= 10800.0
            )
            if should_alert:
                self._session_watchdog_last_alert_key = alert_key
                self._session_watchdog_last_alert_mono = now_mono
                msg = (
                    f"{', '.join(dropped_labels)} 로그인이 풀렸습니다. "
                    "서버 세션 재로그인이 필요합니다."
                )
                self._append_live_op(
                    source="hub",
                    kind="channel_session_logout_alert",
                    message=msg,
                )
                self._event_bus.publish(
                    "channel_session_logout_alert",
                    "hub",
                    {
                        "dropped_labels": dropped_labels,
                        "dropped_count": len(dropped_labels),
                        "message": msg,
                        "checked_at": snapshot["checked_at"],
                    },
                )
        elif not dropped_labels:
            self._session_watchdog_last_alert_key = ""

        return snapshot

    def _get_remote_login_manager(self) -> Any:
        if self._remote_login_manager is None:
            from nnos.hub.remote_login_bridge import RemoteChromeLoginManager

            self._remote_login_manager = RemoteChromeLoginManager(self)
        return self._remote_login_manager

    def start_remote_login(
        self,
        store_id: str,
        channel: str,
        account_id: str = "default",
    ) -> dict[str, Any]:
        from nnos.domain.damine_lockout import is_damine_lockout_window_kst

        if is_damine_lockout_window_kst():
            raise RuntimeError(
                "다미네 9시/22시 마감 보호 구간에는 원격 로그인을 시작할 수 없습니다."
            )
        return self._get_remote_login_manager().start_session(
            store_id, channel, account_id
        )

    def capture_remote_login_frame(self, session_id: str) -> dict[str, Any]:
        return self._get_remote_login_manager().capture_frame(session_id)

    def dispatch_remote_login_input(
        self,
        session_id: str,
        action: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return self._get_remote_login_manager().dispatch_input(
            session_id, action, payload or {}
        )

    def stop_remote_login(self, session_id: str) -> dict[str, Any]:
        return self._get_remote_login_manager().stop_session(session_id)

    def get_remote_login_status(self) -> dict[str, Any]:
        return self._get_remote_login_manager().status()

    def _maybe_run_channel_session_watchdog(self) -> bool:
        """Run 1-hour channel session health check + Damine permission pin-tab keepalive."""
        now_mono = time.monotonic()
        if self._session_watchdog_last_mono == 0.0:
            if (now_mono - self._started_at) < 120.0:
                return False
        elif (now_mono - self._session_watchdog_last_mono) < self._session_watchdog_interval_sec:
            return False

        now = kst_now()
        # Stay completely out of Damine's 20:55 ~ 22:05 closing window.
        if (
            (now.hour == 20 and now.minute >= 55)
            or now.hour == 21
            or (now.hour == 22 and now.minute <= 5)
        ):
            return False

        with self._lock:
            active = getattr(self, "_watchdog_thread", None)
            if active is not None and active.is_alive():
                return False
            self._session_watchdog_last_mono = now_mono

            def _bg() -> None:
                try:
                    self.check_all_channel_sessions(
                        ensure_damine_permission_tab=True,
                        notify_on_logout=True,
                    )
                except Exception as exc:
                    logger.warning("Channel session watchdog background run failed: %s", exc)
                finally:
                    with self._lock:
                        self._watchdog_thread = None

            t = threading.Thread(
                target=_bg,
                name="nnos-session-watchdog",
                daemon=True,
            )
            self._watchdog_thread = t
            t.start()
        return True

    def _maybe_run_damine_2105_winner_mentions(self) -> bool:
        """Server-owned 21:05 KST automatic closing winner-mention scheduler for Damine."""
        from nnos.hub.services.closing_service import maybe_run_damine_2105_winner_mentions

        return maybe_run_damine_2105_winner_mentions(self)

    def _maybe_run_damine_comment_permission(self) -> bool:
        """Server-owned Damine 21:00 close / 21:30 reopen Pre-Arm & Fire scheduler."""
        from nnos.hub.services.closing_service import maybe_run_damine_comment_permission

        return maybe_run_damine_comment_permission(self)
        from nnos.domain.damine_lockout import damine_band_comment_plan

        with self._lock:
            runtime = self._runtimes.get("damine")
            active_thread = self._damine_permission_thread
            retry_after = self._damine_permission_retry_after
        if runtime is None:
            return False
        if active_thread is not None and active_thread.is_alive():
            return False
        if time.monotonic() < retry_after:
            return False

        plan = damine_band_comment_plan(
            kst_now(),
            self._damine_comment_completed_dates(runtime),
        )
        if plan is None:
            return False
        checkpoint_key, target_label, execute_at_kst = plan
        command = getattr(runtime, "set_band_comment_permission", None)
        if not callable(command):
            return False

        def _worker() -> None:
            from nnos.domain.enums import SchedulerTaskStatus
            from nnos.ledger.checkpoint_repo import CheckpointRepository

            now = kst_now()
            succeeded = False
            detail: dict[str, Any] = {"permission": target_label, "owner": "hub_server"}
            try:
                with self._acquire_channel_session_lock("damine", "band", "default"):
                    res = command(
                        target_label,
                        background=True,
                        execute_at_kst=execute_at_kst,
                    )
                succeeded = True
                if isinstance(res, dict):
                    detail["changed"] = bool(res.get("changed"))
                    detail["already_set"] = bool(res.get("already_set"))
                    if res.get("fired_at_kst"):
                        detail["fired_at_kst"] = str(res["fired_at_kst"])
                    if res.get("verified_at_kst"):
                        detail["verified_at_kst"] = str(res["verified_at_kst"])
                with self._lock:
                    self._damine_permission_retry_after = 0.0
            except Exception as exc:
                detail["error"] = f"{type(exc).__name__}: {exc}"
                with self._lock:
                    self._damine_permission_retry_after = time.monotonic() + 15.0
                logger.warning("Server Damine 21:00/21:30 permission failed: %s", exc)
            finally:
                try:
                    CheckpointRepository(runtime.db).upsert_checkpoint(
                        checkpoint_key,
                        status=(
                            SchedulerTaskStatus.SUCCEEDED
                            if succeeded
                            else SchedulerTaskStatus.FAILED
                        ),
                        last_planned_for_date=now.date().isoformat() if succeeded else "",
                        last_started_at=now.isoformat(timespec="seconds"),
                        last_succeeded_at=(
                            now.isoformat(timespec="seconds") if succeeded else None
                        ),
                        detail=detail,
                    )
                except Exception:
                    logger.debug("Damine permission checkpoint save failed", exc_info=True)
                msg = (
                    f"다미네 밴드 댓글 권한 [{target_label}] 완료"
                    if succeeded
                    else f"다미네 밴드 댓글 권한 [{target_label}] 실패: {detail.get('error', '')}"
                )
                self._append_live_op(
                    source="band",
                    kind="damine_comment_permission",
                    message=msg,
                    store_id="damine",
                )
                self._event_bus.publish(
                    "damine_comment_permission",
                    "damine",
                    {"ok": succeeded, "target_label": target_label, "detail": detail},
                )
                with self._lock:
                    self._damine_permission_thread = None

        thread = threading.Thread(
            target=_worker,
            name="nnos-hub-damine-permission",
            daemon=True,
        )
        with self._lock:
            self._damine_permission_thread = thread
        thread.start()
        return True

    def set_damine_band_comment_permission(
        self,
        store_id: str,
        *,
        target_label: str,
    ) -> dict[str, Any]:
        """Execute Damine comment permission change directly on the 24h server PC."""
        from nnos.channels.band.shell_band.band_winner_mention import (
            assert_damine_leader_scope,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        command = getattr(runtime, "set_band_comment_permission", None)
        if not callable(command):
            raise RuntimeError("밴드 댓글 권한 변경 런타임이 연결되지 않았습니다.")
        with self._acquire_channel_session_lock(store_id, "band", "default"):
            res = command(str(target_label or "").strip(), background=True)
        self._append_live_op(
            source="band",
            kind="damine_comment_permission_manual",
            message=f"다미네 댓글 권한 수동 변경: {target_label}",
            store_id=store_id,
        )
        return res if isinstance(res, dict) else {"ok": True, "result": res}

    def post_damine_winner_mentions_batch(
        self,
        store_id: str,
        *,
        rows: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Execute confirmed winner @mention comments on the 24h server PC (Account 1)."""
        from nnos.channels.band.shell_band.band_winner_mention import (
            assert_damine_leader_scope,
        )

        assert_damine_leader_scope(store_id, "default")
        with self._lock:
            runtime = self._runtimes.get(store_id)
        if runtime is None:
            raise KeyError(f"Unknown store_id: {store_id}")
        command = getattr(runtime, "post_band_winner_mentions", None)
        if not callable(command):
            raise RuntimeError("낙찰자 댓글 등록 런타임이 연결되지 않았습니다.")
        with self._acquire_channel_session_lock(store_id, "band", "default"):
            raw_results = command(tuple(rows), account_id="default", background=True)
        items = [
            {
                "post_url": getattr(r, "post_url", ""),
                "buyer_nickname": getattr(r, "buyer_nickname", ""),
                "winning_price_krw": int(getattr(r, "winning_price_krw", 0) or 0),
                "mention_selected": bool(getattr(r, "mention_selected", False)),
                "status": str(getattr(r, "status", "FAILED")),
                "error": str(getattr(r, "error", "")),
                "amount_token": str(getattr(r, "amount_token", "")),
                "comment_text": str(getattr(r, "comment_text", "")),
            }
            for r in (raw_results or ())
        ]
        posted = sum(1 for item in items if item["status"] == "POSTED")
        failed = sum(1 for item in items if item["status"] == "FAILED")
        skipped = sum(1 for item in items if item["status"] == "SKIPPED")
        self._append_live_op(
            source="band",
            kind="damine_winner_mentions_batch",
            message=f"다미네 낙찰 댓글 일괄 처리: 등록 {posted} · 실패 {failed} · 제외 {skipped}",
            store_id=store_id,
        )
        return {
            "ok": failed == 0,
            "posted": posted,
            "failed": failed,
            "skipped": skipped,
            "results": items,
        }

    def _maybe_run_daily_backup(self) -> dict[str, Any] | None:
        if self._mode == "v3_fastapi_hub":
            # MaintenanceScheduler owns 04:00 SQLite backups + GDrive mirroring in v3 server mode.
            return None
        now = kst_now()
        today = now.strftime("%Y%m%d")
        if now.hour < 4 or self._last_backup_date == today:
            return None
        return self.run_daily_sqlite_backup(force=False)

    def run_daily_sqlite_backup(
        self,
        *,
        force: bool = False,
        retention_days: int = 14,
    ) -> dict[str, Any]:
        """Create safe online SQLite WAL backups for all mounted stores and prune old copies."""
        now = kst_now()
        today = now.strftime("%Y%m%d")
        if not force and self._last_backup_date == today:
            return {"ok": True, "skipped": True, "date": today, "stores": {}}

        gdrive_root_raw = os.environ.get("NNOS_GDRIVE_BACKUP_DIR", "").strip()
        gdrive_root = Path(gdrive_root_raw) if gdrive_root_raw else None
        keep = max(1, int(retention_days))

        with self._lock:
            runtimes_copy = dict(self._runtimes)

        results: dict[str, Any] = {}
        for sid, rt in runtimes_copy.items():
            db = getattr(rt, "db", None)
            db_path = Path(str(getattr(db, "db_path", "") or ""))
            if not db_path.is_file():
                results[sid] = {"ok": False, "error": "db_path not found"}
                continue
            roots = self._resolve_media_roots(rt)
            base_root = roots[0] if roots else db_path.parent
            backup_dir = base_root / "backups" / "daily"
            backup_dir.mkdir(parents=True, exist_ok=True)
            dest_file = backup_dir / f"nnos_{today}.sqlite3"
            tmp_file = backup_dir / f"nnos_{today}.sqlite3.tmp"
            try:
                src_conn = sqlite3.connect(str(db_path), timeout=15.0)
                dst_conn = sqlite3.connect(str(tmp_file))
                try:
                    src_conn.backup(dst_conn)
                finally:
                    dst_conn.close()
                    src_conn.close()
                tmp_file.replace(dest_file)
                verify_res = verify_sqlite_backup(dest_file)
                if not verify_res.get("ok"):
                    results[sid] = {
                        "ok": False,
                        "path": str(dest_file),
                        "integrity_ok": False,
                        "quick_check": verify_res.get("quick_check", "failed"),
                        "error": verify_res.get("error", "PRAGMA quick_check failed"),
                    }
                    continue

                # Prune old daily backups beyond retention_days
                existing = sorted(backup_dir.glob("nnos_*.sqlite3"), reverse=True)
                for stale in existing[keep:]:
                    try:
                        stale.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.debug(
                            "Ignored %s in run_daily_sqlite_backup: %s",
                            type(exc).__name__, exc,
                        )

                mirrored_to = ""
                if gdrive_root is not None:
                    try:
                        mirror_dir = gdrive_root / sid
                        mirror_dir.mkdir(parents=True, exist_ok=True)
                        mirror_dest = mirror_dir / dest_file.name
                        shutil.copy2(dest_file, mirror_dest)
                        mirrored_to = str(mirror_dest)
                    except OSError as exc:
                        logger.warning("Google Drive backup mirror failed (%s): %s", sid, exc)

                wal_checkpoint_ok = False
                try:
                    cp_conn = sqlite3.connect(str(db_path), timeout=10.0)
                    try:
                        cp_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                        wal_checkpoint_ok = True
                    finally:
                        cp_conn.close()
                except Exception as cp_exc:
                    logger.debug("SQLite WAL checkpoint skipped (%s): %s", sid, cp_exc)

                thumb_prune = prune_disk_thumb_cache(base_root / ".thumb_cache")

                results[sid] = {
                    "ok": True,
                    "path": str(dest_file),
                    "size_mb": round(dest_file.stat().st_size / (1024 * 1024), 2),
                    "mirrored_to": mirrored_to,
                    "integrity_ok": True,
                    "quick_check": verify_res.get("quick_check", "ok"),
                    "wal_checkpoint_ok": wal_checkpoint_ok,
                    "thumb_cache_pruned": thumb_prune.get("removed_files", 0),
                }
            except Exception as exc:
                results[sid] = {"ok": False, "error": str(exc)}

        self._last_backup_date = today
        payload = {
            "ok": all(v.get("ok") for v in results.values()) if results else False,
            "date": today,
            "stores": results,
            "captured_at": now.isoformat(timespec="seconds"),
        }
        self._event_bus.publish("hub_backup_completed", "all", payload)
        return payload


    def get_hub_logs_tail(self, *, lines: int = 120) -> dict[str, Any]:
        """Return the last ``lines`` lines of the persistent rotating hub log file."""
        limit = max(1, min(500, int(lines)))
        candidates: list[Path] = []
        env_log = os.environ.get("NNOS_HUB_LOG_FILE", "").strip()
        if env_log:
            candidates.append(Path(env_log))
        with self._lock:
            runtimes_copy = dict(self._runtimes)
        for rt in runtimes_copy.values():
            roots = self._resolve_media_roots(rt)
            if roots:
                candidates.append(roots[0] / "logs" / "hub.log")
                break
        candidates.append(Path.cwd() / "logs" / "hub.log")

        for cand in candidates:
            if cand.is_file():
                try:
                    text = cand.read_text(encoding="utf-8", errors="replace")
                    all_lines = text.splitlines()
                    tail = all_lines[-limit:]
                    return {
                        "ok": True,
                        "log_file": str(cand),
                        "total_lines": len(all_lines),
                        "lines": tail,
                    }
                except OSError as exc:
                    return {"ok": False, "log_file": str(cand), "error": str(exc), "lines": []}
        return {"ok": True, "log_file": "", "total_lines": 0, "lines": []}

__all__ = ["HeadlessHubDaemon"]

"""Clean lifecycle bridge between FastAPI v3 Server and Zero-Qt HeadlessHubDaemon."""

from __future__ import annotations

import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from nnos.hub.event_bus import HubEventBus
from nnos.v3_server.config import ServerSettings
from nnos.v3_server.job_queue import JobRecord, SerialJobQueue

logger = logging.getLogger(__name__)


class DaemonBridge:
    """Optionally boots HeadlessHubDaemon for live Band/Bunjang CDP & 21:00 closing."""

    def __init__(
        self,
        settings: ServerSettings,
        event_bus: HubEventBus,
        *,
        daemon: Any | None = None,
    ) -> None:
        self._settings = settings
        self._event_bus = event_bus
        self._daemon: Any | None = daemon
        self._boot_error: str | None = None
        self._stop_event = threading.Event()

    @property
    def is_attached(self) -> bool:
        return self._daemon is not None

    @property
    def daemon(self) -> Any | None:
        return self._daemon

    def _cleanup_bunjang_orphan_chromes(self) -> None:
        if self._settings.dry_run:
            return
        try:
            from nnos.v3_server.maintenance import cleanup_stale_chrome_processes

            roots = [
                cfg.data_dir / "profiles" / "bunjang"
                for cfg in self._settings.stores.values()
                if getattr(cfg, "data_dir", None) is not None
            ]
            if roots:
                res = cleanup_stale_chrome_processes(roots, dry_run=False)
                terminated = res.get("terminated_pids") or []
                if terminated:
                    logger.info(
                        "Cleaned up %d orphan Bunjang Chrome process(es): %s",
                        len(terminated),
                        terminated,
                    )
        except Exception as exc:
            logger.warning("Orphan Bunjang Chrome cleanup ignored: %s", exc)

    @staticmethod
    def _validate_runtime_database_path(
        store_id: str,
        store_config: Any,
        runtime: Any,
        opened_paths: dict[Path, str],
    ) -> None:
        """Reject FastAPI/daemon DB path splits and accidental cross-store DB sharing."""
        expected = Path(store_config.db_path).resolve(strict=False)
        actual = Path(runtime.db.db_path).resolve(strict=False)
        other_store = opened_paths.get(actual)
        if other_store is not None and other_store != store_id:
            raise RuntimeError(
                f"Stores {other_store} and {store_id} resolve to the same SQLite database: {actual}"
            )
        if actual != expected:
            raise RuntimeError(
                f"Store DB path mismatch for {store_id}: API registry={expected}, "
                f"daemon runtime={actual}"
            )
        opened_paths[actual] = store_id

    def start(self) -> None:
        if self._daemon is not None:
            return
        if not self._settings.attach_daemon:
            logger.info("DaemonBridge running in detached mode (NNOS_ATTACH_DAEMON=false).")
            return
        self._cleanup_bunjang_orphan_chromes()
        try:
            from nnos.bootstrap import build_runtime
            from nnos.config.paths import StorageConfig
            from nnos.hub.daemon import HeadlessHubDaemon

            os.environ["NNOS_CHROME_BACKGROUND_MODE"] = "true"
            os.environ.setdefault("NNOS_SERVER_HEADLESS_HUB", "1")
            os.environ.setdefault("NNOS_DISABLE_LOCAL_SIGLIP", "1")
            os.environ.setdefault("NNOS_SQLITE_CACHE_KB", "8000")
            runtimes: dict[str, Any] = {}
            opened_db_paths: dict[Path, str] = {}
            for store_id, cfg in self._settings.stores.items():
                storage = StorageConfig.load(app_root=cfg.data_dir)
                rt = build_runtime(
                    storage_config=storage,
                    plain_description=cfg.is_damine,
                    force_disable_watermark=cfg.is_damine,
                    store_id=store_id,
                )
                self._validate_runtime_database_path(
                    store_id,
                    cfg,
                    rt,
                    opened_db_paths,
                )
                set_bg = getattr(rt, "set_chrome_background_mode", None)
                if callable(set_bg):
                    set_bg(True)
                runtimes[store_id] = rt

            self._daemon = HeadlessHubDaemon(
                runtimes=runtimes,
                event_bus=self._event_bus,
                mode="v3_fastapi_hub",
            )
            self._daemon.start()
            logger.info("HeadlessHubDaemon attached and started (%s).", list(runtimes))
            if self._settings.env != "test" and not self._settings.dry_run:
                self._spawn_cache_prewarm(list(runtimes.keys()))
        except Exception as exc:
            self._boot_error = str(exc)
            logger.exception("Failed to attach HeadlessHubDaemon: %s", exc)

    def _spawn_cache_prewarm(self, store_ids: list[str]) -> None:
        import threading

        def _prewarm() -> None:
            from nnos.v3_server.cache import get_hub_cache

            daemon = self._daemon
            if daemon is None:
                return
            cache = get_hub_cache()
            for sid in store_ids:
                try:
                    cache.get_or_set_swr(
                        f"mc:{sid}", 5.0, 300.0, lambda s=sid: dict(daemon.get_mission_control(s))
                    )
                    cache.get_or_set_swr(
                        f"live:{sid}", 5.0, 300.0, lambda s=sid: dict(daemon.get_live_ops_status(s))
                    )
                    cache.get_or_set_swr(
                        f"band:{sid}:500",
                        10.0,
                        300.0,
                        lambda s=sid: dict(daemon.get_band_overview(s, limit=500)),
                    )
                except Exception as exc:
                    logger.debug("Cache prewarm skipped for %s: %s", sid, exc)

        threading.Thread(target=_prewarm, name="nnos-cache-prewarm", daemon=True).start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._daemon is not None:
            try:
                self._daemon.stop(timeout_sec=3.0)
            except Exception as exc:
                logger.warning("Error stopping HeadlessHubDaemon: %s", exc)
        self._cleanup_bunjang_orphan_chromes()

    def status_snapshot(self) -> dict[str, Any]:
        if self._daemon is None:
            return {
                "attached": False,
                "attach_requested": self._settings.attach_daemon,
                "boot_error": self._boot_error,
                "loop_running": False,
                "stores": list(self._settings.stores.keys()),
            }
        return {
            "attached": True,
            "attach_requested": self._settings.attach_daemon,
            "boot_error": None,
            "loop_running": bool(self._daemon.is_loop_running),
            "uptime_sec": round(float(self._daemon.uptime_sec), 1),
            "stores": list(self._daemon.store_ids),
        }

    def register_job_handlers(self, job_queue: SerialJobQueue) -> None:
        """Bind core channel automation jobs to the serialized worker queue."""
        job_queue.register_handler("band_scan", self._handle_band_scan)
        job_queue.register_handler("bunjang_sync", self._handle_bunjang_sync)
        job_queue.register_handler("band_rotation_publish", self._handle_band_rotation)

    def _require_daemon(self, job: JobRecord) -> Any | None:
        if self._settings.dry_run or self._daemon is None:
            return None
        return self._daemon

    def _wait_for_job_completion(
        self,
        initial: dict[str, Any],
        status_fn: Any,
        store_id: str,
        *,
        timeout_sec: float = 1800.0,
    ) -> dict[str, Any]:
        """Wait for spawned daemon thread to reach terminal status using interruptible Event."""
        if not callable(status_fn):
            return initial
        deadline = time.monotonic() + timeout_sec
        current = dict(initial)
        wait_step = 0.25
        while time.monotonic() < deadline and not self._stop_event.is_set():
            status = str(current.get("status") or "").upper()
            if status in {"COMPLETED", "FAILED", "CANCELLED", "IDLE", "SKIPPED_LOCKOUT"}:
                return current
            if self._stop_event.wait(timeout=wait_step):
                break
            wait_step = min(1.0, wait_step * 1.25)
            snap = status_fn(store_id)
            if isinstance(snap, dict):
                current = dict(snap)
        return current

    def _handle_band_scan(self, job: JobRecord) -> dict[str, Any]:
        d = self._require_daemon(job)
        if d is None:
            return {"dry_run": True, "action": "band_scan", "store_id": job.store_id}
        mode = str(job.payload.get("mode", "incremental"))
        days = int(job.payload.get("days", 3) or 3)
        try:
            res = dict(d.start_band_scan(job.store_id, mode=mode, days=days))
        except TypeError:
            res = dict(d.start_band_scan(job.store_id, mode=mode))
        return self._wait_for_job_completion(
            res, getattr(d, "get_band_scan_status", None), job.store_id
        )

    def _handle_bunjang_sync(self, job: JobRecord) -> dict[str, Any]:
        d = self._require_daemon(job)
        if d is None:
            return {"dry_run": True, "action": "bunjang_sync", "store_id": job.store_id}
        mode = str(job.payload.get("mode", "full"))
        res = dict(d.start_bunjang_full_sync(job.store_id, mode=mode))
        return self._wait_for_job_completion(
            res, getattr(d, "get_bunjang_sync_status", None), job.store_id
        )

    def _handle_band_rotation(self, job: JobRecord) -> dict[str, Any]:
        d = self._require_daemon(job)
        sku_ids = [str(s) for s in job.payload.get("sku_ids", [])]
        if d is None:
            return {
                "dry_run": True,
                "action": "band_rotation_publish",
                "store_id": job.store_id,
                "sku_count": len(sku_ids),
            }
        raw_price = job.payload.get("start_price_krw")
        start_price = int(raw_price) if raw_price is not None and int(raw_price) > 0 else None
        res = dict(
            d.start_rotation_publish(
                job.store_id,
                sku_ids=sku_ids,
                schedule_date=str(job.payload.get("schedule_date") or ""),
                start_time=str(job.payload.get("start_time") or "10:00"),
                interval_minutes=int(job.payload.get("interval_minutes") or 0),
                start_price_krw=start_price,
                account_mode=str(job.payload.get("account_mode") or "both"),
            )
        )
        return self._wait_for_job_completion(
            res, getattr(d, "get_rotation_publish_status", None), job.store_id
        )

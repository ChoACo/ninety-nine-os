"""Background 60s CPU/RAM overload protection guard."""

from __future__ import annotations

import gc
import logging
import shutil
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from nnos.v3_server.system.metrics import get_system_metrics

log = logging.getLogger("nnos.v3_server.system.overload_guard")
_KST = timezone(timedelta(hours=9))


class SystemOverloadGuard:
    """Background 60s monitor protecting Server PC from sustained CPU/RAM overload."""

    def __init__(
        self,
        *,
        daemon_bridge: Any = None,
        notifications: Any = None,
        interval_sec: float = 60.0,
        cpu_threshold: float = 88.0,
        ram_threshold: float = 90.0,
        sustained_ticks: int = 3,
        cooldown_sec: float = 600.0,
        daily_reboot_time: str = "03:00",
        disk_check_path: Path | None = None,
        disk_warn_free_gb: float = 15.0,
        heartbeat_ping_url: str = "",
        enabled: bool = True,
    ) -> None:
        self._daemon_bridge = daemon_bridge
        self._notifications = notifications
        self._interval_sec = interval_sec
        self._cpu_threshold = cpu_threshold
        self._ram_threshold = ram_threshold
        self._sustained_ticks = sustained_ticks
        self._cooldown_sec = cooldown_sec
        self._daily_reboot_time = daily_reboot_time
        self._disk_check_path = disk_check_path
        self._disk_warn_free_gb = max(1.0, float(disk_warn_free_gb))
        self._heartbeat_ping_url = heartbeat_ping_url.strip()
        self._last_disk_warn_mono = 0.0
        self._last_heartbeat_mono = 0.0
        self._enabled = enabled
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._consecutive_high = 0
        self._last_action_mono = 0.0
        self._total_interventions = 0
        self._last_action_at = ""
        self._last_action_reason = ""
        self._last_metrics: dict[str, Any] = get_system_metrics()
        self._boot_config: dict[str, Any] = {
            "autologon_ok": False,
            "daily_reboot_ok": False,
            "daily_reboot_time": daily_reboot_time,
        }

    def start(self) -> None:
        if not self._enabled or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="nnos-system-guard", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def set_boot_config(self, cfg: dict[str, Any]) -> None:
        with self._lock:
            self._boot_config = dict(cfg)

    def _run_loop(self) -> None:
        while not self._stop.wait(self._interval_sec):
            try:
                self.evaluate_sample(get_system_metrics(bucket="guard"))
                self._check_disk_headroom()
                self._send_heartbeat_ping()
            except Exception as exc:
                log.debug("SystemOverloadGuard tick error: %s", exc)

    def _check_disk_headroom(self) -> None:
        if self._disk_check_path is None:
            return
        try:
            usage = shutil.disk_usage(self._disk_check_path)
            free_gb = usage.free / (1024**3)
        except Exception:
            return
        if free_gb >= self._disk_warn_free_gb:
            return
        now = time.monotonic()
        if self._last_disk_warn_mono > 0.0 and (now - self._last_disk_warn_mono) < 3600.0:
            return
        self._last_disk_warn_mono = now
        msg = f"디스크 여유 공간 부족 ({free_gb:.1f}GB < {self._disk_warn_free_gb:.0f}GB)"
        log.warning("Low disk headroom: %s", msg)
        try:
            if self._notifications is not None and hasattr(self._notifications, "record"):
                self._notifications.record(
                    level="warning",
                    category="storage",
                    title="⚠️ 서버 디스크 여유 공간 부족",
                    message=msg,
                    store_id="system",
                )
        except Exception:
            pass

    def _send_heartbeat_ping(self) -> None:
        if not self._heartbeat_ping_url:
            return
        now = time.monotonic()
        if self._last_heartbeat_mono > 0.0 and (now - self._last_heartbeat_mono) < 300.0:
            return
        self._last_heartbeat_mono = now
        try:
            req = urllib.request.Request(self._heartbeat_ping_url, method="GET")
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception as exc:
            log.debug("Heartbeat ping failed: %s", exc)

    def evaluate_sample(self, metrics: dict[str, Any], *, now_mono: float | None = None) -> bool:
        """Evaluate one CPU/RAM sample; returns True if overload intervention fired."""
        now = time.monotonic() if now_mono is None else now_mono
        cpu = float(metrics.get("cpu_pct", 0.0))
        ram = float(metrics.get("ram_used_pct", 0.0))
        high = cpu >= self._cpu_threshold or ram >= self._ram_threshold

        should_act = False
        reason = ""
        with self._lock:
            self._last_metrics = dict(metrics)
            if high:
                self._consecutive_high += 1
            else:
                self._consecutive_high = 0
            cooled = (
                self._last_action_mono == 0.0
                or (now - self._last_action_mono) >= self._cooldown_sec
            )
            if self._consecutive_high >= self._sustained_ticks and cooled:
                should_act = True
                self._last_action_mono = now
                self._total_interventions += 1
                self._last_action_at = datetime.now(_KST).isoformat(timespec="seconds")
                reason = (
                    f"CPU {cpu:.1f}% / RAM {ram:.1f}% 지속 과부하 -> 유휴 크롬·메모리 자동 정리"
                )
                self._last_action_reason = reason

        if should_act:
            self._execute_intervention(reason)
        return should_act

    def _execute_intervention(self, reason: str) -> None:
        from nnos.domain.damine_lockout import is_damine_lockout_window_kst

        if is_damine_lockout_window_kst():
            log.info("Overload guard deferred Chrome cleanup during Damine lockout window")
            return
        log.warning("Overload guard triggered: %s", reason)
        try:
            gc.collect()
            bridge = self._daemon_bridge
            if bridge is not None and getattr(bridge, "is_attached", False):
                daemon = getattr(bridge, "daemon", None)
                if daemon is not None:
                    cleanup_fn = getattr(daemon, "cleanup_stale_chrome", None) or getattr(
                        daemon, "cleanup_idle_chrome", None
                    )
                    if callable(cleanup_fn):
                        cleanup_fn()
        except Exception as exc:
            log.warning("Overload cleanup error: %s", exc)
        try:
            notifs = self._notifications
            if notifs is not None:
                if hasattr(notifs, "record"):
                    notifs.record(
                        level="warning",
                        category="system_guard",
                        title="⚠️ 서버 PC 과부하 보호 작동",
                        message=reason,
                        store_id="system",
                    )
                elif hasattr(notifs, "add"):
                    notifs.add(
                        title="⚠️ 서버 PC 과부하 보호 작동",
                        body=reason,
                        level="warning",
                        store_id="system",
                    )
        except Exception as exc:
            log.warning("Overload notification error: %s", exc)

    def status(self) -> dict[str, Any]:
        fresh = get_system_metrics(bucket="diag")
        with self._lock:
            self._last_metrics = dict(fresh)
            return {
                **fresh,
                "guard_enabled": self._enabled,
                "cpu_threshold": self._cpu_threshold,
                "ram_threshold": self._ram_threshold,
                "consecutive_high": self._consecutive_high,
                "overload_alert": self._consecutive_high >= self._sustained_ticks,
                "total_interventions": self._total_interventions,
                "last_action_at": self._last_action_at,
                "last_action_reason": self._last_action_reason,
                "autologon_ok": bool(self._boot_config.get("autologon_ok", False)),
                "daily_reboot_ok": bool(self._boot_config.get("daily_reboot_ok", False)),
                "daily_reboot_time": str(
                    self._boot_config.get("daily_reboot_time", self._daily_reboot_time)
                ),
            }

"""System resource telemetry, CPU/RAM overload guard, AutoAdminLogon & daily reboot."""

from __future__ import annotations

import ctypes
import gc
import getpass
import logging
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

log = logging.getLogger("nnos.v3_server.system_guard")

_KST = timezone(timedelta(hours=9))
_PREV_CPU_TIMES: tuple[int, int, int] | None = None
_CPU_LOCK = threading.Lock()
_DAILY_REBOOT_TASK_NAME = "NinetyNineOS_v3_Daily_Reboot"


def _filetime_to_int(ft: Any) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _sample_windows_cpu_pct() -> float:
    global _PREV_CPU_TIMES

    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        return 0.0
    cur = (_filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user))
    with _CPU_LOCK:
        prev = _PREV_CPU_TIMES
        _PREV_CPU_TIMES = cur
    if prev is None:
        return 0.0
    d_idle = cur[0] - prev[0]
    d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
    if d_total <= 0:
        return 0.0
    busy = max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0))
    return round(busy, 1)


def _sample_windows_memory() -> tuple[float, float, float]:
    class _MEMSTAT(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_uint32),
            ("dwMemoryLoad", ctypes.c_uint32),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    stat = _MEMSTAT()
    stat.dwLength = ctypes.sizeof(_MEMSTAT)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(stat)):
        return 0.0, 0.0, 0.0
    total_gb = round(stat.ullTotalPhys / (1024**3), 1)
    used_gb = round(max(0, stat.ullTotalPhys - stat.ullAvailPhys) / (1024**3), 1)
    pct = round(float(stat.dwMemoryLoad), 1)
    return used_gb, total_gb, pct


def _sample_windows_os_uptime() -> float:
    try:
        fn = ctypes.windll.kernel32.GetTickCount64
        fn.restype = ctypes.c_uint64
        return round(float(fn()) / 1000.0, 1)
    except Exception:
        return 0.0


def _sample_linux_metrics() -> dict[str, Any]:
    os_uptime = 0.0
    ram_used_gb, ram_total_gb, ram_pct = 0.0, 0.0, 0.0
    try:
        with open("/proc/uptime", encoding="utf-8") as f:
            os_uptime = round(float(f.read().split()[0]), 1)
    except Exception:
        pass
    try:
        mem: dict[str, int] = {}
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2:
                    mem[parts[0].rstrip(":")] = int(parts[1])
        tot_kb = mem.get("MemTotal", 0)
        avail_kb = mem.get("MemAvailable", mem.get("MemFree", 0))
        if tot_kb > 0:
            ram_total_gb = round(tot_kb / (1024**2), 1)
            ram_used_gb = round(max(0, tot_kb - avail_kb) / (1024**2), 1)
            ram_pct = round(((tot_kb - avail_kb) / tot_kb) * 100.0, 1)
    except Exception:
        pass
    cpu_pct = 0.0
    try:
        load1 = os.getloadavg()[0]
        cores = max(1, os.cpu_count() or 1)
        cpu_pct = round(min(100.0, (load1 / cores) * 100.0), 1)
    except Exception:
        pass
    return {
        "cpu_pct": cpu_pct,
        "ram_used_gb": ram_used_gb,
        "ram_total_gb": ram_total_gb,
        "ram_used_pct": ram_pct,
        "os_uptime_sec": os_uptime,
    }


def get_system_metrics() -> dict[str, Any]:
    """Return non-blocking CPU %, RAM GB/%, and OS uptime seconds."""
    if sys.platform == "win32":
        cpu_pct = _sample_windows_cpu_pct()
        ram_used, ram_total, ram_pct = _sample_windows_memory()
        os_uptime = _sample_windows_os_uptime()
        return {
            "cpu_pct": cpu_pct,
            "ram_used_gb": ram_used,
            "ram_total_gb": ram_total,
            "ram_used_pct": ram_pct,
            "os_uptime_sec": os_uptime,
        }
    return _sample_linux_metrics()


def is_damine_reboot_lockout(now_kst: datetime | None = None) -> bool:
    """Protect Damine 20:55 ~ 21:35 KST closing/reopening window."""
    dt = now_kst or datetime.now(_KST)
    mins = dt.hour * 60 + dt.minute
    return (20 * 60 + 55) <= mins <= (21 * 60 + 35)


def ensure_windows_pagefile(
    min_mb: int = 8192,
    max_mb: int = 16384,
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Configure C: SSD pagefile (8GB~16GB) to prevent OOM on 8GB Server PC."""
    spec = f"C:\\pagefile.sys {int(min_mb)} {int(max_mb)}"
    if dry_run or sys.platform != "win32":
        return {"pagefile_ok": True, "pagefile_spec": spec, "dry_run": True}
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\Session Manager\Memory Management",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, "PagingFiles", 0, winreg.REG_MULTI_SZ, [spec])
        return {"pagefile_ok": True, "pagefile_spec": spec}
    except Exception as exc:
        return {"pagefile_ok": False, "pagefile_spec": spec, "error": str(exc)}


def ensure_windows_autologon_and_daily_reboot(
    reboot_time: str = "03:00",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Configure passwordless Windows AutoAdminLogon and daily 03:00 reboot task."""
    result: dict[str, Any] = {
        "ok": False,
        "platform": sys.platform,
        "autologon_ok": False,
        "daily_reboot_ok": False,
        "daily_reboot_time": reboot_time,
        "username": getpass.getuser(),
        "errors": [],
    }
    if dry_run or sys.platform != "win32":
        result["ok"] = True
        result["autologon_ok"] = True
        result["daily_reboot_ok"] = True
        result["pagefile_ok"] = True
        result["pagefile_spec"] = "C:\\pagefile.sys 8192 16384"
        result["dry_run"] = True
        return result

    user = getpass.getuser()
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon",
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            winreg.SetValueEx(key, "AutoAdminLogon", 0, winreg.REG_SZ, "1")
            winreg.SetValueEx(key, "ForceAutoLogon", 0, winreg.REG_SZ, "1")
            winreg.SetValueEx(key, "DefaultUserName", 0, winreg.REG_SZ, user)
            winreg.SetValueEx(key, "DefaultPassword", 0, winreg.REG_SZ, "")
        try:
            with winreg.CreateKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\PasswordLess\Device",
            ) as pkey:
                winreg.SetValueEx(pkey, "DevicePasswordLessBuildVersion", 0, winreg.REG_DWORD, 0)
        except Exception as exc:
            log.debug("PasswordLess registry optional skip: %s", exc)
        result["autologon_ok"] = True
    except Exception as exc:
        result["errors"].append(f"autologon: {exc}")

    try:
        cmd = [
            "schtasks",
            "/Create",
            "/TN",
            _DAILY_REBOOT_TASK_NAME,
            "/TR",
            'shutdown.exe /r /t 15 /f /c "Ninety-Nine OS v3 daily 03:00 reboot"',
            "/SC",
            "DAILY",
            "/ST",
            reboot_time,
            "/RL",
            "HIGHEST",
            "/F",
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
        if proc.returncode == 0:
            result["daily_reboot_ok"] = True
        else:
            err = (proc.stderr or proc.stdout or "schtasks failed").strip()
            result["errors"].append(f"schtasks: {err}")
    except Exception as exc:
        result["errors"].append(f"schtasks: {exc}")

    pf = ensure_windows_pagefile(8192, 16384, dry_run=dry_run)
    result["pagefile_ok"] = bool(pf.get("pagefile_ok", False))
    result["pagefile_spec"] = str(pf.get("pagefile_spec", ""))
    if pf.get("error"):
        result["errors"].append(f"pagefile: {pf['error']}")
    result["ok"] = bool(result["autologon_ok"] and result["daily_reboot_ok"])
    return result


def schedule_windows_reboot(
    *,
    delay_sec: int = 4,
    force: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Schedule a Windows PC reboot after returning the HTTP response."""
    if not force and is_damine_reboot_lockout():
        return {
            "ok": False,
            "blocked_by_lockout": True,
            "message": "다미네 마감 보호 시간(20:55~21:35)입니다. 강제 재부팅만 허용됩니다.",
        }
    if dry_run or sys.platform != "win32":
        return {
            "ok": True,
            "rebooting": True,
            "delay_sec": delay_sec,
            "dry_run": True,
            "message": f"[테스트] {delay_sec}초 후 서버 PC 재부팅 예약됨",
        }

    def _fire() -> None:
        try:
            subprocess.Popen(
                [
                    "shutdown.exe",
                    "/r",
                    "/t",
                    str(max(1, int(delay_sec))),
                    "/f",
                    "/c",
                    "Ninety-Nine OS v3 remote reboot",
                ],
                creationflags=getattr(subprocess, "DETACHED_PROCESS", 0),
            )
        except Exception as exc:
            log.error("Remote reboot spawn failed: %s", exc)

    timer = threading.Timer(1.5, _fire)
    timer.daemon = True
    timer.start()
    return {
        "ok": True,
        "rebooting": True,
        "delay_sec": delay_sec,
        "message": (
            f"{delay_sec}초 후 서버 PC(Windows)가 재부팅됩니다. 약 1~2분 뒤 자동 복구됩니다."
        ),
    }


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
                self.evaluate_sample(get_system_metrics())
            except Exception as exc:
                log.debug("SystemOverloadGuard tick error: %s", exc)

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
            if self._consecutive_high >= self._sustained_ticks and (
                self._last_action_mono == 0.0
                or (now - self._last_action_mono) >= self._cooldown_sec
            ):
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
        log.warning("Overload guard triggered: %s", reason)
        try:
            gc.collect()
            bridge = self._daemon_bridge
            if bridge is not None and getattr(bridge, "is_attached", False):
                daemon = getattr(bridge, "daemon", None)
                if daemon is not None and hasattr(daemon, "cleanup_idle_chrome"):
                    daemon.cleanup_idle_chrome()
        except Exception as exc:
            log.warning("Overload cleanup error: %s", exc)
        try:
            if self._notifications is not None and hasattr(self._notifications, "add"):
                self._notifications.add(
                    title="⚠️ 서버 PC 과부하 보호 작동",
                    body=reason,
                    level="warning",
                    store_id="system",
                )
        except Exception:
            pass

    def status(self) -> dict[str, Any]:
        fresh = get_system_metrics()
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

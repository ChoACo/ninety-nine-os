"""Non-blocking CPU, RAM, and OS uptime telemetry (Windows ctypes + Linux fallback)."""

from __future__ import annotations

import ctypes
import os
import sys
import threading
from typing import Any

_PREV_CPU_BY_BUCKET: dict[str, tuple[int, int, int]] = {}
_CPU_LOCK = threading.Lock()


def _filetime_to_int(ft: Any) -> int:
    return (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)


def _sample_windows_cpu_pct(*, bucket: str = "default") -> float:
    class _FILETIME(ctypes.Structure):
        _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

    idle, kernel, user = _FILETIME(), _FILETIME(), _FILETIME()
    if not ctypes.windll.kernel32.GetSystemTimes(
        ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)
    ):
        return 0.0
    cur = (_filetime_to_int(idle), _filetime_to_int(kernel), _filetime_to_int(user))
    with _CPU_LOCK:
        prev = _PREV_CPU_BY_BUCKET.get(bucket)
        _PREV_CPU_BY_BUCKET[bucket] = cur
    if prev is None:
        return 0.0
    d_idle = cur[0] - prev[0]
    d_total = (cur[1] - prev[1]) + (cur[2] - prev[2])
    if d_total <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1.0 - (d_idle / d_total)) * 100.0)), 1)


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
    return used_gb, total_gb, round(float(stat.dwMemoryLoad), 1)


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


def get_system_metrics(*, bucket: str = "default") -> dict[str, Any]:
    """Return non-blocking CPU %, RAM GB/%, and OS uptime seconds."""
    if sys.platform == "win32":
        cpu_pct = _sample_windows_cpu_pct(bucket=bucket)
        ram_used, ram_total, ram_pct = _sample_windows_memory()
        return {
            "cpu_pct": cpu_pct,
            "ram_used_gb": ram_used,
            "ram_total_gb": ram_total,
            "ram_used_pct": ram_pct,
            "os_uptime_sec": _sample_windows_os_uptime(),
        }
    return _sample_linux_metrics()

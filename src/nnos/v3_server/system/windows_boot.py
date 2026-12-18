"""Windows AutoAdminLogon, daily 03:00 reboot task, and SSD pagefile configuration."""

from __future__ import annotations

import getpass
import logging
import subprocess
import sys
from typing import Any

log = logging.getLogger("nnos.v3_server.system.windows_boot")
_DAILY_REBOOT_TASK_NAME = "NinetyNineOS_v3_Daily_Reboot"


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


def inspect_windows_boot_config(
    reboot_time: str = "03:00",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Read-only check of Windows AutoAdminLogon and daily reboot task without modifying OS."""
    result: dict[str, Any] = {
        "ok": False,
        "platform": sys.platform,
        "autologon_ok": False,
        "daily_reboot_ok": False,
        "daily_reboot_time": reboot_time,
        "username": getpass.getuser(),
        "appliance_mode": False,
    }
    if dry_run or sys.platform != "win32":
        result["ok"] = True
        result["autologon_ok"] = True
        result["daily_reboot_ok"] = True
        result["dry_run"] = True
        return result

    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Windows NT\CurrentVersion\Winlogon",
            0,
            winreg.KEY_READ,
        ) as key:
            val, _ = winreg.QueryValueEx(key, "AutoAdminLogon")
            result["autologon_ok"] = str(val).strip() == "1"
    except Exception:
        result["autologon_ok"] = False

    try:
        proc = subprocess.run(
            ["schtasks", "/Query", "/TN", _DAILY_REBOOT_TASK_NAME],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        result["daily_reboot_ok"] = proc.returncode == 0
    except Exception:
        result["daily_reboot_ok"] = False

    result["ok"] = bool(result["autologon_ok"] and result["daily_reboot_ok"])
    return result


def ensure_windows_autologon_and_daily_reboot(
    reboot_time: str = "03:00",
    *,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Configure passwordless Windows AutoAdminLogon, pagefile, and daily reboot task."""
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
    if not result["autologon_ok"] or not result["daily_reboot_ok"]:
        inspected = inspect_windows_boot_config(reboot_time, dry_run=dry_run)
        result["autologon_ok"] = bool(result["autologon_ok"] or inspected.get("autologon_ok"))
        result["daily_reboot_ok"] = bool(
            result["daily_reboot_ok"] or inspected.get("daily_reboot_ok")
        )
    result["appliance_mode"] = True
    result["ok"] = bool(result["autologon_ok"] and result["daily_reboot_ok"])
    return result

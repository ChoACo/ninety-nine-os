"""Remote Windows PC reboot with Damine closing lockout guard."""

from __future__ import annotations

import logging
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from typing import Any

from nnos.domain.damine_lockout import is_damine_lockout_window_kst

log = logging.getLogger("nnos.v3_server.system.reboot")
_KST = timezone(timedelta(hours=9))


def is_damine_reboot_lockout(now_kst: datetime | None = None) -> bool:
    """Protect Damine 20:55~21:35 & 21:55~22:05 KST windows and canonical close lockouts."""
    dt = now_kst or datetime.now(_KST)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_KST)
    else:
        dt = dt.astimezone(_KST)
    if is_damine_lockout_window_kst(dt):
        return True
    mins = dt.hour * 60 + dt.minute
    return ((20 * 60 + 55) <= mins <= (21 * 60 + 35)) or (
        (21 * 60 + 55) <= mins <= (22 * 60 + 5)
    )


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
            "message": ("다미네 마감 보호 시간(20:55~21:35)입니다. 강제 재부팅만 허용됩니다."),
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

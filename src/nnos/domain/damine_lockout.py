"""Zero-Qt Damine 21:00 close / event-driven reopen (22:00 emergency fallback) rules."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, time

from nnos.domain.entities import KST

DAMINE_BAND_COMMENT_CLOSE_KEY = "damine_band_comment_close_2100"
DAMINE_BAND_COMMENT_OPEN_KEY = "damine_band_comment_open_2130"
BAND_PERMISSION_LEADERS = "리더와 공동리더"
BAND_PERMISSION_ALL_MEMBERS = "모든 멤버"
# Pre-arm dedicated permission tab at 20:57:00 for exact 21:00:00.000 close.
# Block all non-closing Band/Chrome jobs starting at 20:55:00 (5m safety buffer).
DAMINE_PREARM_CLOSE_TIME = time(20, 57, 0)
DAMINE_LOCKOUT_CLOSE_TIME = time(20, 55, 0)
# 21:30 fixed reopen removed (PR-183): reopen runs after mentions + sync + 0 unconfirmed;
# 22:00:00 KST acts as the emergency safety fallback reopen if still closed.
DAMINE_EMERGENCY_OPEN_TIME = time(22, 0, 0)
DAMINE_PREARM_OPEN_TIME = time(21, 57, 0)
DAMINE_LOCKOUT_OPEN_TIME = time(21, 55, 0)


def damine_band_comment_slot(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> tuple[str, str] | None:
    """Return the due Damine comment-permission checkpoint for ``now_kst``."""
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    if time(21, 0) <= current < DAMINE_EMERGENCY_OPEN_TIME:
        if str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") != today:
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS
        return None
    if current >= DAMINE_EMERGENCY_OPEN_TIME:
        if str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") != today:
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS
        return None
    return None


def damine_band_comment_plan(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> tuple[str, str, datetime | None] | None:
    """Return ``(checkpoint_key, target_label, execute_at_kst)`` for 21:00/22:00."""
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    close_done = str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") == today
    open_done = str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") == today

    if not close_done:
        if DAMINE_PREARM_CLOSE_TIME <= current < time(21, 0):
            target_dt = now.replace(hour=21, minute=0, second=0, microsecond=0)
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS, target_dt
        if time(21, 0) <= current < DAMINE_EMERGENCY_OPEN_TIME:
            return DAMINE_BAND_COMMENT_CLOSE_KEY, BAND_PERMISSION_LEADERS, None

    if not open_done:
        if close_done and DAMINE_PREARM_OPEN_TIME <= current < DAMINE_EMERGENCY_OPEN_TIME:
            target_dt = now.replace(hour=22, minute=0, second=0, microsecond=0)
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS, target_dt
        if current >= DAMINE_EMERGENCY_OPEN_TIME:
            return DAMINE_BAND_COMMENT_OPEN_KEY, BAND_PERMISSION_ALL_MEMBERS, None
    return None


def damine_band_lockout_reason(
    now_kst: datetime,
    completed_dates: Mapping[str, str],
) -> str | None:
    """Return a user-facing lockout message during Damine's 20:58~21:00 / 21:58~22:00 window."""
    now = (
        now_kst.replace(tzinfo=KST)
        if now_kst.tzinfo is None
        else now_kst.astimezone(KST)
    )
    today = now.date().isoformat()
    current = now.time()
    close_done = str(completed_dates.get(DAMINE_BAND_COMMENT_CLOSE_KEY) or "") == today
    open_done = str(completed_dates.get(DAMINE_BAND_COMMENT_OPEN_KEY) or "") == today

    if not close_done and time(20, 55, 0) <= current < time(21, 1, 30):
        return (
            "다미네 9시 마감 보호 구간(20:55:00~21:01:30)입니다. "
            "21:00:00 정각 댓글 마감 완료 후 일반 밴드 작업을 실행해 주세요."
        )
    if not open_done and time(21, 55, 0) <= current < time(22, 1, 30):
        return (
            "다미네 22시 비상 댓글 열기 보호 구간(21:55:00~22:01:30)입니다. "
            "22:00:00 댓글 열기 완료 후 일반 밴드 작업을 실행해 주세요."
        )
    return None


def is_damine_lockout_window_kst(now_kst: datetime | None = None) -> bool:
    """Canonical Damine lockout check covering 21:00 close & 22:00 emergency reopen."""
    now = (
        datetime.now(KST)
        if now_kst is None
        else (now_kst.replace(tzinfo=KST) if now_kst.tzinfo is None else now_kst.astimezone(KST))
    )
    current = now.time().replace(tzinfo=None)
    return (
        (time(20, 55, 0) <= current < time(21, 1, 30))
        or (time(21, 55, 0) <= current < time(22, 1, 30))
    )


__all__ = [
    "BAND_PERMISSION_ALL_MEMBERS",
    "BAND_PERMISSION_LEADERS",
    "DAMINE_BAND_COMMENT_CLOSE_KEY",
    "DAMINE_BAND_COMMENT_OPEN_KEY",
    "DAMINE_EMERGENCY_OPEN_TIME",
    "DAMINE_LOCKOUT_CLOSE_TIME",
    "DAMINE_LOCKOUT_OPEN_TIME",
    "DAMINE_PREARM_CLOSE_TIME",
    "DAMINE_PREARM_OPEN_TIME",
    "damine_band_comment_plan",
    "damine_band_comment_slot",
    "damine_band_lockout_reason",
]

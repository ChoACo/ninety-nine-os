"""Backward-compatible facade re-exporting nnos.v3_server.system."""

from __future__ import annotations

from nnos.v3_server.system import (
    SystemOverloadGuard,
    ensure_windows_autologon_and_daily_reboot,
    ensure_windows_pagefile,
    get_system_metrics,
    inspect_windows_boot_config,
    is_damine_reboot_lockout,
    schedule_windows_reboot,
)

__all__ = [
    "SystemOverloadGuard",
    "ensure_windows_autologon_and_daily_reboot",
    "ensure_windows_pagefile",
    "get_system_metrics",
    "inspect_windows_boot_config",
    "is_damine_reboot_lockout",
    "schedule_windows_reboot",
]

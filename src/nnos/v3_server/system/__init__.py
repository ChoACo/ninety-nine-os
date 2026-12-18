"""Modular v3 system telemetry, overload guard, Windows boot & reboot package."""

from __future__ import annotations

from nnos.v3_server.system.metrics import get_system_metrics
from nnos.v3_server.system.overload_guard import SystemOverloadGuard
from nnos.v3_server.system.reboot import (
    is_damine_reboot_lockout,
    schedule_windows_reboot,
)
from nnos.v3_server.system.windows_boot import (
    ensure_windows_autologon_and_daily_reboot,
    ensure_windows_pagefile,
    inspect_windows_boot_config,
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

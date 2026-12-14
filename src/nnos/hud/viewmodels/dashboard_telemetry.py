"""Backward-compatible re-export shim for ``nnos.ledger.dashboard_telemetry_repo`` (PR-85)."""

from __future__ import annotations

from nnos.ledger.dashboard_telemetry_repo import (
    DailyPlatformSalesRow,
    PlatformStatusSnapshot,
    read_daily_platform_sales,
    read_ops_health_summary,
    read_other_channel_month_sales,
    read_platform_status_snapshots,
)

__all__ = [
    "DailyPlatformSalesRow",
    "PlatformStatusSnapshot",
    "read_daily_platform_sales",
    "read_ops_health_summary",
    "read_other_channel_month_sales",
    "read_platform_status_snapshots",
]

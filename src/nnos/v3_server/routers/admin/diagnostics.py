"""Fast non-blocking 24x7 hub diagnostics endpoint."""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.security import verify_admin_token
from nnos.v3_server.system import get_system_metrics

router = APIRouter()


def _detect_mirror_dir(settings: Any) -> tuple[str, bool]:
    candidates: list[str] = []
    cfg_mirror = getattr(settings, "backup_mirror_dir", None)
    if cfg_mirror:
        candidates.append(str(cfg_mirror))
    env_dir = (os.getenv("NNOS_BACKUP_MIRROR_DIR") or "").strip()
    if env_dir and env_dir not in candidates:
        candidates.append(env_dir)
    candidates.extend(
        [
            r"G:\내 드라이브\NNOS_Backups",
            r"G:\My Drive\NNOS_Backups",
            r"G:\내 드라이브\NinetyNineOS_Backups",
            r"G:\My Drive\NinetyNineOS_Backups",
            str(Path.home() / "Google Drive" / "NNOS_Backups"),
            str(Path.home() / "Google Drive" / "NinetyNineOS_Backups"),
        ]
    )
    for raw in candidates:
        p = Path(raw)
        try:
            if p.exists() and p.is_dir():
                return str(p), True
        except OSError:
            continue
    return (env_dir, False) if env_dir else ("", False)


def _build_fast_store_health(
    request: Request,
    *,
    daemon_snap: dict[str, Any] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {}
    settings = request.app.state.settings
    sched = request.app.state.scheduler.status()
    summary = sched.get("last_backup_summary")
    last_backups = (
        summary.get("stores")
        if isinstance(summary, dict) and isinstance(summary.get("stores"), dict)
        else (sched.get("last_backups") or {})
    )
    for sid, cfg in settings.stores.items():
        db_path = cfg.data_dir / "ledger" / "nnos.sqlite3"
        wal_path = cfg.data_dir / "ledger" / "nnos.sqlite3-wal"
        try:
            db_mb = round(db_path.stat().st_size / (1024 * 1024), 2) if db_path.is_file() else 0.0
        except OSError:
            db_mb = 0.0
        try:
            wal_mb = (
                round(wal_path.stat().st_size / (1024 * 1024), 2)
                if wal_path.is_file()
                else 0.0
            )
        except OSError:
            wal_mb = 0.0
        bk_info = last_backups.get(sid) if isinstance(last_backups, dict) else None
        bk_ok: bool | None = None
        bk_fk_ok = False
        if isinstance(bk_info, dict) and "ok" in bk_info:
            bk_ok = bool(bk_info["ok"])
            if "fk_ok" in bk_info:
                bk_fk_ok = bool(bk_info["fk_ok"])
            elif "integrity_ok" in bk_info:
                bk_fk_ok = bool(bk_info["integrity_ok"])
            else:
                bk_fk_ok = bk_ok is True
        else:
            backup_candidates = (
                (cfg.data_dir / "backups_v3", f"{sid}_*.sqlite3"),
                (cfg.data_dir / "backups" / "daily", "nnos_*.sqlite3"),
                (cfg.data_dir / "backups", "*.sqlite*"),
            )
            for bk_dir, pattern in backup_candidates:
                try:
                    if bk_dir.is_dir() and any(bk_dir.glob(pattern)):
                        bk_ok = True
                        break
                except OSError:
                    continue
        band_connected = 0
        band_total = 0
        if isinstance(daemon_snap, dict):
            store_snap = (daemon_snap.get("stores") or {}).get(sid, {})
            band_connected = int(store_snap.get("band_connected", 0) or 0)
            band_total = int(store_snap.get("band_total", 0) or 0)
        out[sid] = {
            "db_size_mb": db_mb,
            "wal_size_mb": wal_mb,
            "backup_ok": bk_ok,
            "backup_fk_ok": bk_fk_ok,
            "band_connected": band_connected,
            "band_total": band_total,
        }
    return out


def _compute_fast_diagnostics(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    bridge = request.app.state.daemon_bridge
    push_mgr = getattr(request.app.state, "push_manager", None)
    event_bus = request.app.state.event_bus
    sse_clients = int(getattr(event_bus, "subscriber_count", 0))
    push_total = int(getattr(push_mgr, "total_subscription_count", 0)) if push_mgr else 0

    started_at = float(getattr(request.app.state, "started_at", time.monotonic()))
    uptime_sec = round(max(0.0, time.monotonic() - started_at), 1)

    disk_free_gb = 0.0
    disk_total_gb = 0.0
    try:
        usage = shutil.disk_usage(settings.state_dir)
        disk_free_gb = round(usage.free / (1024**3), 1)
        disk_total_gb = round(usage.total / (1024**3), 1)
    except Exception:
        pass

    mirror_dir, mirror_ok = _detect_mirror_dir(settings)
    guard = getattr(request.app.state, "system_guard", None)
    sys_metrics = guard.status() if guard is not None else get_system_metrics()
    try:
        v3_stores = request.app.state.db_registry.all_health()
    except Exception:
        v3_stores = []
    daemon_snap: dict[str, Any] = {}
    band_alerts: list[dict[str, Any]] = []
    if bridge.is_attached and hasattr(bridge.daemon, "health_snapshot"):
        try:
            daemon_snap = bridge.daemon.health_snapshot() or {}
            if isinstance(daemon_snap.get("band_session_alerts"), list):
                band_alerts = list(daemon_snap["band_session_alerts"])
        except Exception:
            daemon_snap = {}
            band_alerts = []
    return {
        "ok": True,
        "uptime_sec": uptime_sec,
        "os_uptime_sec": sys_metrics.get("os_uptime_sec", 0.0),
        "cpu_pct": sys_metrics.get("cpu_pct", 0.0),
        "ram_used_gb": sys_metrics.get("ram_used_gb", 0.0),
        "ram_total_gb": sys_metrics.get("ram_total_gb", 0.0),
        "ram_used_pct": sys_metrics.get("ram_used_pct", 0.0),
        "system_metrics": sys_metrics,
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "backup_mirror_dir": mirror_dir,
        "backup_mirror_exists": mirror_ok,
        "band_session_alerts": band_alerts,
        "stores": list(settings.stores.keys()),
        "store_health": _build_fast_store_health(request, daemon_snap=daemon_snap),
        "sse_clients": sse_clients,
        "max_sse_clients": 32,
        "push_subscriptions_total": push_total,
        "v3_stores": v3_stores,
        "daemon": bridge.status_snapshot(),
        "scheduler": request.app.state.scheduler.status(),
        "unread_notifications": request.app.state.notifications.unread_count(),
    }


@router.get("/api/hub/diagnostics", dependencies=[Depends(verify_admin_token)])
@router.get("/api/v3/diagnostics", dependencies=[Depends(verify_admin_token)])
def get_diagnostics(
    request: Request,
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    if request.app.state.settings.env == "test" and not refresh:
        return _compute_fast_diagnostics(request)

    def _publish_refresh(_value: dict[str, Any]) -> None:
        stores = getattr(request.app.state.settings, "stores", {})
        store_ids = list(stores) or ["system"]
        for store_id in store_ids:
            request.app.state.event_bus.publish(
                "cache_warmed",
                store_id,
                {
                    "store_id": store_id,
                    "action": "diagnostics_refreshed",
                    "cache_refresh": True,
                },
            )

    res = get_hub_cache().get_or_set_swr_async(
        "diag:hub",
        5.0,
        30.0,
        lambda: _compute_fast_diagnostics(request),
        fallback={"ok": True, "status": "warming", "stores": []},
        force_refresh=refresh,
        on_refresh=_publish_refresh,
    )
    if isinstance(res, dict) and res.get("status") != "warming":
        started_at = float(getattr(request.app.state, "started_at", time.monotonic()))
        res = dict(res)
        res["uptime_sec"] = round(max(0.0, time.monotonic() - started_at), 1)
        res["sse_clients"] = int(getattr(request.app.state.event_bus, "subscriber_count", 0))
        notifs = getattr(request.app.state, "notifications", None)
        if notifs is not None and hasattr(notifs, "unread_count"):
            res["unread_notifications"] = notifs.unread_count()
        bridge = getattr(request.app.state, "daemon_bridge", None)
        if bridge is not None and hasattr(bridge, "status_snapshot"):
            res["daemon"] = bridge.status_snapshot()
    return res

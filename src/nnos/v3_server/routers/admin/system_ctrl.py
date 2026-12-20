"""Hub server logs tail, SQLite backup, remote reboot & boot config endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.logging_setup import read_log_tail
from nnos.v3_server.security import verify_admin_token
from nnos.v3_server.system import (
    ensure_windows_autologon_and_daily_reboot,
    schedule_windows_reboot,
)

router = APIRouter()


class SystemRebootRequest(BaseModel):
    force: bool = False


@router.get("/api/hub/logs/tail", dependencies=[Depends(verify_admin_token)])
@router.get("/api/v3/ops/logs/tail", dependencies=[Depends(verify_admin_token)])
def get_logs_tail(
    request: Request,
    lines: int = Query(default=120, ge=1, le=500),
) -> dict[str, Any]:
    log_file = request.app.state.log_file
    rows = read_log_tail(log_file, lines=lines)
    return {"ok": True, "log_file": str(log_file), "lines": rows, "count": len(rows)}


@router.post("/api/hub/backup/run", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/backup-all", dependencies=[Depends(verify_admin_token)])
def run_all_backups(request: Request) -> dict[str, Any]:
    res = request.app.state.scheduler.run_all_backups_now()
    get_hub_cache().invalidate("diag:", hard=True)
    return res


@router.post("/api/hub/archive/run", dependencies=[Depends(verify_admin_token)])
@router.post("/api/v3/ops/cold-archive", dependencies=[Depends(verify_admin_token)])
def run_cold_archive(request: Request) -> dict[str, Any]:
    res = request.app.state.scheduler.run_cold_archive_now()
    get_hub_cache().invalidate("diag:", hard=True)
    return res


@router.post("/api/hub/system/reboot", dependencies=[Depends(verify_admin_token)])
def trigger_system_reboot(
    body: SystemRebootRequest,
    request: Request,
) -> dict[str, Any]:
    is_test = request.app.state.settings.env == "test"
    return schedule_windows_reboot(delay_sec=4, force=body.force, dry_run=is_test)


@router.post("/api/hub/system/configure-reboot", dependencies=[Depends(verify_admin_token)])
def configure_autologon_and_reboot(request: Request) -> dict[str, Any]:
    is_test = request.app.state.settings.env == "test"
    cfg = ensure_windows_autologon_and_daily_reboot("03:00", dry_run=is_test)
    guard = getattr(request.app.state, "system_guard", None)
    if guard is not None:
        guard.set_boot_config(cfg)
    get_hub_cache().invalidate("diag:", hard=True)
    return cfg

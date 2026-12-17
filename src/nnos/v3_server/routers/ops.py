"""Operations endpoints: backup verification, Chrome cleanup, and Damine lockout clock."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from nnos.v3_server.job_queue import is_damine_lockout_window
from nnos.v3_server.maintenance import backup_and_verify_store, cleanup_stale_chrome_processes
from nnos.v3_server.security import verify_admin_token

KST = timezone(timedelta(hours=9))
router = APIRouter(prefix="/api/v3/ops", tags=["ops"])


@router.get("/damine/lockout")
def get_damine_lockout_status() -> dict[str, Any]:
    now = datetime.now(KST)
    active = is_damine_lockout_window(now)
    close_dt = now.replace(hour=21, minute=0, second=0, microsecond=0)
    if now >= close_dt:
        close_dt += timedelta(days=1)
    seconds_until_close = int((close_dt - now).total_seconds())
    return {
        "ok": True,
        "store_id": "damine",
        "leader_account_only": "default",
        "lockout_active": active,
        "window_kst": "20:57:30 ~ 21:01:30 / 21:57:30 ~ 22:01:30",
        "next_close_kst": close_dt.isoformat(timespec="seconds"),
        "seconds_until_close": seconds_until_close,
    }


@router.post("/backup/{store_id}", dependencies=[Depends(verify_admin_token)])
def run_store_backup(store_id: str, request: Request) -> dict[str, Any]:
    db_registry = request.app.state.db_registry
    try:
        store_db = db_registry.get(store_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        return backup_and_verify_store(store_db)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/chrome/cleanup", dependencies=[Depends(verify_admin_token)])
def run_chrome_cleanup(request: Request) -> dict[str, Any]:
    if is_damine_lockout_window():
        raise HTTPException(
            status_code=423,
            detail="다미네 9시/22시 마감 보호 구간에는 Chrome 정리를 차단합니다.",
        )
    settings = request.app.state.settings
    roots = [cfg.data_dir for cfg in settings.stores.values()]
    return cleanup_stale_chrome_processes(roots, dry_run=settings.dry_run)

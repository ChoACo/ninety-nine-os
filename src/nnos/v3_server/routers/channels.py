"""Channel, pickup, and autonomous clockwork endpoints backed by DaemonBridge."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.security import require_store_access, verify_admin_token, verify_any_token

router = APIRouter(prefix="/api/v3", tags=["channels"])


class ClockworkPauseRequest(BaseModel):
    paused: bool


def _get_live_daemon(request: Request) -> Any:
    bridge = request.app.state.daemon_bridge
    if not bridge.is_attached:
        raise HTTPException(
            status_code=503,
            detail="Live daemon is detached (set NNOS_ATTACH_DAEMON=true on Server PC).",
        )
    return bridge.daemon


@router.get("/daemon/status", dependencies=[Depends(verify_admin_token)])
def get_daemon_status(request: Request) -> dict[str, Any]:
    return {"ok": True, "daemon": request.app.state.daemon_bridge.status_snapshot()}


@router.get("/channels/{store_id}/band/overview")
def get_band_overview(
    store_id: str,
    request: Request,
    limit: int = Query(default=40, ge=1, le=200),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    daemon = _get_live_daemon(request)
    data = daemon.get_band_overview(store_id, limit=limit)
    return {"ok": True, "store_id": store_id, "data": data}


@router.get("/channels/{store_id}/pickup")
def get_pickup_sold(
    store_id: str,
    request: Request,
    channel: str = Query(default="band"),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    daemon = _get_live_daemon(request)
    return {
        "ok": True,
        "store_id": store_id,
        "data": daemon.get_pickup_sold(store_id, channel=channel),
    }


@router.get("/channels/{store_id}/clockwork")
def get_clockwork_status(
    store_id: str,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    daemon = _get_live_daemon(request)
    return {"ok": True, "store_id": store_id, "data": daemon.get_clockwork_status(store_id)}


@router.post(
    "/channels/{store_id}/clockwork/pause",
    dependencies=[Depends(verify_admin_token)],
)
def set_clockwork_pause(
    store_id: str,
    body: ClockworkPauseRequest,
    request: Request,
) -> dict[str, Any]:
    daemon = _get_live_daemon(request)
    res = daemon.set_clockwork_paused(store_id, paused=body.paused)
    return {"ok": True, "store_id": store_id, "result": res}

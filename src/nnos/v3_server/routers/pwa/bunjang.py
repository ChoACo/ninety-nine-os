"""Bunjang sync, publish & action routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request

from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon
from nnos.v3_server.security import verify_admin_token

router = APIRouter()


@router.get(
    "/api/stores/{store_id}/bunjang/sync/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_sync_status(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_bunjang_sync_status, store_id))


@router.post(
    "/api/stores/{store_id}/bunjang/sync/start",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_sync_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="full"),
    days: int = Query(default=30, ge=1, le=365),
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    eff_mode = str((body or {}).get("mode") or mode or "full")
    eff_days = max(1, min(365, int((body or {}).get("days") or days or 30)))
    res = dict(call_daemon(d.start_bunjang_full_sync, store_id, mode=eff_mode, days=eff_days))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.get(
    "/api/stores/{store_id}/bunjang/publish/status",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_publish_status(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_bunjang_publish_status, store_id))


@router.post(
    "/api/stores/{store_id}/bunjang/publish",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_publish(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.start_bunjang_publish,
            store_id,
            sku_ids=list(body.get("sku_ids") or []),
            mode=str(body.get("mode") or "instant"),
            batch_size=int(body.get("batch_size") or 50),
            submit=bool(body.get("submit", True)),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/bunjang/action",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_action(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.run_bunjang_remote_action,
            store_id,
            str(body.get("action") or ""),
            body.get("payload"),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/bunjang/reconcile-from-remote",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_reconcile_from_remote(
    store_id: str,
    request: Request,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    sku_ids = list((body or {}).get("sku_ids") or []) or None
    res = dict(call_daemon(d.reconcile_bunjang_from_remote, store_id, sku_ids=sku_ids))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/bunjang/archive-absent",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_bunjang_archive_absent(
    store_id: str,
    request: Request,
    body: Annotated[dict[str, Any] | None, Body()] = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    payload = body or {}
    sku_ids = list(payload.get("sku_ids") or []) or None
    include_pending = bool(payload.get("include_pending", False))
    res = dict(
        call_daemon(
            d.archive_absent_or_pending_skus,
            store_id,
            sku_ids=sku_ids,
            include_pending=include_pending,
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res

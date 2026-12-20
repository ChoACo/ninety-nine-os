"""Naver Band overview (10s TTL), scan, permission & winner-mention routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import (
    call_daemon,
    publish_cache_refresh,
    require_daemon,
)
from nnos.v3_server.security import require_store_access, verify_admin_token, verify_any_token

router = APIRouter()


@router.get("/api/stores/{store_id}/band/overview", dependencies=[Depends(verify_admin_token)])
def pwa_band_overview(
    store_id: str,
    request: Request,
    limit: int = Query(default=500, ge=1, le=1000),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    d = require_daemon(request)
    if request.app.state.settings.env == "test":
        return dict(call_daemon(d.get_band_overview, store_id, limit=limit))
    return get_hub_cache().get_or_set_swr_async(
        f"band:{store_id}:{limit}",
        10.0,
        300.0,
        lambda: dict(call_daemon(d.get_band_overview, store_id, limit=limit)),
        fallback={
            "store_id": store_id,
            "status": "warming",
            "accounts": [],
            "scan_job": {"status": "warming"},
            "store_snapshot": {},
        },
        force_refresh=refresh,
        on_refresh=lambda _value: publish_cache_refresh(
            request, store_id, "band_overview_refreshed"
        ),
    )


@router.get(
    "/api/stores/{store_id}/band/accounts",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_band_accounts(
    store_id: str,
    request: Request,
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    """Return cached Band login status; a cold probe is started without blocking."""
    d = require_daemon(request)
    return dict(call_daemon(d.get_band_accounts, store_id, refresh=refresh))


@router.get("/api/stores/{store_id}/band/scan/status", dependencies=[Depends(verify_admin_token)])
def pwa_band_scan_status(store_id: str, request: Request) -> dict[str, Any]:
    d = require_daemon(request)
    return dict(call_daemon(d.get_band_scan_status, store_id))


@router.post("/api/stores/{store_id}/band/scan/start", dependencies=[Depends(verify_admin_token)])
def pwa_band_scan_start(
    store_id: str,
    request: Request,
    mode: str = Query(default="incremental"),
    days: int = Query(default=3, ge=1, le=30),
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    d = require_daemon(request)
    eff_mode = str((body or {}).get("mode") or mode or "incremental")
    eff_days = max(1, min(30, int((body or {}).get("days") or days or 3)))
    res = dict(call_daemon(d.start_band_scan, store_id, mode=eff_mode, days=eff_days))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post("/api/stores/{store_id}/band/permission")
def pwa_band_permission(
    store_id: str,
    body: dict[str, Any],
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.set_damine_band_comment_permission,
            store_id,
            target_label=str(body.get("target_label") or ""),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.get("/api/stores/{store_id}/band/winner-mention/review-queue")
def pwa_winner_review_queue(
    store_id: str,
    request: Request,
    include_resolved: bool = Query(default=False),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    d = require_daemon(request)
    return dict(
        call_daemon(
            d.list_damine_winner_review_queue,
            store_id,
            include_resolved=include_resolved,
        )
    )


@router.post("/api/stores/{store_id}/band/winner-mention/review-queue/{review_id}/resolve")
def pwa_winner_review_resolve(
    store_id: str,
    review_id: str,
    body: dict[str, Any],
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_store_access(store_id, principal)
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.resolve_damine_winner_review_item,
            store_id,
            review_id,
            action=str(body.get("action") or "post"),
            buyer_nickname=str(body.get("buyer_nickname") or ""),
            winning_price_krw=body.get("winning_price_krw"),
            dry_run=bool(body.get("dry_run", False)),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/band/winner-mention/auto-close",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_winner_auto_close(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    kwargs: dict[str, Any] = {
        "dry_run": bool(body.get("dry_run", False)),
        "target_date": str(body.get("target_date") or ""),
    }
    if body.get("max_posts") is not None:
        kwargs["max_posts"] = int(body["max_posts"])
    if body.get("max_posts_per_account") is not None:
        kwargs["max_posts_per_account"] = int(body["max_posts_per_account"])
    res = dict(
        call_daemon(
            d.run_damine_auto_close_winner_mentions,
            store_id,
            **kwargs,
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/band/winner-mention/batch",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_winner_batch(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    rows = list(body.get("rows") or [])
    res = dict(call_daemon(d.post_damine_winner_mentions_batch, store_id, rows=rows))
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res


@router.post(
    "/api/stores/{store_id}/band/winner-mention/test",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_winner_test(
    store_id: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    raw_price = body.get("winning_price_krw")
    price_val = (
        int(raw_price) if raw_price is not None and str(raw_price).strip() != "" else None
    )
    fn = getattr(d, "test_damine_winner_mention", None)
    if callable(fn):
        res = dict(
            call_daemon(
                fn,
                store_id,
                post_url=str(body.get("post_url") or ""),
                buyer_nickname=str(body.get("buyer_nickname") or ""),
                winning_price_krw=price_val,
                dry_run=bool(body.get("dry_run", True)),
                account_id=str(body.get("account_id") or "default"),
            )
        )
        get_hub_cache().invalidate_store(store_id, hard=True)
        return res
    return {"ok": False, "error": "test_damine_winner_mention unavailable"}


@router.post(
    "/api/stores/{store_id}/band/unconfirmed/{band_pid}/resolve",
    dependencies=[Depends(verify_admin_token)],
)
def pwa_band_unconfirmed_resolve(
    store_id: str,
    band_pid: str,
    body: dict[str, Any],
    request: Request,
) -> dict[str, Any]:
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.resolve_unconfirmed_band_post,
            store_id,
            band_pid,
            action=str(body.get("action") or "confirm"),
            buyer_nickname=str(body.get("buyer_nickname") or ""),
            sold_price_krw=body.get("sold_price_krw"),
        )
    )
    get_hub_cache().invalidate_store(store_id, hard=True)
    return res

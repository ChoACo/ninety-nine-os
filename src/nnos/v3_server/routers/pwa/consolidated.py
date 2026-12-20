"""Consolidated buyer pickup view (?date= supported), toggle & media routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, Field

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.cache import get_hub_cache
from nnos.v3_server.routers.pwa._helpers import call_daemon, require_daemon, serve_media
from nnos.v3_server.security import require_consolidated_access, verify_any_token

router = APIRouter()


class ConsolidatedToggleRequest(BaseModel):
    source_store: str = Field(..., pattern="^(ninety_nine|damine)$")
    item_key: str = Field(..., min_length=1)
    picked_up: bool = Field(default=True)


@router.get("/api/consolidated/buyer-view")
def pwa_consolidated_buyer_view(
    request: Request,
    period: str = Query(default="7d"),
    date: str = Query(default=""),
    target_date: str = Query(default=""),
    force: bool = Query(default=False),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_consolidated_access(principal)
    d = require_daemon(request)
    eff_date = date or target_date

    def _load() -> dict[str, Any]:
        return dict(
            call_daemon(
                d.get_consolidated_buyer_view,
                period=period,
                target_date=eff_date,
            )
        )

    if force or request.app.state.settings.env == "test":
        return _load()
    return get_hub_cache().get_or_set_swr(
        f"consolidated:{period}:{eff_date}",
        10.0,
        180.0,
        _load,
    )


@router.post("/api/consolidated/toggle")
def pwa_consolidated_toggle(
    body: ConsolidatedToggleRequest,
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    require_consolidated_access(principal)
    d = require_daemon(request)
    res = dict(
        call_daemon(
            d.toggle_consolidated_pickup,
            source_store=body.source_store,
            item_key=body.item_key,
            picked_up=body.picked_up,
        )
    )
    get_hub_cache().invalidate_store(body.source_store, hard=True)
    return res


@router.get("/api/consolidated/media/{store_id}/{kind}/{entity_id}/{idx}")
def pwa_consolidated_media(
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    request: Request,
    size: str = Query(default="thumb"),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> Response:
    require_consolidated_access(principal)
    return serve_media(
        require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=idx,
        size=size,
    )

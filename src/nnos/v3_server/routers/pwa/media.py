"""Store media image serving & Band remote fallback proxy routes."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request, Response

from nnos.v3_server.routers.pwa._helpers import require_daemon, serve_media
from nnos.v3_server.security import verify_any_token

router = APIRouter()


@router.get(
    "/api/stores/{store_id}/media/{kind}/{entity_id}/{idx}",
    dependencies=[Depends(verify_any_token)],
)
def pwa_media_proxy_indexed(
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    request: Request,
    size: str = Query(default="thumb"),
) -> Response:
    return serve_media(
        require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=idx,
        size=size,
    )


@router.get(
    "/api/stores/{store_id}/media/{kind}/{entity_id}",
    dependencies=[Depends(verify_any_token)],
)
def pwa_media_proxy(
    store_id: str,
    kind: str,
    entity_id: str,
    request: Request,
    size: str = Query(default="thumb"),
) -> Response:
    return serve_media(
        require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=0,
        size=size,
    )

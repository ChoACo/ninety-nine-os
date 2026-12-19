"""Store media image serving & Band remote fallback proxy routes."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, Query, Request, Response

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.routers.pwa._helpers import require_daemon, serve_media
from nnos.v3_server.security import require_store_access, verify_any_token

router = APIRouter()


@router.get("/api/stores/{store_id}/media/{kind}/{entity_id}/{idx}")
def pwa_media_proxy_indexed(
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    request: Request,
    size: str = Query(default="thumb"),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> Response:
    require_store_access(store_id, principal)
    return serve_media(
        require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=idx,
        size=size,
        if_none_match=request.headers.get("if-none-match", ""),
    )


@router.get("/api/stores/{store_id}/media/{kind}/{entity_id}")
def pwa_media_proxy(
    store_id: str,
    kind: str,
    entity_id: str,
    request: Request,
    size: str = Query(default="thumb"),
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> Response:
    require_store_access(store_id, principal)
    return serve_media(
        require_daemon(request),
        store_id=store_id,
        kind=kind,
        entity_id=entity_id,
        idx=0,
        size=size,
        if_none_match=request.headers.get("if-none-match", ""),
    )


@router.post("/api/stores/{store_id}/sync/media-check")
@router.get("/api/stores/{store_id}/sync/media-check")
def pwa_sync_media_check(
    store_id: str,
    request: Request,
    body: Annotated[dict[str, Any] | None, Body()] = None,
    filenames_query: Annotated[list[str] | None, Query(alias="filenames")] = None,
    files_query: Annotated[list[str] | None, Query(alias="files")] = None,
    filename_query: Annotated[str | None, Query(alias="filename")] = None,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> dict[str, Any]:
    """Check media presence; missing files are a normal 200 result, not an HTTP error."""
    require_store_access(store_id, principal)
    payload = body or {}
    raw_names = payload.get(
        "filenames",
        payload.get(
            "files",
            payload.get(
                "names",
                payload.get(
                    "filename",
                    filenames_query or files_query or filename_query or [],
                ),
            ),
        ),
    )
    if isinstance(raw_names, str):
        filenames = [raw_names]
    elif isinstance(raw_names, list):
        filenames = [str(item) for item in raw_names if item is not None]
    else:
        filenames = []
    daemon = require_daemon(request)
    result = dict(daemon.sync_check_missing_media(store_id, filenames))
    result["exists"] = (
        bool(filenames)
        and int(result.get("existing_count", 0) or 0) > 0
        and not bool(result.get("missing"))
    )
    return result

"""SSE events bridge route."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.routers.events import sse_events
from nnos.v3_server.security import verify_any_token

router = APIRouter()


@router.get("/api/events")
async def compat_sse_events(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
):
    return await sse_events(request, principal=principal)

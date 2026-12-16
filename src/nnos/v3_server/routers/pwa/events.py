"""SSE events bridge route."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request

from nnos.v3_server.routers.events import sse_events
from nnos.v3_server.security import verify_any_token

router = APIRouter()


@router.get("/api/events", dependencies=[Depends(verify_any_token)])
async def compat_sse_events(request: Request):
    return await sse_events(request)

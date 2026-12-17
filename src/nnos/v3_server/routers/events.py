"""Real-time SSE & WebSocket event stream for WebApp and Main PC Client."""

from __future__ import annotations

import asyncio
import queue
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

from nnos.hub.auth_tokens import AuthPrincipal
from nnos.v3_server.security import verify_any_token

router = APIRouter(tags=["events"])
SSE_HEARTBEAT_INTERVAL_SEC = 18.0
WS_HEARTBEAT_INTERVAL_SEC = 20.0
MAX_SSE_CLIENTS = 32


@router.get("/api/v3/events")
async def sse_events(
    request: Request,
    principal: Annotated[AuthPrincipal | None, Depends(verify_any_token)] = None,
) -> StreamingResponse:
    bus = request.app.state.event_bus
    if bus.subscriber_count >= MAX_SSE_CLIENTS:
        raise HTTPException(
            status_code=429,
            detail=f"SSE 연결 한도({MAX_SSE_CLIENTS})에 도달했습니다.",
        )

    async def event_generator():
        yield b'event: connected\ndata: {"ok": true}\n\n'
        loop = asyncio.get_running_loop()
        last_ping = loop.time()
        with bus.subscribe() as q:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = q.get_nowait()
                    if principal is not None and hasattr(principal, "can_receive_event"):
                        if not principal.can_receive_event(ev.event_type, ev.store_id):
                            continue
                    yield ev.to_sse_frame()
                    last_ping = loop.time()
                except queue.Empty:
                    now = loop.time()
                    if now - last_ping >= SSE_HEARTBEAT_INTERVAL_SEC:
                        yield b": ping\n\n"
                        last_ping = now
                        continue
                    await asyncio.sleep(0.2)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


@router.websocket("/ws/v3/events")
async def ws_events(websocket: WebSocket) -> None:
    reg = getattr(websocket.app.state, "token_registry", None)
    principal = None
    if reg is not None and reg.is_auth_required():
        auth_h = websocket.headers.get("authorization", "")
        raw_tok = (
            auth_h[7:].strip()
            if auth_h.lower().startswith("bearer ")
            else websocket.query_params.get("token", "").strip()
        )
        principal = reg.authenticate(raw_tok) if raw_tok else None
        if principal is None:
            await websocket.close(code=1008)
            return
    bus = websocket.app.state.event_bus
    if bus.subscriber_count >= MAX_SSE_CLIENTS:
        await websocket.close(code=1013)
        return
    await websocket.accept()
    loop = asyncio.get_running_loop()
    last_ping = loop.time()
    try:
        await websocket.send_json({"event_type": "connected", "ok": True})
        with bus.subscribe() as q:
            while True:
                try:
                    ev = q.get_nowait()
                    if principal is not None and not principal.can_receive_event(
                        ev.event_type, ev.store_id
                    ):
                        continue
                    await websocket.send_json(
                        {
                            "event_type": ev.event_type,
                            "store_id": ev.store_id,
                            "emitted_at": ev.emitted_at,
                            "payload": ev.payload,
                        }
                    )
                    last_ping = loop.time()
                except queue.Empty:
                    now = loop.time()
                    if now - last_ping >= WS_HEARTBEAT_INTERVAL_SEC:
                        await websocket.send_json({"event_type": "ping"})
                        last_ping = now
                    await asyncio.sleep(0.2)
    except (WebSocketDisconnect, RuntimeError):
        return

"""Real-time SSE & WebSocket event stream for WebApp and Main PC Client."""

from __future__ import annotations

import asyncio
import queue

from fastapi import APIRouter, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import StreamingResponse

router = APIRouter(tags=["events"])


@router.get("/api/v3/events")
async def sse_events(request: Request) -> StreamingResponse:
    bus = request.app.state.event_bus

    async def event_generator():
        yield b"event: connected\ndata: {\"ok\": true}\n\n"
        with bus.subscribe() as q:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    ev = q.get_nowait()
                    yield ev.to_sse_frame()
                except queue.Empty:
                    await asyncio.sleep(0.2)

    return StreamingResponse(event_generator(), media_type="text/event-stream")


@router.websocket("/ws/v3/events")
async def ws_events(websocket: WebSocket) -> None:
    await websocket.accept()
    bus = websocket.app.state.event_bus
    try:
        await websocket.send_json({"event_type": "connected", "ok": True})
        with bus.subscribe() as q:
            while True:
                try:
                    ev = q.get_nowait()
                    await websocket.send_json(
                        {
                            "event_type": ev.event_type,
                            "store_id": ev.store_id,
                            "emitted_at": ev.emitted_at,
                            "payload": ev.payload,
                        }
                    )
                except queue.Empty:
                    await asyncio.sleep(0.2)
    except WebSocketDisconnect:
        return
"""Shared helpers for modular PWA v4 bridge routers."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, Request, Response
from fastapi.responses import RedirectResponse


def require_daemon(request: Request) -> Any:
    bridge = request.app.state.daemon_bridge
    if not bridge.is_attached:
        raise HTTPException(
            status_code=503,
            detail="Live daemon is detached (set NNOS_ATTACH_DAEMON=true on Server PC).",
        )
    return bridge.daemon


def call_daemon(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def publish_cache_refresh(request: Request, store_id: str, action: str) -> None:
    """Notify SSE listeners with a non-mutating cache_warmed event after SWR refresh."""
    event_bus = getattr(request.app.state, "event_bus", None)
    publish = getattr(event_bus, "publish", None)
    if callable(publish):
        publish(
            "cache_warmed",
            str(store_id or "system"),
            {
                "store_id": str(store_id or "system"),
                "action": action,
                "cache_refresh": True,
            },
        )


def serve_media(
    d: Any,
    *,
    store_id: str,
    kind: str,
    entity_id: str,
    idx: int,
    size: str,
    if_none_match: str = "",
) -> Response:
    import hashlib as _hashlib

    try:
        res = d.get_media_image(store_id, kind=kind, entity_id=entity_id, index=idx, size=size)
        if res:
            data, content_type = res
            etag = f'W/"{_hashlib.sha1(data).hexdigest()[:16]}"'
            headers = {
                "Cache-Control": "private, max-age=86400",
                "ETag": etag,
            }
            if if_none_match and etag in if_none_match:
                return Response(status_code=304, headers=headers)
            return Response(
                content=data,
                media_type=content_type,
                headers=headers,
            )
    except (FileNotFoundError, KeyError, ValueError):
        pass

    if kind.strip().lower() == "band" and hasattr(d, "get_band_media_remote_fallback"):
        remote_url = d.get_band_media_remote_fallback(store_id, band_pid=entity_id, index=idx)
        if remote_url:
            return RedirectResponse(url=str(remote_url), status_code=302)
    raise HTTPException(status_code=404, detail="Media not found")


def enrich_v3_live_ops(request: Request, store_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Enrich live-ops payload with v3 Server-First runtime & job queue feed."""
    out = dict(payload)
    started_at = getattr(request.app.state, "started_at", None)
    uptime_sec = round(max(0.0, time.monotonic() - float(started_at)), 1) if started_at else 0.0
    job_queue = getattr(request.app.state, "job_queue", None)
    recent_jobs: list[dict[str, Any]] = []
    running_jobs = 0
    list_fn = getattr(job_queue, "list_recent", None) or getattr(job_queue, "list_jobs", None)
    if callable(list_fn):
        try:
            recent_jobs = list(list_fn(limit=10))
        except Exception:
            recent_jobs = []
    feed = list(out.get("live_feed") or [])
    for job in recent_jobs:
        st = str(job.get("status") or "").upper()
        if st in {"RUNNING", "PENDING", "QUEUED"}:
            running_jobs += 1
        kind = str(job.get("kind") or job.get("job_type") or "job")
        j_store = str(job.get("store_id") or "")
        if j_store and j_store != store_id:
            continue
        ts_raw = str(job.get("finished_at") or job.get("started_at") or job.get("created_at") or "")
        ts_short = ts_raw[11:19] if len(ts_raw) >= 19 else ts_raw
        msg = str(job.get("summary") or job.get("message") or f"{kind} ({st})")
        feed.append({"source": "job", "message": msg, "ts": ts_short})
    out["live_feed"] = feed[:12]
    out["v3_server"] = {
        "version": "3.0",
        "mode": "server_first",
        "uptime_sec": uptime_sec,
        "running_jobs": running_jobs,
    }
    mp = dict(out.get("media_pipeline") or {})
    if "메인 PC" in str(mp.get("source_label") or ""):
        mp["source_label"] = "서버 직접 서빙 (로컬 미디어 → 밴드 원격 폴백)"
        out["media_pipeline"] = mp
    return out

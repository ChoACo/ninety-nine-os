"""Serialized CDP & automation job endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from nnos.v3_server.job_queue import PRIORITY_HIGH, PRIORITY_NORMAL, is_damine_lockout_window
from nnos.v3_server.security import verify_admin_token, verify_any_token

router = APIRouter(prefix="/api/v3/jobs", tags=["jobs"])


class EnqueueJobRequest(BaseModel):
    store_id: str = Field(..., pattern="^(ninety_nine|damine)$")
    job_type: str = Field(..., min_length=2, max_length=64)
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(default=PRIORITY_NORMAL, ge=0, le=100)


@router.get("", dependencies=[Depends(verify_any_token)])
def list_jobs(request: Request, limit: int = 30) -> dict[str, Any]:
    jq = request.app.state.job_queue
    return {
        "ok": True,
        "damine_lockout_active": is_damine_lockout_window(),
        "jobs": jq.list_recent(limit=limit),
    }


@router.post("", dependencies=[Depends(verify_admin_token)])
def enqueue_job(body: EnqueueJobRequest, request: Request) -> dict[str, Any]:
    jq = request.app.state.job_queue
    try:
        rec = jq.enqueue(
            store_id=body.store_id,
            job_type=body.job_type,
            payload=body.payload,
            priority=max(PRIORITY_HIGH, int(body.priority)),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=423, detail=str(exc)) from exc
    return {"ok": True, "job": rec.to_dict()}


@router.get("/{job_id}", dependencies=[Depends(verify_any_token)])
def get_job(job_id: str, request: Request) -> dict[str, Any]:
    rec = request.app.state.job_queue.get(job_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"ok": True, "job": rec.to_dict()}

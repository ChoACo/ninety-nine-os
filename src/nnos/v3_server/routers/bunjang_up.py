"""FastAPI routes for Bunjang daily free UP (5/day) & paid UP remaining credits (Q37/Q86)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, Field

from nnos.channels.bunjang.up_scheduler import BunjangUpCreditStore
from nnos.v3_server.security import verify_admin_token

router = APIRouter(prefix="/api/v3/bunjang", tags=["bunjang-up"])


class UpdatePaidUpCreditsBody(BaseModel):
    paid_credits_remaining: int = Field(..., ge=0, le=100_000)
    auto_use_paid_enabled: bool | None = None
    auto_paid_daily_cap: int | None = Field(default=None, ge=0, le=50)


class ConsumeUpCreditsBody(BaseModel):
    free_used: int = Field(default=0, ge=0, le=20)
    paid_used: int = Field(default=0, ge=0, le=100)


def _get_credit_store(request: Request) -> BunjangUpCreditStore:
    store: BunjangUpCreditStore | None = getattr(
        request.app.state, "bunjang_up_credit_store", None
    )
    if store is None:
        state_dir = Path(request.app.state.settings.state_dir)
        store = BunjangUpCreditStore(state_dir / "bunjang_up_credits.json")
        request.app.state.bunjang_up_credit_store = store
    return store


@router.get("/up-credits", dependencies=[Depends(verify_admin_token)])
def get_bunjang_up_credits(request: Request) -> dict[str, Any]:
    """Return today's free UP quota (5/day) and remaining user-entered paid UP credits."""
    return {"ok": True, "credits": _get_credit_store(request).get_state()}


@router.put("/up-credits", dependencies=[Depends(verify_admin_token)])
def put_bunjang_up_credits(
    body: UpdatePaidUpCreditsBody,
    request: Request,
) -> dict[str, Any]:
    """Update remaining paid UP credits and optional auto-spend toggle/cap."""
    state = _get_credit_store(request).set_paid_credits(
        paid_credits_remaining=body.paid_credits_remaining,
        auto_use_paid_enabled=body.auto_use_paid_enabled,
        auto_paid_daily_cap=body.auto_paid_daily_cap,
    )
    return {"ok": True, "credits": state}


@router.post("/up-credits/consume", dependencies=[Depends(verify_admin_token)])
def consume_bunjang_up_credits(
    body: ConsumeUpCreditsBody,
    request: Request,
) -> dict[str, Any]:
    """Record free/paid UP consumption after Bunjang UP execution."""
    state = _get_credit_store(request).record_consumption(
        free_used=body.free_used,
        paid_used=body.paid_used,
    )
    return {"ok": True, "credits": state}

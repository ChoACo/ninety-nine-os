"""Executive Briefing builder (08:30 Morning / 21:30 Closing / Quiet Hours Q59-Q60)."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any

from nnos.services.cfo_service import CfoPnlReport

KST = timezone(timedelta(hours=9))
QUIET_START_KST = time(22, 30)
QUIET_END_KST = time(8, 0)


def is_quiet_hours_kst(now: datetime | None = None) -> bool:
    """Return True during 22:30 ~ 08:00 KST quiet hours (Q60)."""
    current = (now or datetime.now(KST)).astimezone(KST).time()
    return current >= QUIET_START_KST or current < QUIET_END_KST


def should_deliver_push(
    *,
    severity: str = "INFO",
    now: datetime | None = None,
) -> bool:
    """Allow P0 CRITICAL alerts to bypass quiet hours; suppress normal notifications overnight."""
    if severity.strip().upper() in {"P0", "CRITICAL"}:
        return True
    return not is_quiet_hours_kst(now)


def build_executive_briefing(
    *,
    slot: str,
    pnl: CfoPnlReport,
    bunjang_up_credits: dict[str, Any],
    l1_actions_summary: dict[str, int] | None = None,
    pending_l2_count: int = 0,
    risk_alerts: list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Build 30-second mobile executive briefing payload for 08:30 / 21:30 / weekly_picking."""
    ref = (now or datetime.now(KST)).astimezone(KST)
    l1 = l1_actions_summary or {"markdowns": 0, "sold_locks": 0, "free_ups": 0}
    alerts = list(risk_alerts or [])
    if pnl.cashflow_acceleration_triggered:
        alerts.append(
            f"현금흐름 가속 경보: 30일+ 체류 재고 {pnl.stale_30d_ratio_pct:.1f}% "
            "(밴드 청산 로테이션 강화 권장)"
        )
    if int(bunjang_up_credits.get("paid_credits_remaining") or 0) == 0:
        alerts.append("번개장터 유료 UP 잔여량 0개 (무료 일 5개만 가동 중)")

    slot_norm = slot.strip().lower()
    if slot_norm == "closing":
        headline = (
            f"[21:30 마감 브리핑] {pnl.period_month} "
            f"누적 순익 {pnl.net_operating_profit_krw:,}원"
        )
    elif slot_norm == "weekly_picking":
        headline = "[주간 도매 픽킹 가이드] 단일 사입처(1kg=5,000원) ROI 분석 준비 완료"
    else:
        headline = (
            f"[08:30 모닝 브리핑] BEP 달성률 {pnl.bep_progress_pct:.1f}% · "
            f"승인 대기 {pending_l2_count}건"
        )

    return {
        "slot": slot_norm,
        "generated_at_kst": ref.isoformat(timespec="seconds"),
        "quiet_hours_active": is_quiet_hours_kst(ref),
        "headline": headline,
        "finance": {
            "gross_revenue_krw": pnl.gross_revenue_krw,
            "contribution_margin_krw": pnl.contribution_margin_krw,
            "net_operating_profit_krw": pnl.net_operating_profit_krw,
            "bep_progress_pct": pnl.bep_progress_pct,
            "stale_30d_ratio_pct": pnl.stale_30d_ratio_pct,
        },
        "overnight_l1_actions": l1,
        "bunjang_up": {
            "free_remaining_today": int(bunjang_up_credits.get("free_remaining_today") or 0),
            "paid_credits_remaining": int(bunjang_up_credits.get("paid_credits_remaining") or 0),
        },
        "pending_l2_approvals": int(pending_l2_count),
        "risk_alerts": alerts,
    }

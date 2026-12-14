"""PR-82 Stage 3: Before/After 7-day performance tracking for applied optimization proposals."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from nnos.domain.entities import KST, Sku
from nnos.domain.enums import SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.optimization_repo import OptimizationProposal, OptimizationProposalRepository
from nnos.ledger.sku_repo import SkuRepository

ImpactVerdict = Literal["SOLD", "IMPROVED", "MONITORING", "FLAT"]
MONITORING_WINDOW_DAYS = 7


def _safe_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and value >= 0:
        return value
    return None


def _parse_iso(value: str | None) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=KST) if dt.tzinfo is None else dt.astimezone(KST)


@dataclass(frozen=True, slots=True)
class ProposalImpact:
    """Observed Before/After response metrics for a single APPLIED optimization proposal."""

    proposal_id: str
    sku_id: str
    days_since_applied: int
    views_before: int
    views_after: int
    delta_views: int
    daily_views_before: float
    daily_views_after: float
    likes_before: int
    likes_after: int
    delta_likes: int
    price_before_krw: int
    price_after_krw: int
    sold_after_applied: bool
    verdict: ImpactVerdict

    def verdict_label(self) -> str:
        return {
            "SOLD": "🎉 적용 후 판매완료",
            "IMPROVED": "📈 반응 상승",
            "MONITORING": f"⏳ 추적 중 ({self.days_since_applied}/{MONITORING_WINDOW_DAYS}일)",
            "FLAT": "➖ 반응 보합 (7일+)",
        }[self.verdict]


@dataclass(frozen=True, slots=True)
class AppliedImpactSummary:
    """Aggregate performance summary across all APPLIED optimization proposals."""

    total_applied: int = 0
    sold_count: int = 0
    improved_count: int = 0
    monitoring_count: int = 0
    flat_count: int = 0
    avg_view_delta: float = 0.0
    avg_like_delta: float = 0.0
    conversion_rate_pct: float = 0.0
    by_proposal_id: dict[str, ProposalImpact] = field(default_factory=dict)


class OptimizationImpactTracker:
    """Evaluate 7-day Before/After views, likes, and sales lift for APPLIED proposals."""

    def __init__(self, db: LedgerDatabase, *, now: datetime | None = None) -> None:
        self.db = db
        self._proposals = OptimizationProposalRepository(db)
        self._skus = SkuRepository(db)
        self._now = (now or datetime.now(KST)).astimezone(KST)

    def evaluate_proposal(
        self,
        proposal: OptimizationProposal,
        sku: Sku | None,
    ) -> ProposalImpact:
        """Compute Before/After deltas using baseline metrics stored on the proposal."""
        baseline = proposal.current_payload.get("applied_baseline")
        metrics = proposal.current_payload.get("metrics")
        source: Mapping[str, object] = (
            baseline
            if isinstance(baseline, Mapping)
            else (metrics if isinstance(metrics, Mapping) else {})
        )

        views_before = _safe_int(source.get("views")) or 0
        likes_before = _safe_int(source.get("likes")) or 0
        age_before = (
            max(1, _safe_int(metrics.get("age_days")) or 1)
            if isinstance(metrics, Mapping)
            else 1
        )
        daily_before = round(views_before / age_before, 2)

        applied_dt = _parse_iso(
            str(source.get("applied_at") or proposal.resolved_at or proposal.created_at)
        )
        days_since = (
            max(0, (self._now.date() - applied_dt.date()).days)
            if applied_dt is not None
            else 0
        )

        if sku is not None:
            views_after = _safe_int(sku.attributes.get("bunjang_views"))
            if views_after is None:
                views_after = views_before
            likes_after = _safe_int(sku.attributes.get("bunjang_likes"))
            if likes_after is None:
                likes_after = likes_before
            sold_after = sku.state == SkuState.SOLD
            price_after = int(sku.base_list_price_krw)
        else:
            views_after = views_before
            likes_after = likes_before
            sold_after = False
            price_after = int(
                proposal.proposed_payload.get("base_list_price_krw")
                or proposal.current_payload.get("base_list_price_krw")
                or 0
            )

        price_before = int(
            source.get("price_krw")
            or proposal.current_payload.get("base_list_price_krw")
            or price_after
        )
        delta_views = max(0, views_after - views_before)
        delta_likes = likes_after - likes_before
        daily_after = (
            round(delta_views / max(1, days_since), 2)
            if days_since > 0
            else float(delta_views)
        )

        verdict: ImpactVerdict
        if sold_after:
            verdict = "SOLD"
        elif delta_likes > 0 or (
            delta_views >= 5 and (daily_before <= 0 or daily_after >= daily_before * 1.2)
        ):
            verdict = "IMPROVED"
        elif days_since < MONITORING_WINDOW_DAYS:
            verdict = "MONITORING"
        else:
            verdict = "FLAT"

        return ProposalImpact(
            proposal_id=proposal.proposal_id,
            sku_id=proposal.sku_id,
            days_since_applied=days_since,
            views_before=views_before,
            views_after=views_after,
            delta_views=delta_views,
            daily_views_before=daily_before,
            daily_views_after=daily_after,
            likes_before=likes_before,
            likes_after=likes_after,
            delta_likes=delta_likes,
            price_before_krw=price_before,
            price_after_krw=price_after,
            sold_after_applied=sold_after,
            verdict=verdict,
        )

    def summarize(self) -> AppliedImpactSummary:
        """Return aggregate Before/After metrics across all APPLIED proposals."""
        applied = self._proposals.list_proposals("APPLIED")
        if not applied:
            return AppliedImpactSummary()

        by_id: dict[str, ProposalImpact] = {}
        sold = improved = monitoring = flat = 0
        total_v_delta = 0
        total_l_delta = 0

        for proposal in applied:
            sku = self._skus.get_sku(proposal.sku_id)
            impact = self.evaluate_proposal(proposal, sku)
            by_id[proposal.proposal_id] = impact
            total_v_delta += impact.delta_views
            total_l_delta += impact.delta_likes
            if impact.verdict == "SOLD":
                sold += 1
            elif impact.verdict == "IMPROVED":
                improved += 1
            elif impact.verdict == "MONITORING":
                monitoring += 1
            else:
                flat += 1

        total = len(applied)
        return AppliedImpactSummary(
            total_applied=total,
            sold_count=sold,
            improved_count=improved,
            monitoring_count=monitoring,
            flat_count=flat,
            avg_view_delta=round(total_v_delta / total, 1),
            avg_like_delta=round(total_l_delta / total, 1),
            conversion_rate_pct=round((sold / total) * 100.0, 1),
            by_proposal_id=by_id,
        )


__all__ = [
    "AppliedImpactSummary",
    "ImpactVerdict",
    "MONITORING_WINDOW_DAYS",
    "OptimizationImpactTracker",
    "ProposalImpact",
]

"""Cashflow liquidation orchestration.

The deterministic policy and price helpers live in
:mod:`nnos.services.cashflow_models`; BAND-sale reconciliation lives in
:mod:`nnos.services.cashflow_reconcile`.  This module keeps the public
``CashflowService`` / ``CashflowServiceMixin`` facade and re-exports every
legacy symbol for backward compatibility.
"""

from __future__ import annotations

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
import json
import logging
import os
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, time
from typing import Any

from nnos.domain.entities import KST, Sku, kst_now
from nnos.domain.enums import (
    ChannelCode,
    ListingStatus,
    SkuState,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

from . import RuntimeServiceMixin
from .band_ledger_service import BandLedgerServiceMixin
from .cashflow_candidates import CashflowCandidateMixin
from .cashflow_channeling import CashflowChannelingMixin
from .cashflow_models import (
    _ACTIVE_CHANNEL_STATUSES,
    _BAND_CHANNELED_STATUSES,
    _BAND_DAILY_CHECKPOINT,
    _BAND_SALE_STATUSES,
    _BAND_UNKNOWN_DATE,
    _BOTTOM_TOKENS,
    _BUNJANG_TITLE_LIMIT,
    _CHANNEL_ORDER,
    _COAT_TOKENS,
    _HEAVY_OUTERWEAR_TOKENS,
    _LIGHT_OUTERWEAR_TOKENS,
    _LIGHT_TOP_TOKENS,
    _MID_TOP_TOKENS,
    _NON_TERMINAL_STATES,
    _PADDING_TOKENS,
    _TIER_LABELS,
    _WINTER_TOKENS,
    BAND_ALLOWED_PRICES,
    SAME_DAY_TAG,
    URGENT_SALE_NOTICE,
    CashflowCandidate,
    CashflowPolicy,
    _ai_price_anchor,
    _attribute_anchor_int,
    _attribute_float,
    _attribute_int,
    _band_eligibility,
    _band_post_title,
    _band_price_bounds,
    _band_row_date,
    _band_row_is_sale,
    _bunjang_title_with_same_day_tag,
    _candidate_reference_date,
    _ceil_1000,
    _compute_ai_optimal_price_krw,
    _compute_band_price_krw,
    _date_prefix,
    _earliest_band_schedule,
    _estimate_garment_weight_kg,
    _fee_basis_points,
    _is_band_padding,
    _is_band_padding_or_coat,
    _is_excluded_attribute,
    _normalize_tier,
    _resolve_band_gender,
    _round_1000,
    _round_ratio_krw,
    _safe_krw,
    _sku_reference_date,
    _snap_band_trade_price,
    _snap_interval_to_ten,
    _snap_minute_to_ten,
    emit_progress,
    pending_band_daily_sync_slot,
    summarize_band_sales_by_date,
)
from .cashflow_reconcile import (
    match_band_sold_signal,
    reconcile_band_sales_and_delete_bunjang,
    reconcile_band_sales_and_hide_bunjang,
    signal_identity,
    strict_brand_and_size_compatible,
)

logger = logging.getLogger(__name__)



def _band_post_url_owners(
    db: Any, skus: Sequence[Sku]
) -> dict[str, set[str]]:
    owners: dict[str, set[str]] = {}
    for sku in skus:
        reference = str(sku.sold_reference_url or "").strip()
        if reference:
            owners.setdefault(reference, set()).add(sku.sku_id)
    for listing in ListingRepository(db).list_sync_targets(
        channel_code=ChannelCode.BAND,
        statuses=frozenset(ListingStatus),
    ):
        reference = str(listing.remote_url or "").strip()
        if reference:
            owners.setdefault(reference, set()).add(listing.sku_id)
    try:
        with db.read_connection() as conn:
            for row in conn.execute(
                "SELECT sku_id, remote_url FROM cross_channel_links "
                "WHERE channel_code = 'band' "
                "AND match_status IN ('CONFIRMED', 'MANUAL', 'AUTO_HIGH') "
                "AND COALESCE(remote_url, '') != '' AND COALESCE(sku_id, '') != '';"
            ).fetchall():
                reference = str(row["remote_url"] or "").strip()
                if reference:
                    owners.setdefault(reference, set()).add(str(row["sku_id"]))
    except Exception as _exc:
        logger.debug("cashflow_service ignored error: %s", _exc)
    return owners


def _band_candidate_is_safe(
    candidate: Any,
    sku: Sku,
    *,
    direct_url_owners: Mapping[str, set[str]],
    post: Any | None = None,
) -> bool:
    post_url = str(getattr(candidate, "post_url", "") or "").strip()
    if post_url and direct_url_owners.get(post_url) == {sku.sku_id}:
        return True
    post_text = str(
        getattr(post, "body_text", None)
        or getattr(candidate, "post_text", "")
        or ""
    )
    post_title = next(
        (line.strip() for line in post_text.splitlines() if line.strip()), post_text
    )
    return strict_brand_and_size_compatible(
        getattr(post, "brand", ""),
        post_title,
        getattr(post, "size", ""),
        sku.brand,
        sku.title,
        sku.size,
    )


class CashflowService(CashflowCandidateMixin, CashflowChannelingMixin):
    """Deterministic liquidation calculations and ledger mutations."""

    def __init__(
        self,
        db: Any,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.db = db
        self._clock = clock or kst_now
        self._band_learned_pricer: Any | None = None

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            return now.replace(tzinfo=KST)
        return now.astimezone(KST)

    def _get_band_learned_pricer(self) -> Any | None:
        if self._band_learned_pricer is None:
            try:
                from nnos.intelligence.band_market_learner import BandLearnedPricer

                self._band_learned_pricer = BandLearnedPricer(self.db, clock=self._clock)
            except Exception:
                return None
        return self._band_learned_pricer

    def update_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        if isinstance(cost_krw, bool) or not isinstance(cost_krw, int):
            raise TypeError("sourcing cost must be an integer KRW")
        if cost_krw < 0:
            raise ValueError("sourcing cost must be >= 0")
        skus = SkuRepository(self.db)
        sku = skus.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            sourcing_cost_krw=cost_krw,
        )

    @staticmethod
    def _emit_progress(
        callback: Callable[[int, int, str], None] | None,
        current: int,
        total: int,
        label: str,
    ) -> None:
        emit_progress(callback, current, total, label)

    @staticmethod
    def _signal_identity(signal: Any) -> tuple[str, str, str]:
        return signal_identity(signal)

    def _match_band_sold_signal(
        self,
        signal: Any,
        *,
        listings: ListingRepository,
        skus: SkuRepository,
        sku_title_index: dict[str, list[Sku]],
    ) -> tuple[Sku, Any] | None:
        return match_band_sold_signal(
            signal,
            listings=listings,
            skus=skus,
            sku_title_index=sku_title_index,
        )

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only the two owned BAND feeds, mark OS sales, and hide linked Bunjang stock."""
        return reconcile_band_sales_and_hide_bunjang(
            self,
            band_adapters=band_adapters,
            hide_callback=hide_callback,
            auto_mode=auto_mode,
            progress_callback=progress_callback,
        )

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        band_adapters: Sequence[Any] | None = None,
        bunjang_adapters: Sequence[Any] | None = None,
        hide_callback: Callable[..., dict[str, Any]] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated compatibility alias; this path only hides, never deletes."""
        return reconcile_band_sales_and_delete_bunjang(
            self,
            band_adapters=band_adapters,
            bunjang_adapters=bunjang_adapters,
            hide_callback=hide_callback,
            progress_callback=progress_callback,
        )

    @staticmethod
    def _coerce_candidates(
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
        *,
        service: CashflowService,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        resolved: list[CashflowCandidate] = []
        unresolved: list[dict[str, str]] = []
        by_id: dict[str, CashflowCandidate] | None = None
        for item in items:
            if isinstance(item, CashflowCandidate):
                resolved.append(item)
                continue
            sku_id = (
                str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            if not sku_id:
                unresolved.append({"sku_id": "", "reason": "SKU 식별자가 없습니다."})
                continue
            if by_id is None:
                rotation_pool = service.list_band_rotation_pool(policy)
                by_id = {candidate.sku_id: candidate for candidate in rotation_pool}
                for candidate in service.list_candidates("ALL_EXISTING", policy, limit=10_000):
                    by_id.setdefault(candidate.sku_id, candidate)
            candidate = by_id.get(sku_id)
            if candidate is None:
                unresolved.append(
                    {"sku_id": sku_id, "reason": "기존 재고 대상이 아닙니다."}
                )
                continue
            resolved.append(candidate)
        del policy, now, cutoff
        return resolved, unresolved

    @staticmethod
    def _sku_is_excluded(sku: Sku, cutoff: str | None) -> bool:
        if _is_excluded_attribute(sku.attributes.get("cashflow_excluded")):
            return True
        reference = _sku_reference_date(sku)
        return bool(cutoff and reference and reference > cutoff)

    @staticmethod
    def _classify_candidates(
        candidates: Sequence[CashflowCandidate], cutoff: str | None
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        allowed: list[CashflowCandidate] = []
        blocked: list[dict[str, str]] = []
        for candidate in candidates:
            reference = _candidate_reference_date(candidate)
            if cutoff and reference and reference > cutoff:
                blocked.append(
                    {
                        "sku_id": candidate.sku_id,
                        "reason": "신규 사입 컷오프 이후 상품입니다.",
                    }
                )
                continue
            allowed.append(candidate)
        return allowed, blocked

    def resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        policy: CashflowPolicy | None = None,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        """Resolve SKU ids or mappings into current candidates without mutation."""
        active_policy = policy or CashflowPolicy()
        now = now_kst or self._now()
        if now.tzinfo is None:
            now = now.replace(tzinfo=KST)
        now = now.astimezone(KST)
        cutoff = self._resolved_cutoff(active_policy, now)
        return self._resolve_candidates(items, active_policy, now, cutoff)[0]

    def _resolve_candidates(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        policy: CashflowPolicy,
        now: datetime,
        cutoff: str | None,
    ) -> tuple[list[CashflowCandidate], list[dict[str, str]]]:
        candidates, unresolved = self._coerce_candidates(
            items, policy, now, cutoff, service=self
        )
        allowed, blocked = self._classify_candidates(candidates, cutoff)
        return allowed, [*blocked, *unresolved]



class CashflowServiceMixin(BandLedgerServiceMixin, RuntimeServiceMixin):
    """Runtime facade methods for the cashflow liquidation tab."""

    def list_cashflow_candidates(
        self,
        preset: str = "ALL_EXISTING",
        policy: CashflowPolicy | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_candidates(preset, policy)

    def reconcile_bunjang_sold_against_band(
        self,
        sku_ids: Sequence[str] | None = None,
        *,
        delete_band_post: Callable[[str], bool] | None = None,
        comment_count_lookup: Mapping[str, int | None] | None = None,
    ) -> Any:
        """Manually run the fail-closed Bunjang-sale/BAND-exposure check."""
        from nnos.services.cross_channel_reconcile_service import (
            CrossChannelReconcileService,
        )

        return CrossChannelReconcileService(self.db).reconcile_bunjang_sold_against_band(
            sku_ids,
            delete_band_post=delete_band_post,
            comment_count_lookup=comment_count_lookup,
        )

    def recover_no_show_or_return(
        self,
        sku_ids: Sequence[str],
        *,
        reason: str = "NO_SHOW",
        note: str = "",
        unhide_bunjang: bool = True,
        unhide_callback: Callable[[Sequence[str]], Mapping[str, Any]] | None = None,
    ) -> Any:
        """Expose audited sale recovery on the composed application runtime."""
        from nnos.services.cross_channel_reconcile_service import (
            CrossChannelReconcileService,
        )

        callback = unhide_callback
        if callback is None:
            def callback(targets: Sequence[str]) -> Mapping[str, Any]:
                return self.set_bunjang_hidden_batch(  # type: ignore[attr-defined]
                    list(targets), hidden=False
                )
        return CrossChannelReconcileService(self.db).recover_no_show_or_return(
            sku_ids,
            reason=reason,  # type: ignore[arg-type]
            note=note,
            unhide_bunjang=unhide_bunjang,
            unhide_callback=callback,
        )

    def list_band_rotation_pool(
        self,
        policy: CashflowPolicy | None = None,
        *,
        now_kst: datetime | None = None,
    ) -> list[CashflowCandidate]:
        return CashflowService(self.db).list_band_rotation_pool(
            policy, now_kst=now_kst
        )

    def update_cashflow_sourcing_cost(self, sku_id: str, cost_krw: int) -> None:
        CashflowService(self.db).update_sourcing_cost(sku_id, cost_krw)

    def set_band_comment_permission(
        self,
        target_label: str,
        *,
        background: bool | None = None,
        execute_at_kst: datetime | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Change Damine account 1's band-wide comment permission."""
        from nnos.channels.band.shell_bridge import ShellBandBridge

        bridge = ShellBandBridge(
            self.storage,
            self.db,
            getattr(self, "channel_registry", None),
            background_mode=bool(getattr(self, "chrome_background_mode", False)),
        )
        result = bridge.set_comment_permission(
            target_label,
            account_id="default",
            background=background,
            execute_at_kst=execute_at_kst,
            progress_callback=progress_callback,
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            try:
                marker("band", "default")
            except Exception as _exc:
                logger.debug("cashflow_service ignored error: %s", _exc)
        return result

    def learn_band_market_history(
        self,
        *,
        days: int = 60,
        skip_existing_closed: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> list[Any]:
        """Read-only BAND feed scan; posts are never edited or deleted."""
        from nnos.intelligence.band_market_learner import BandHistoryCollector

        collector = BandHistoryCollector(self.db, storage=self.storage)
        return collector.collect_band_feed(
            days=days,
            max_posts=1_500,
            skip_existing_closed=skip_existing_closed,
            progress_callback=progress_callback,
        )

    def find_band_sold_match_candidates(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
        background: bool | None = None,
    ) -> list[Any]:
        """Read and compare recent own posts for both configured BAND accounts."""
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        service = CashflowService(self.db)
        skus = [sku for sku in service._load_skus() if sku.state not in {SkuState.SOLD,
                                                                           SkuState.LIQUIDATED}]
        candidates = BandSoldMatcher(self.db).collect_and_match(
            skus,
            background=(
                bool(getattr(self, "chrome_background_mode", False))
                if background is None
                else bool(background)
            ),
            progress_callback=progress_callback,
        )
        sku_by_id = {sku.sku_id: sku for sku in skus}
        direct_url_owners = _band_post_url_owners(self.db, skus)
        candidates = [
            candidate
            for candidate in candidates
            if (sku := sku_by_id.get(str(getattr(candidate, "sku_id", ""))))
            is not None
            and _band_candidate_is_safe(
                candidate, sku, direct_url_owners=direct_url_owners
            )
        ]
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in ("default", "slot2"):
                try:
                    marker("band", account)
                except Exception as _exc:
                    logger.debug("cashflow_service ignored error: %s", _exc)
        return candidates

    def scan_band_own_posts_with_matches(
        self,
        *,
        days: int = 30,
        background: bool | None = None,
        extra_unconfirmed_urls: Sequence[tuple[str, str]] = (),
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Scan both owned BAND accounts, then return every post with its match.

        The scan is strictly read-only.  Rows are ordered ``낙찰 확정`` first,
        then ``입찰 후보``, then ``진행중`` so the HUD can present a human
        confirmation queue without hiding unmatched posts.
        """
        self._assert_not_in_damine_band_lockout()
        from nnos.intelligence.band_market_learner import (
            BandHistoryCollector,
            evaluate_band_sale_signal,
        )
        from nnos.intelligence.band_sold_matcher import BandSoldMatcher

        collector = BandHistoryCollector(
            self.db, storage=getattr(self, "storage", None)
        )
        active_background = (
            bool(getattr(self, "chrome_background_mode", False))
            if background is None
            else bool(background)
        )
        posts = collector.collect_own_posts(
            accounts=("default", "slot2"),
            days=days,
            background=active_background,
            extra_unconfirmed_urls=extra_unconfirmed_urls,
            progress_callback=progress_callback,
        )
        service = CashflowService(self.db)
        skus = [
            sku
            for sku in service._load_skus()
            if sku.state not in {SkuState.SOLD, SkuState.LIQUIDATED}
        ]
        matcher = BandSoldMatcher(self.db, collector=collector)
        candidates = matcher.find_candidates(skus, posts)
        sku_by_id = {sku.sku_id: sku for sku in skus}
        post_by_uid = {post.post_uid: post for post in posts}
        direct_url_owners = _band_post_url_owners(self.db, skus)
        candidates = [
            candidate
            for candidate in candidates
            if (sku := sku_by_id.get(candidate.sku_id)) is not None
            and _band_candidate_is_safe(
                candidate,
                sku,
                direct_url_owners=direct_url_owners,
                post=post_by_uid.get(candidate.post_uid),
            )
        ]
        # ``find_candidates`` is best-first, so keep each post's best SKU.
        by_post: dict[str, Any] = {}
        for candidate in candidates:
            by_post.setdefault(candidate.post_uid, candidate)
        rows: list[dict[str, Any]] = []
        matched_post_links: list[tuple[str, str]] = []
        for post in posts:
            signal = evaluate_band_sale_signal(
                post.comments_summary,
                comment_count=post.comment_count,
                list_price_krw=post.list_price_krw,
                posted_at=str(post.posted_at or ""),
            )
            candidate = by_post.get(post.post_uid)
            if candidate is not None and candidate.sku_id and post.post_uid:
                matched_post_links.append((candidate.sku_id, post.post_uid))
            rows.append(
                {
                    "account_id": post.account_id or "default",
                    "status_label": signal.status_label,
                    "sold_price_krw": signal.sold_price_krw,
                    "list_price_krw": int(post.list_price_krw or 0),
                    "posted_at": str(post.posted_at or ""),
                    "title": _band_post_title(post.body_text),
                    "size": str(post.size or ""),
                    "comment_count": max(0, int(post.comment_count or 0)),
                    "winning_or_last_comment": signal.winning_or_last_comment,
                    "post_uid": str(post.post_uid or ""),
                    "post_url": post.post_url,
                    "comments_summary": str(post.comments_summary or ""),
                    "thumbnail_path": str(post.thumbnail_path or ""),
                    "photo_urls": tuple(str(u) for u in (post.photo_urls or ()) if str(u).strip()),
                    "matched_sku_id": candidate.sku_id if candidate else "",
                    "matched_sku_title": candidate.sku_title if candidate else "",
                    "match_rationale": (
                        candidate.rationale if candidate else "미매칭"
                    ),
                    "candidate": candidate,
                }
            )
        if matched_post_links:
            try:
                with self.db.write_transaction() as conn:
                    conn.executemany(
                        "UPDATE band_market_posts SET sku_id = ? "
                        "WHERE post_uid = ? AND COALESCE(sku_id, '') = '';",
                        matched_post_links,
                    )
            except Exception as _exc:
                logger.debug("cashflow_service ignored error: %s", _exc)
        order = {"낙찰 확정": 0, "입찰 후보": 1, "입찰중 (마감전)": 2, "진행중": 3}
        rows.sort(
            key=lambda row: (
                order.get(str(row["status_label"]), 9),
                str(row["account_id"]),
                str(row["post_url"]),
            )
        )
        if progress_callback is not None:
            progress_callback(len(rows), len(rows), "밴드 판매완료 판정 완료")
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in dict.fromkeys(
                str(post.account_id or "default") for post in posts
            ):
                try:
                    marker("band", account)
                except Exception as _exc:
                    logger.debug("cashflow_service ignored error: %s", _exc)
        return {
            "rows": rows,
            "total": len(rows),
            "confirmed": sum(
                1 for row in rows if row["status_label"] == "낙찰 확정"
            ),
            "candidates": sum(
                1 for row in rows if row["status_label"] == "입찰 후보"
            ),
        }

    def reconcile_band_sales_and_hide_bunjang(
        self,
        *,
        auto_mode: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Read only default/slot2 own posts, mark OS SOLD, then hide Bunjang."""
        registry = getattr(self, "channel_registry", None)
        band_adapters: list[Any] = []
        if registry is not None:
            by_account: dict[str, Any] = {}
            for adapter in registry.list_by_channel(ChannelCode.BAND):
                account_id = str(getattr(adapter, "account_id", "") or "")
                if account_id in {"default", "slot2"}:
                    by_account.setdefault(account_id, adapter)
            band_adapters = [
                by_account[account_id]
                for account_id in ("default", "slot2")
                if account_id in by_account
            ]
        result = CashflowService(self.db).reconcile_band_sales_and_hide_bunjang(
            band_adapters=band_adapters,
            hide_callback=self.set_bunjang_hidden_batch,
            auto_mode=auto_mode,
            progress_callback=progress_callback,
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker) and not result.get("band_sync_failed"):
            for adapter in band_adapters:
                account_id = str(getattr(adapter, "account_id", "default") or "default")
                try:
                    marker("band", account_id)
                except Exception as _exc:
                    logger.debug("cashflow_service ignored error: %s", _exc)
        return result

    def reconcile_band_sales_and_delete_bunjang(
        self,
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Deprecated name retained for callers; it performs hidden-state changes only."""
        return self.reconcile_band_sales_and_hide_bunjang(
            progress_callback=progress_callback
        )

    def run_band_daily_sync_and_learn(
        self,
        *,
        manual: bool = False,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Run the 21:30 owned-account sync followed immediately by seven-day learning."""
        now = kst_now()
        with self.db.read_connection() as conn:
            row = conn.execute(
                "SELECT last_planned_for_date FROM scheduler_checkpoints WHERE task_key = ?;",
                (_BAND_DAILY_CHECKPOINT,),
            ).fetchone()
        last_completed = str(row["last_planned_for_date"] or "") if row else ""
        planned_slot = (
            now.date().isoformat()
            if manual and now.time() >= time(21, 30)
            else pending_band_daily_sync_slot(now, last_completed)
        )
        if not manual and planned_slot is None:
            return {"skipped": True, "reason": "오늘 회차가 이미 완료되었습니다."}

        if planned_slot:
            with self.db.write_transaction() as conn:
                current = conn.execute(
                    """SELECT last_planned_for_date, status, detail_json
                       FROM scheduler_checkpoints WHERE task_key = ?;""",
                    (_BAND_DAILY_CHECKPOINT,),
                ).fetchone()
                if (
                    not manual
                    and current
                    and str(current["last_planned_for_date"] or "") == planned_slot
                ):
                    return {"skipped": True, "reason": "해당 회차가 이미 완료되었습니다."}
                if current and current["status"] == "RUNNING":
                    try:
                        details = json.loads(str(current["detail_json"] or "{}"))
                        running_pid = int(details.get("pid", 0))
                        running_slot = str(details.get("running_slot", ""))
                        if running_slot == planned_slot and running_pid > 0:
                            os.kill(running_pid, 0)
                            return {"skipped": True, "reason": "같은 회차가 이미 실행 중입니다."}
                    except (OSError, ValueError, TypeError, json.JSONDecodeError) as _exc:
                        logger.debug("cashflow_service ignored error: %s", _exc)
                conn.execute(
                    """INSERT INTO scheduler_checkpoints (
                           task_key, last_started_at, status, detail_json, updated_at
                       ) VALUES (?, ?, 'RUNNING', ?, ?)
                       ON CONFLICT(task_key) DO UPDATE SET
                           last_started_at = excluded.last_started_at,
                           status = 'RUNNING', detail_json = excluded.detail_json,
                           updated_at = excluded.updated_at;""",
                    (
                        _BAND_DAILY_CHECKPOINT,
                        now.isoformat(timespec="seconds"),
                        json.dumps({"running_slot": planned_slot, "pid": os.getpid()}),
                        now.isoformat(timespec="seconds"),
                    ),
                )

        try:
            sync_result = self.reconcile_band_sales_and_hide_bunjang(
                auto_mode=not manual, progress_callback=progress_callback
            )
            if sync_result.get("band_sync_failed"):
                raise RuntimeError(
                    "밴드 계정 스캔 실패: "
                    + json.dumps(sync_result["band_sync_failed"], ensure_ascii=False)
                )
            posts = self.learn_band_market_history(
                days=7,
                skip_existing_closed=True,
                progress_callback=progress_callback,
            )
        except Exception as exc:
            if planned_slot:
                with self.db.write_transaction() as conn:
                    conn.execute(
                        """UPDATE scheduler_checkpoints
                           SET status='FAILED', detail_json=?, updated_at=?
                           WHERE task_key=?;""",
                        (json.dumps({"error": f"{type(exc).__name__}: {exc}"}),
                         kst_now().isoformat(timespec="seconds"), _BAND_DAILY_CHECKPOINT),
                    )
            raise
        if planned_slot:
            finished = kst_now().isoformat(timespec="seconds")
            with self.db.write_transaction() as conn:
                conn.execute(
                    """UPDATE scheduler_checkpoints
                       SET last_planned_for_date=?, last_succeeded_at=?, status='SUCCEEDED',
                           detail_json=?, updated_at=? WHERE task_key=?;""",
                    (
                        planned_slot,
                        finished,
                        json.dumps({"sold": sync_result.get("os_marked_sold", []),
                                    "hidden": sync_result.get("bunjang_hidden", []),
                                    "learned_posts": len(posts)}, ensure_ascii=False),
                        finished,
                        _BAND_DAILY_CHECKPOINT,
                    ),
                )
        return {"skipped": False, "slot": planned_slot, "sync": sync_result, "posts": posts}

    def apply_and_push_bunjang_urgent(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        allow_below_floor: bool = False,
        push_remote: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        candidates = service.resolve_candidates(items, policy=policy)
        skus = SkuRepository(self.db)
        already_synced: list[str] = []
        for candidate in candidates:
            if not candidate.bunjang_eligible:
                continue
            sku = skus.get_sku(candidate.sku_id)
            if sku is None:
                continue
            backup = sku.attributes.get("cashflow_backup")
            if (
                isinstance(backup, Mapping)
                and sku.attributes.get("bunjang_sync_dirty") is False
            ):
                already_synced.append(candidate.sku_id)
        already_synced = list(dict.fromkeys(already_synced))
        already_synced_set = set(already_synced)
        apply_items = [
            item
            for item in items
            if (
                item.sku_id
                if isinstance(item, CashflowCandidate)
                else str(item.get("sku_id") or "")
                if isinstance(item, Mapping)
                else str(item or "")
            )
            not in already_synced_set
        ]
        local = service.apply_bunjang_urgent_prices(
            apply_items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            policy=policy,
        )
        pushed: dict[str, Any] | None = None
        if push_remote and local["applied_sku_ids"]:
            try:
                pushed = self.push_bunjang_updates(
                    list(local["applied_sku_ids"]),
                    progress_callback=progress_callback,
                )
            except Exception as exc:
                pending_ids = list(local["applied_sku_ids"])
                pushed = {
                    "applied_sku_ids": [],
                    "failed_count": len(pending_ids),
                    "failed": [
                        {
                            "sku_id": sku_id,
                            "error": f"{type(exc).__name__}: {exc}",
                        }
                        for sku_id in pending_ids
                    ],
                }
        applied_ids = (
            list(pushed.get("applied_sku_ids", ()))
            if pushed is not None
            else list(local["applied_sku_ids"])
        )
        push_failed = int(pushed.get("failed_count", 0)) if pushed else 0
        return {
            "applied_count": len(applied_ids),
            "applied_sku_ids": applied_ids,
            "local_applied_count": int(local["applied_count"]),
            "local_applied_sku_ids": list(local["applied_sku_ids"]),
            "blocked_count": int(local["blocked_count"]),
            "blocked": local["blocked"],
            "excluded_count": int(local["excluded_count"]),
            "excluded": local["excluded"],
            "failed_count": int(local["failed_count"]) + push_failed,
            "local_failed": local["failed"],
            "already_synced_count": len(already_synced),
            "already_synced_sku_ids": already_synced,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def restore_and_push_bunjang_backup(
        self,
        sku_ids: Sequence[str],
        *,
        push_remote: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        local = CashflowService(self.db).restore_bunjang_backup_prices(sku_ids)
        pushed: dict[str, Any] | None = None
        if push_remote and local["restored_sku_ids"]:
            pushed = self.push_bunjang_updates(
                list(local["restored_sku_ids"]),
                progress_callback=progress_callback,
            )
        return {
            **local,
            "pushed": pushed is not None,
            "push": pushed,
        }

    def enqueue_band_channeling_reservations(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        mode: str = "SHELL",
        allow_below_floor: bool = False,
        policy: CashflowPolicy | None = None,
        direct_shell: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
        allow_excluded: bool = False,
    ) -> dict[str, Any]:
        self._assert_not_in_damine_band_lockout()
        try:
            from nnos.channels.band.shell_bridge import ShellBandBridge

            bridge = ShellBandBridge(
                self.storage,
                self.db,
                self.channel_registry,
                background_mode=bool(getattr(self, "chrome_background_mode", False)),
            )
            account_ids = {
                account.id
                for account in bridge.accounts_store.load()
                if account.enabled and account.id in {"default", "slot2"}
            }
        except (ImportError, AttributeError, TypeError, OSError):
            account_ids = set()
            bridge = None
        use_shell = bool(direct_shell and bridge is not None and account_ids)
        result = CashflowService(self.db).enqueue_band_channeling_reservations(
            items, mode=mode, allow_below_floor=allow_below_floor, policy=policy,
            direct_shell=use_shell, progress_callback=progress_callback,
            allow_excluded=allow_excluded,
        )
        if not use_shell:
            return result
        shell_result = bridge.publish_cashflow_reservations(
            result.get("queued", ()),
            progress_callback=progress_callback,
            background=bool(getattr(self, "chrome_background_mode", False)),
        )
        marker = getattr(self, "mark_channel_session_verified", None)
        if callable(marker):
            for account in shell_result.get("succeeded_accounts", ()):
                try:
                    marker("band", str(account))
                except Exception as _exc:
                    logger.debug("cashflow_service ignored error: %s", _exc)
        ok_ids = set(shell_result.get("succeeded_sku_ids", ()))
        result.update(
            planned_count=int(result.get("queued_count", 0)),
            queued_count=int(shell_result.get("queued_count", 0)),
            queued=[
                x for x in result.get("queued", ())
                if isinstance(x, dict) and str(x.get("sku_id") or "") in ok_ids
            ],
            messages=list(shell_result.get("messages", ())),
            shell_band=shell_result,
            shell_band_direct=True,
        )
        result["failed_count"] += int(shell_result.get("failed_count", 0))
        result["failed"].extend(shell_result.get("failed", ()))
        return result

    def enqueue_band_solo_reservations(
        self,
        sku_ids: Sequence[str],
        *,
        band_price_override_krw: int | None = None,
        direct_shell: bool = True,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Prepare ledger SKUs for BAND-only publishing, then use the shared pipeline."""
        self._assert_not_in_damine_band_lockout()
        service = CashflowService(self.db)
        candidates, skipped, preparation_failures = service._prepare_band_solo_candidates(
            sku_ids,
            band_price_override_krw=band_price_override_krw,
            progress_callback=progress_callback,
        )
        result = self.enqueue_band_channeling_reservations(
            candidates,
            mode="SHELL",
            allow_below_floor=True,
            policy=CashflowPolicy(exclude_new_sourcing=False),
            direct_shell=direct_shell,
            progress_callback=progress_callback,
            allow_excluded=True,
        )
        result["failed"].extend(preparation_failures)
        result["failed_count"] += len(preparation_failures)
        result["skipped"] = skipped
        result["skipped_count"] = len(skipped)
        return result

    def execute_full_cashflow_channeling(
        self,
        items: Sequence[CashflowCandidate | str | Mapping[str, Any]],
        *,
        add_same_day_tag: bool = True,
        add_bundle_notice: bool = True,
        band_mode: str = "SHELL",
        allow_below_floor: bool = False,
        push_bunjang: bool = True,
        enqueue_band: bool = True,
        policy: CashflowPolicy | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        service = CashflowService(self.db)
        active_policy = policy or CashflowPolicy()
        resolved = service.resolve_candidates(items, policy=active_policy)
        bunjang_result = self.apply_and_push_bunjang_urgent(
            items,
            add_same_day_tag=add_same_day_tag,
            add_bundle_notice=add_bundle_notice,
            allow_below_floor=allow_below_floor,
            push_remote=push_bunjang,
            policy=policy,
            progress_callback=progress_callback,
        )
        band_result: dict[str, Any] | None = None
        if enqueue_band:
            band_result = self.enqueue_band_channeling_reservations(
                resolved,
                mode=band_mode,
                allow_below_floor=allow_below_floor,
                policy=active_policy,
                progress_callback=progress_callback,
            )
        band_queued_ids = (
            [str(item.get("sku_id", "")) for item in band_result.get("queued", ())]
            if band_result is not None
            else []
        )
        changed_ids = list(
            dict.fromkeys([*bunjang_result["local_applied_sku_ids"], *band_queued_ids])
        )
        bunjang_target_count = len(
            {
                candidate.sku_id
                for candidate in resolved
                if candidate.bunjang_eligible
            }
        )
        bunjang_complete_count = min(
            bunjang_target_count,
            int(bunjang_result["applied_count"])
            + int(bunjang_result.get("already_synced_count", 0)),
        )
        bunjang_not_applied_count = max(
            0, bunjang_target_count - bunjang_complete_count
        )
        bunjang_summary = (
            f"번개 반영 {bunjang_complete_count}건 / "
            f"미반영 {bunjang_not_applied_count}건"
        )
        failure_details: list[Mapping[str, Any]] = [
            item
            for item in bunjang_result.get("local_failed", ())
            if isinstance(item, Mapping)
        ]
        pushed = bunjang_result.get("push")
        if isinstance(pushed, Mapping):
            failure_details.extend(
                item
                for item in pushed.get("failed", ())
                if isinstance(item, Mapping)
            )
        not_applied_reasons = []
        if bunjang_result.get("failed_count"):
            not_applied_reasons.append(f"실패 {bunjang_result['failed_count']}건")
        if bunjang_result.get("blocked_count"):
            not_applied_reasons.append(f"방어선 차단 {bunjang_result['blocked_count']}건")
        if bunjang_result.get("excluded_count"):
            not_applied_reasons.append(f"제외 {bunjang_result['excluded_count']}건")
        if isinstance(pushed, Mapping) and pushed.get("skipped_count"):
            not_applied_reasons.append(
                f"원격 리스팅 미확인 {pushed['skipped_count']}건"
            )
        if not_applied_reasons:
            bunjang_summary += f" ({' · '.join(not_applied_reasons)})"
        if failure_details:
            first_error = str(
                failure_details[0].get("error")
                or failure_details[0].get("reason")
                or "상세 원인 미제공"
            )
            bunjang_summary += f" · 첫 실패: {first_error[:120]}"
        return {
            "requested_count": len(items),
            "bunjang_applied_count": int(bunjang_result["applied_count"]),
            "bunjang_local_applied_count": int(
                bunjang_result["local_applied_count"]
            ),
            "bunjang_failed_count": int(bunjang_result["failed_count"]),
            "bunjang_blocked_count": int(bunjang_result["blocked_count"]),
            "bunjang_already_synced_count": int(
                bunjang_result.get("already_synced_count", 0)
            ),
            "bunjang_not_applied_count": bunjang_not_applied_count,
            "bunjang_summary": bunjang_summary,
            "band_queued_count": (
                int(band_result["queued_count"]) if band_result is not None else 0
            ),
            "band_already_channeled_count": (
                len(band_result["already_channeled"])
                if band_result is not None
                else 0
            ),
            "band_blocked_count": (
                int(band_result.get("blocked_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible_count": (
                int(band_result.get("skipped_ineligible_count", 0))
                if band_result is not None
                else 0
            ),
            "band_skipped_ineligible": (
                list(band_result.get("skipped_ineligible", ()))
                if band_result is not None
                else []
            ),
            "band_failed_count": (
                int(band_result.get("failed_count", 0))
                if band_result is not None
                else 0
            ),
            "band_days_span": (
                int(band_result.get("days_span", 0))
                if band_result is not None
                else 0
            ),
            "band_first_scheduled_kst": (
                band_result.get("first_scheduled_kst")
                if band_result is not None
                else None
            ),
            "band_last_scheduled_kst": (
                band_result.get("last_scheduled_kst")
                if band_result is not None
                else None
            ),
            "skus_changed": changed_ids,
            "bunjang": bunjang_result,
            "band": band_result,
        }

    def build_band_urgent_copy(
        self,
        items: Sequence[CashflowCandidate],
        *,
        mode: str = "URGENT_SALE",
    ) -> str:
        return CashflowService(self.db).build_band_copy_text(items, mode=mode)


__all__ = [
    "BAND_ALLOWED_PRICES",
    "CashflowCandidate",
    "CashflowPolicy",
    "CashflowService",
    "CashflowServiceMixin",
    "SAME_DAY_TAG",
    "URGENT_SALE_NOTICE",
    "_ACTIVE_CHANNEL_STATUSES",
    "_BAND_CHANNELED_STATUSES",
    "_BAND_DAILY_CHECKPOINT",
    "_BAND_SALE_STATUSES",
    "_BAND_UNKNOWN_DATE",
    "_BOTTOM_TOKENS",
    "_BUNJANG_TITLE_LIMIT",
    "_CHANNEL_ORDER",
    "_COAT_TOKENS",
    "_HEAVY_OUTERWEAR_TOKENS",
    "_LIGHT_OUTERWEAR_TOKENS",
    "_LIGHT_TOP_TOKENS",
    "_MID_TOP_TOKENS",
    "_NON_TERMINAL_STATES",
    "_PADDING_TOKENS",
    "_TIER_LABELS",
    "_WINTER_TOKENS",
    "_ai_price_anchor",
    "_attribute_anchor_int",
    "_attribute_float",
    "_attribute_int",
    "_band_eligibility",
    "_band_post_title",
    "_band_price_bounds",
    "_band_row_date",
    "_band_row_is_sale",
    "_bunjang_title_with_same_day_tag",
    "_candidate_reference_date",
    "_ceil_1000",
    "_compute_ai_optimal_price_krw",
    "_compute_band_price_krw",
    "_date_prefix",
    "_earliest_band_schedule",
    "_estimate_garment_weight_kg",
    "_fee_basis_points",
    "_is_band_padding",
    "_is_band_padding_or_coat",
    "_is_excluded_attribute",
    "_normalize_tier",
    "_resolve_band_gender",
    "_round_1000",
    "_round_ratio_krw",
    "_safe_krw",
    "_sku_reference_date",
    "_snap_band_trade_price",
    "_snap_interval_to_ten",
    "_snap_minute_to_ten",
    "emit_progress",
    "match_band_sold_signal",
    "pending_band_daily_sync_slot",
    "reconcile_band_sales_and_delete_bunjang",
    "reconcile_band_sales_and_hide_bunjang",
    "signal_identity",
    "summarize_band_sales_by_date",
]

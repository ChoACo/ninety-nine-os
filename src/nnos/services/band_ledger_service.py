"""Standalone Naver Band ledger orchestration mixin (PR-33.3).

Extracted from ``cashflow_service.py`` so Band standalone ledger synchronization,
1:1 cross-channel linking, and confirmed-sale reconciliation live in a dedicated
cohesive service module.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from datetime import timedelta
from typing import Any

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository

logger = logging.getLogger(__name__)


class BandLedgerServiceMixin:
    """Standalone Naver Band 30-day ledger import, 1:1 cross-linking, and sale confirmation."""

    db: Any

    def _assert_not_in_damine_band_lockout(self) -> None:
        """Block non-permission Band tasks during Damine's 20:58~21:00 / 21:28~21:30 window."""
        from nnos.domain.damine_lockout import is_damine_lockout_window_kst

        if is_damine_lockout_window_kst():
            raise RuntimeError(
                "다미네 9시/22시 마감 보호 구간에는 모든 스토어의 밴드 작업을 일시 차단합니다."
            )
        if str(getattr(self, "store_id", "") or "") != "damine":
            return
        from nnos.domain.damine_lockout import (
            DAMINE_BAND_COMMENT_CLOSE_KEY,
            DAMINE_BAND_COMMENT_OPEN_KEY,
            damine_band_lockout_reason,
        )
        from nnos.ledger.checkpoint_repo import CheckpointRepository

        repo = CheckpointRepository(self.db)
        completed: dict[str, str] = {}
        for key in (DAMINE_BAND_COMMENT_CLOSE_KEY, DAMINE_BAND_COMMENT_OPEN_KEY):
            cp = repo.get_checkpoint(key)
            if cp is not None and cp.last_planned_for_date:
                completed[key] = str(cp.last_planned_for_date)
        reason = damine_band_lockout_reason(kst_now(), completed)
        if reason:
            raise RuntimeError(reason)

    def warm_band_sessions(
        self,
        *,
        accounts: Sequence[str] = ("default",),
        background: bool = True,
    ) -> dict[str, dict[str, Any]]:
        """Pre-warm Naver Band headless Chrome CDP session(s) for this store."""
        from nnos.channels.band.shell_band.band_session import BandSession

        storage = getattr(self, "storage", None)
        app_root = getattr(storage, "app_root", None) if storage is not None else None
        results: dict[str, dict[str, Any]] = {}
        for account_id in accounts:
            acc = str(account_id or "default").strip() or "default"
            session_root = (app_root / "band" / acc) if app_root is not None else None
            session = BandSession(root=session_root)
            results[acc] = session.open(background=background)
        return results

    def reconcile_band_cross_links(self, *, days: int = 30) -> dict[str, int]:
        """Backfill standalone Band ledger posts and run strict 1:1 cross-channel linking."""
        from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
        from nnos.ledger.band_ledger_repo import BandLedgerRepository

        band_repo = BandLedgerRepository(self.db)
        backfilled = band_repo.backfill_from_band_market_posts(days=max(days, 90))
        link_result = ChannelCrossLinker(self.db).reconcile_band_to_skus(days=days)
        return {
            "backfilled_posts": backfilled,
            "total_band_posts": int(link_result.get("total_band_posts", 0)),
            "linked_1to1": int(link_result.get("linked_1to1", 0)),
            "band_only": int(link_result.get("band_only", 0)),
            "created_listings": int(link_result.get("created_listings", 0)),
        }

    def import_band_30d_ledger(
        self,
        *,
        days: int = 30,
        background: bool | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Collect 30-day own Band posts into standalone Band ledger, then 1:1 cross-link."""
        from nnos.domain.metadata_repair import infer_sku_metadata
        from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
        from nnos.ledger.band_ledger_repo import (
            BandLedgerPost,
            BandLedgerRepository,
            extract_band_pid,
            is_band_notice,
            normalize_band_url,
        )

        incremental = days <= 7
        extra_unconfirmed_urls: list[tuple[str, str]] = []
        if incremental:
            cutoff_30d = (kst_now() - timedelta(days=30)).isoformat(timespec="seconds")
            with self.db.read_connection() as conn:
                cand_rows = conn.execute(
                    """
                    SELECT account_id, post_url
                    FROM band_ledger_posts
                    WHERE UPPER(post_status) = 'BID_CANDIDATE'
                      AND COALESCE(post_url, '') != ''
                      AND (posted_at = '' OR posted_at >= ?)
                      AND (
                          COALESCE(buyer_name, '') = ''
                          OR COALESCE(winning_comment, '') NOT LIKE '%@%'
                      )
                    ORDER BY posted_at DESC
                    LIMIT 20;
                    """,
                    (cutoff_30d,),
                ).fetchall()
            extra_unconfirmed_urls = [
                (str(r["account_id"] or "default"), str(r["post_url"] or ""))
                for r in cand_rows
                if str(r["post_url"] or "").strip()
            ]

        scan = self.scan_band_own_posts_with_matches(  # type: ignore[attr-defined]
            days=days,
            background=background,
            extra_unconfirmed_urls=extra_unconfirmed_urls,
            progress_callback=progress_callback,
        )
        rows = scan.get("rows", []) if isinstance(scan, dict) else []
        band_repo = BandLedgerRepository(self.db)
        if not incremental:
            band_repo.backfill_from_band_market_posts(days=max(days, 90))

        standalone_posts: list[BandLedgerPost] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url = normalize_band_url(row.get("post_url"))
            if not url:
                continue
            title = str(row.get("title") or "").strip()
            list_price = max(0, int(row.get("list_price_krw") or 0))
            sold_price_raw = row.get("sold_price_krw")
            sold_price = int(sold_price_raw) if sold_price_raw is not None else None
            inferred = infer_sku_metadata(
                title=title,
                current_size=str(row.get("size") or "Free"),
                price_krw=sold_price or list_price,
            )
            status_label = str(row.get("status_label") or "")
            post_status = (
                "SOLD"
                if status_label == "낙찰 확정"
                else "BIDDING"
                if status_label == "입찰중 (마감전)"
                else "BID_CANDIDATE"
                if status_label == "입찰 후보"
                else "ACTIVE"
            )
            body_text = str(row.get("body_text") or row.get("content") or "").strip()
            if is_band_notice(
                title=title,
                body_text=body_text,
                list_price_krw=list_price,
                brand=inferred.brand,
            ):
                post_status = "NOTICE"
            standalone_posts.append(
                BandLedgerPost(
                    band_pid=extract_band_pid(url),
                    post_uid=str(row.get("post_uid") or ""),
                    post_url=url,
                    account_id=str(row.get("account_id") or "default") or "default",
                    title=title,
                    body_text=body_text,
                    brand=inferred.brand,
                    category=inferred.category,
                    gender_target=inferred.gender_target.value,
                    size=inferred.size,
                    garment_season=inferred.garment_season,
                    market_tier=inferred.market_tier,
                    list_price_krw=list_price,
                    sold_price_krw=sold_price,
                    post_status=post_status,
                    comment_count=max(0, int(row.get("comment_count") or 0)),
                    comments_summary=str(row.get("comments_summary") or ""),
                    buyer_name=str(row.get("buyer_name") or ""),
                    winning_comment=str(row.get("winning_or_last_comment") or ""),
                    thumbnail_path=str(row.get("thumbnail_path") or ""),
                    photo_urls=tuple(
                        str(u).strip()
                        for u in (row.get("photo_urls") or ())
                        if str(u).strip()
                    ),
                    posted_at=str(row.get("posted_at") or ""),
                )
            )
        if standalone_posts:
            band_repo.upsert_posts(standalone_posts)
        deleted_pids: list[str] = []
        if not incremental and standalone_posts:
            scanned_accounts = {post.account_id for post in standalone_posts if post.account_id}
            active_pids = {post.band_pid for post in standalone_posts if post.band_pid}
            deleted_pids = band_repo.mark_missing_posts_deleted(
                active_band_pids=active_pids,
                days=days,
                scanned_accounts=scanned_accounts,
            )
            if deleted_pids:
                listings = ListingRepository(self.db)
                del_placeholders = ",".join("?" for _ in deleted_pids)
                with self.db.read_connection() as conn:
                    linked_skus = [
                        str(r["sku_id"])
                        for r in conn.execute(
                            f"""
                            SELECT DISTINCT sku_id FROM cross_channel_links
                            WHERE UPPER(channel_code) = 'BAND'
                              AND remote_pid IN ({del_placeholders});
                            """,
                            tuple(deleted_pids),
                        ).fetchall()
                        if str(r["sku_id"] or "")
                    ]
                for sku_id in linked_skus:
                    for listing in listings.list_for_sku(sku_id):
                        if listing.channel_code == ChannelCode.BAND and listing.listing_status in {
                            ListingStatus.ACTIVE,
                            ListingStatus.RESERVED,
                        }:
                            try:
                                listings.transition_listing(
                                    listing.listing_id,
                                    ListingStatus.DELISTED,
                                    expected_from=listing.listing_status,
                                    error_detail="DELETED_ON_BAND",
                                )
                            except Exception:
                                pass
        from nnos.ledger.hub_sync_repo import backfill_band_ledger_photos_from_market_posts

        backfill_band_ledger_photos_from_market_posts(self.db)
        repaired_meta = (
            0 if incremental else band_repo.repair_all_metadata(days=max(days, 90))
        )
        notice_posts = band_repo.reconcile_notice_posts()
        sanitized_photos = band_repo.sanitize_band_photo_urls()

        backed_up_photos = 0
        storage = getattr(self, "storage", None)
        app_root = getattr(storage, "app_root", None) if storage is not None else None
        if app_root is not None:
            photo_targets = (
                standalone_posts if incremental else band_repo.list_posts(days=days)
            )
            for post in photo_targets:
                try:
                    saved = band_repo.backup_post_photos(app_root, post)
                    if saved:
                        backed_up_photos += 1
                except Exception:
                    continue

        link_result = ChannelCrossLinker(self.db).reconcile_band_to_skus(days=days)
        notice_auto_links = band_repo.unlink_notice_auto_matches()
        from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

        band_sold_synced = CoreSyncOrchestrator(self.db).reconcile_band_sold_to_os(
            grace_days=7
        )
        listing_reconcile = band_repo.reconcile_channel_listings()
        from nnos.ledger.band_head import deduplicate_active_band_posts

        with self.db.write_transaction() as conn:
            band_dedup = deduplicate_active_band_posts(conn)
        return {
            "total_posts": int(scan.get("total", len(rows))),
            "matched_skus": int(link_result.get("linked_1to1", 0)),
            "visual_linked": int(link_result.get("visual_linked", 0)),
            "linked_listings": int(link_result.get("created_listings", 0)),
            "band_only": int(link_result.get("band_only", 0)),
            "repaired_meta": repaired_meta,
            "backed_up_photos": backed_up_photos,
            "confirmed_sold": int(scan.get("confirmed", 0)),
            "bid_candidates": int(scan.get("candidates", 0)),
            "band_sold_synced": band_sold_synced,
            "notice_posts": notice_posts,
            "sanitized_photo_rows": int(sanitized_photos.get("cleaned_rows") or 0),
            "notice_auto_links_removed": notice_auto_links,
            "band_listing_reconcile": listing_reconcile,
            "superseded_duplicate_posts": int(band_dedup.get("superseded_posts", 0)),
            "deleted_posts": len(deleted_pids),
            "days": days,
        }

    def sync_band_live_reservations(
        self,
        *,
        accounts: Sequence[str] = ("default", "slot2"),
        background: bool = True,
    ) -> dict[str, Any]:
        """Inspect live Band '예약된 게시글' per account and reconcile DB RESERVED rows."""
        self._assert_not_in_damine_band_lockout()
        from nnos.channels.band.shell_band.band_batch import inspect_account_reservations
        from nnos.channels.band.shell_band.band_session import BandSession
        from nnos.ledger.band_head import (
            deduplicate_active_band_posts,
            reconcile_live_reservations,
        )
        from nnos.transports.chrome_guard import acquire_global_chrome_lock

        storage = getattr(self, "storage", None)
        app_root = getattr(storage, "app_root", None) if storage is not None else None
        per_account: dict[str, dict[str, Any]] = {}
        total_live = 0
        total_promoted = 0
        total_cancelled = 0
        total_deduped = 0

        for raw_acct in accounts:
            acc = str(raw_acct or "default").strip() or "default"
            session_root = (app_root / "band" / acc) if app_root is not None else None
            if acc != "default" and session_root is not None and not session_root.exists():
                continue
            session = BandSession(root=session_root)
            try:
                with acquire_global_chrome_lock():
                    info = inspect_account_reservations(session, background=background)
            except Exception as exc:
                logger.warning("Band reservation live sync failed (%s): %s", acc, exc)
                per_account[acc] = {"logged_in": False, "error": f"{type(exc).__name__}: {exc}"}
                continue
            if not info.get("logged_in"):
                per_account[acc] = {"logged_in": False, "reserved_count": None}
                continue
            live_posts = list(info.get("reserved_posts") or ())
            with self.db.write_transaction() as conn:
                rec = reconcile_live_reservations(
                    conn,
                    account_id=acc,
                    live_reserved_posts=live_posts,
                )
            per_account[acc] = {"logged_in": True, **rec}
            total_live += int(rec.get("live_reserved_count", 0))
            total_promoted += int(rec.get("promoted_published", 0))
            total_cancelled += int(rec.get("cancelled_on_band", 0))
            total_deduped += int(rec.get("deduped_existing", 0))

        with self.db.write_transaction() as conn:
            band_dedup = deduplicate_active_band_posts(conn)

        return {
            "accounts": per_account,
            "live_reserved_count": total_live,
            "promoted_published": total_promoted,
            "cancelled_on_band": total_cancelled,
            "deduped_existing": total_deduped,
            "superseded_posts": int(band_dedup.get("superseded_posts", 0)),
        }

    def import_band_incremental_ledger(
        self,
        *,
        days: int = 3,
        background: bool | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Fast incremental Band ledger sync (default 3 days) with 1:1 cross-link and SOLD sync."""
        return self.import_band_30d_ledger(
            days=max(1, int(days)),
            background=background,
            progress_callback=progress_callback,
        )

    def confirm_band_sold_match_candidates(
        self,
        candidates: Sequence[Any],
        *,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply only user-confirmed rows, then hide linked Bunjang listings."""
        from nnos.services.cashflow_service import (
            CashflowService,
            _band_candidate_is_safe,
            _band_post_url_owners,
        )

        service = CashflowService(self.db)
        skus = {sku.sku_id: sku for sku in service._load_skus()}
        now_iso = service._now().isoformat(timespec="seconds")
        listings = ListingRepository(self.db)
        repo = SkuRepository(self.db)
        direct_url_owners = _band_post_url_owners(self.db, tuple(skus.values()))
        confirmed: dict[str, Any] = {}
        for candidate in candidates:
            sku_id = str(getattr(candidate, "sku_id", "") or "")
            sku = skus.get(sku_id)
            if (
                sku is not None
                and _band_candidate_is_safe(
                    candidate, sku, direct_url_owners=direct_url_owners
                )
                and sku_id
                and sku_id not in confirmed
            ):
                confirmed[sku_id] = candidate
        marked: list[str] = []
        for index, (sku_id, candidate) in enumerate(confirmed.items(), start=1):
            sku = skus.get(sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            confirmed_price = int(getattr(candidate, "sold_price_krw", 0) or 0)
            if confirmed_price <= 0:
                confirmed_price = int(
                    sku.band_list_price_krw or sku.base_list_price_krw or 0
                )
            from datetime import timedelta

            eligible_iso = (service._now() + timedelta(days=7)).isoformat(
                timespec="seconds"
            )
            sold_attrs = dict(sku.attributes)
            sold_attrs["band_sold_at"] = now_iso
            sold_attrs["bunjang_delete_eligible_at"] = eligible_iso
            sold_attrs["bunjang_hidden"] = True
            repo.update_sku(
                sku_id,
                expected_lock_version=sku.lock_version,
                state=SkuState.SOLD,
                sold_channel=ChannelCode.BAND,
                sold_account_id=str(
                    getattr(candidate, "account_id", "default") or "default"
                ),
                sold_reference_url=str(getattr(candidate, "post_url", "") or "") or None,
                final_sold_price=confirmed_price,
                sold_at=now_iso,
                attributes=sold_attrs,
            )
            marked.append(sku_id)
            try:
                from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository

                SaleOutcomeRepository(self.db).upsert_sale_outcome(
                    sku_id=sku_id,
                    channel_code=ChannelCode.BAND.value,
                    initial_list_price_krw=int(sku.base_list_price_krw or confirmed_price or 0),
                    final_sold_price_krw=int(confirmed_price or sku.band_list_price_krw or 0),
                    sold_at=now_iso,
                    source="MANUAL_CONFIRM",
                    brand=sku.brand or "",
                    category=sku.category or "",
                    size=sku.size or "",
                    gender_target=sku.gender_target.value if sku.gender_target else "",
                )
            except Exception as exc:
                logger.debug("Ignored %s recording band sale outcome: %s", type(exc).__name__, exc)
            post_url = str(getattr(candidate, "post_url", "") or "")
            if post_url:
                try:
                    with self.db.write_transaction() as conn:
                        conn.execute(
                            "UPDATE band_market_posts "
                            "SET sku_id = ?, is_sold = 1, "
                            "sold_price_krw = COALESCE(sold_price_krw, ?) "
                            "WHERE post_url = ?;",
                            (sku_id, confirmed_price, post_url),
                        )
                    from nnos.ledger.band_ledger_repo import (
                        BandLedgerRepository,
                        extract_band_pid,
                    )

                    band_repo = BandLedgerRepository(self.db)
                    band_repo.mark_band_post_sold(
                        post_url=post_url, sold_price_krw=confirmed_price
                    )
                    band_repo.upsert_cross_link(
                        sku_id=sku_id,
                        channel_code=ChannelCode.BAND.value,
                        remote_pid=extract_band_pid(post_url),
                        account_id=str(
                            getattr(candidate, "account_id", "default") or "default"
                        ),
                        remote_url=post_url,
                        match_status="CONFIRMED",
                        confidence=1.0,
                        match_rationale="판매확정 (영구 1:1 연결)",
                    )
                except Exception as exc:
                    logger.debug(
                        "Ignored %s in confirm_band_sold_match_candidates: %s",
                        type(exc).__name__, exc,
                    )
            for listing in listings.list_for_sku(sku_id):
                if (
                    listing.channel_code == ChannelCode.BAND
                    and listing.remote_url == post_url
                    and listing.listing_status != ListingStatus.SOLD_HERE
                ):
                    try:
                        listings.transition_listing(
                            listing.listing_id,
                            ListingStatus.SOLD_HERE,
                            expected_from=listing.listing_status,
                            now=now_iso,
                        )
                    except Exception as exc:
                        logger.debug(
                            "Ignored %s in confirm_band_sold_match_candidates: %s",
                            type(exc).__name__, exc,
                        )
            service._emit_progress(
                progress_callback,
                index,
                len(confirmed),
                f"OS SOLD 반영 {sku_id}",
            )
        hidden_result = (
            self.set_bunjang_hidden_batch(marked, hidden=True)  # type: ignore[attr-defined]
            if marked
            else {"changed_sku_ids": [], "failed": []}
        )
        return {
            "os_marked_sold": marked,
            "bunjang_hidden": list(hidden_result.get("changed_sku_ids", ())),
            "bunjang_hide_failed": list(hidden_result.get("failed", ())),
        }

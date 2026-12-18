"""3-Core Unified Sync, Bidirectional Same-Action Propagation & Consistency Engine (PR-33.4).

Connects the 3 cores (Bunjang <-> OS Core <-> Naver Band) cleanly through
``cross_channel_links`` so edits, metadata repairs, price updates, and SOLD
transitions stay consistent across every core without duplicating state or
violating safety invariants (no Bunjang remote-delete, fail-closed Band cleanup).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import ChannelCode, GenderTarget, SkuState
from nnos.intelligence.channel_cross_linker import ChannelCrossLinker
from nnos.ledger.band_ledger_repo import BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.inventory_audit_service import audit_active_inventory

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ThreeCoreConsistencySnapshot:
    """Single authoritative cross-core health & drift summary."""

    os_active_skus: int
    bunjang_active: int
    bunjang_dirty: int
    band_active: int
    band_sold_30d: int
    linked_1to1: int
    drift_band_sold_bunjang_active: int
    drift_os_sold_band_active: int
    drift_metadata_mismatch: int
    audit_critical_count: int
    audit_warning_count: int

    @property
    def total_drift(self) -> int:
        return (
            self.drift_band_sold_bunjang_active
            + self.drift_os_sold_band_active
            + self.drift_metadata_mismatch
        )

    def as_dict(self) -> dict[str, int]:
        return {
            "os_active_skus": self.os_active_skus,
            "bunjang_active": self.bunjang_active,
            "bunjang_dirty": self.bunjang_dirty,
            "band_active": self.band_active,
            "band_sold_30d": self.band_sold_30d,
            "linked_1to1": self.linked_1to1,
            "drift_band_sold_bunjang_active": self.drift_band_sold_bunjang_active,
            "drift_os_sold_band_active": self.drift_os_sold_band_active,
            "drift_metadata_mismatch": self.drift_metadata_mismatch,
            "total_drift": self.total_drift,
            "audit_critical_count": self.audit_critical_count,
            "audit_warning_count": self.audit_warning_count,
        }


class CoreSyncOrchestrator:
    """Bidirectional same-action propagator & 3-core consistency coordinator."""

    def __init__(
        self,
        db: LedgerDatabase,
        *,
        store_profile_id: str = "ninety_nine",
    ) -> None:
        self._db = db
        self._store_profile_id = store_profile_id
        self._skus = SkuRepository(db)
        self._band = BandLedgerRepository(db)

    def propagate_os_sku_to_band(self, sku_id: str) -> int:
        """Propagate OS SKU metadata/SOLD status to all 1:1 linked Band ledger posts."""
        sku = self._skus.get_sku(sku_id)
        if sku is None:
            return 0
        with self._db.read_connection() as conn:
            links = conn.execute(
                """
                SELECT remote_pid
                FROM cross_channel_links
                WHERE sku_id = ?
                  AND LOWER(channel_code) = 'band'
                  AND match_status != 'UNLINKED';
                """,
                (sku_id,),
            ).fetchall()
        if not links:
            return 0

        updated = 0
        sku_brand = str(sku.brand or "").strip()
        sku_cat = str(sku.category or "").strip()
        sku_size = str(sku.size or "").strip()
        sku_gender = getattr(sku.gender_target, "value", str(sku.gender_target or "UNISEX"))
        attrs = sku.attributes if isinstance(sku.attributes, dict) else {}
        sku_season = str(attrs.get("garment_season") or "").strip().upper()
        sku_tier = str(attrs.get("market_tier") or "").strip().upper()

        for row in links:
            band_pid = str(row["remote_pid"] or "").strip()
            if not band_pid:
                continue
            post = self._band.get_post(band_pid)
            if post is None:
                continue

            patch: dict[str, Any] = {}
            if sku_brand and sku_brand != post.brand:
                patch["brand"] = sku_brand
            if sku_cat and sku_cat != "기타" and sku_cat != post.category:
                patch["category"] = sku_cat
            if sku_size and sku_size != "Free" and sku_size != post.size:
                patch["size"] = sku_size
            if sku_gender and sku_gender != "UNISEX" and post.gender_target == "UNISEX":
                patch["gender_target"] = sku_gender
            if sku_season and sku_season != post.garment_season:
                patch["garment_season"] = sku_season
            if sku_tier and sku_tier != post.market_tier:
                patch["market_tier"] = sku_tier
            if sku.state == SkuState.SOLD and post.post_status != "SOLD":
                patch["post_status"] = "SOLD"
                if post.sold_price_krw is None and sku.final_sold_price:
                    patch["sold_price_krw"] = int(sku.final_sold_price)

            if patch:
                try:
                    self._band.update_post_metadata(band_pid, **patch)
                    updated += 1
                except Exception as exc:
                    logger.warning(
                        "Failed to propagate OS SKU %s to Band post %s: %s",
                        sku_id,
                        band_pid,
                        exc,
                    )
        return updated

    def propagate_band_post_to_os(
        self,
        band_pid: str,
        *,
        mark_bunjang_dirty: bool = True,
    ) -> bool:
        """Enrich missing/generic OS SKU metadata from a 1:1 linked Band post."""
        post = self._band.get_post(band_pid)
        if post is None or not post.linked_sku_id:
            return False
        sku = self._skus.get_sku(post.linked_sku_id)
        if sku is None or sku.state == SkuState.SOLD:
            return False

        updates: dict[str, Any] = {}
        post_brand = str(post.brand or "").strip()
        post_cat = str(post.category or "").strip()
        post_size = str(post.size or "").strip()
        post_gender = str(post.gender_target or "").strip().upper()

        if not str(sku.brand or "").strip() and post_brand:
            updates["brand"] = post_brand
        if (not str(sku.category or "").strip() or sku.category == "기타") and (
            post_cat and post_cat != "기타"
        ):
            updates["category"] = post_cat
        if (not str(sku.size or "").strip() or sku.size == "Free") and (
            post_size and post_size != "Free"
        ):
            updates["size"] = post_size
        if sku.gender_target == GenderTarget.UNISEX and post_gender in {
            g.value for g in GenderTarget
        } and post_gender != GenderTarget.UNISEX.value:
            updates["gender_target"] = GenderTarget(post_gender)

        if not updates:
            return False

        attrs = dict(sku.attributes)
        attrs["band_synced_at"] = kst_now_iso()
        if mark_bunjang_dirty:
            attrs["bunjang_sync_dirty"] = True
        updates["attributes"] = attrs

        try:
            self._skus.update_sku(
                sku.sku_id,
                expected_lock_version=sku.lock_version,
                **updates,
            )
        except Exception as exc:
            logger.warning(
                "Failed to propagate Band post %s to OS SKU %s: %s",
                band_pid,
                sku.sku_id,
                exc,
            )
            return False
        return True

    def compute_three_core_consistency(self, *, days: int = 30) -> ThreeCoreConsistencySnapshot:
        """Compute cross-core counts, drift mismatches, and audit alerts."""
        with self._db.read_connection() as conn:
            os_active = int(
                conn.execute(
                    "SELECT COUNT(*) FROM skus "
                    "WHERE state NOT IN ('SOLD', 'LIQUIDATED');"
                ).fetchone()[0]
            )
            bunjang_active = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM channel_listings AS cl
                    JOIN skus AS s ON s.sku_id = cl.sku_id
                    WHERE cl.channel_code = ?
                      AND cl.listing_status = 'ACTIVE'
                      AND s.state NOT IN ('SOLD', 'LIQUIDATED');
                    """,
                    (ChannelCode.BUNJANG.value,),
                ).fetchone()[0]
            )
            bunjang_dirty = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM skus
                    WHERE state NOT IN ('SOLD', 'LIQUIDATED')
                      AND json_extract(attributes_json, '$.bunjang_sync_dirty') = 1;
                    """
                ).fetchone()[0]
            )
            drift_band_sold_bj_active = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT cl.sku_id)
                    FROM cross_channel_links AS cl
                    JOIN band_ledger_posts AS bp ON bp.band_pid = cl.remote_pid
                    JOIN channel_listings AS bj
                      ON bj.sku_id = cl.sku_id
                     AND bj.channel_code = ?
                     AND bj.listing_status = 'ACTIVE'
                    JOIN skus AS s ON s.sku_id = cl.sku_id
                    WHERE LOWER(cl.channel_code) = 'band'
                      AND cl.match_status != 'UNLINKED'
                      AND bp.post_status = 'SOLD'
                      AND COALESCE(json_extract(s.attributes_json, '$.bunjang_hidden'), 0) = 0;
                    """,
                    (ChannelCode.BUNJANG.value,),
                ).fetchone()[0]
            )
            drift_os_sold_band_active = int(
                conn.execute(
                    """
                    SELECT COUNT(DISTINCT cl.remote_pid)
                    FROM cross_channel_links AS cl
                    JOIN skus AS s ON s.sku_id = cl.sku_id
                    JOIN band_ledger_posts AS bp ON bp.band_pid = cl.remote_pid
                    WHERE LOWER(cl.channel_code) = 'band'
                      AND cl.match_status != 'UNLINKED'
                      AND s.state = 'SOLD'
                      AND bp.post_status != 'SOLD';
                    """
                ).fetchone()[0]
            )
            drift_meta = int(
                conn.execute(
                    """
                    SELECT COUNT(*)
                    FROM cross_channel_links AS cl
                    JOIN skus AS s ON s.sku_id = cl.sku_id
                    JOIN band_ledger_posts AS bp ON bp.band_pid = cl.remote_pid
                    WHERE LOWER(cl.channel_code) = 'band'
                      AND cl.match_status != 'UNLINKED'
                      AND s.state NOT IN ('SOLD', 'LIQUIDATED')
                      AND (
                        (TRIM(s.brand) != '' AND TRIM(bp.brand) != TRIM(s.brand))
                        OR (TRIM(s.category) NOT IN ('', '기타')
                            AND TRIM(bp.category) != TRIM(s.category))
                      );
                    """
                ).fetchone()[0]
            )

        band_summary = self._band.summarize(days=days)
        audit = audit_active_inventory(
            self._db, store_profile_id=self._store_profile_id
        )
        return ThreeCoreConsistencySnapshot(
            os_active_skus=os_active,
            bunjang_active=bunjang_active,
            bunjang_dirty=bunjang_dirty,
            band_active=int(band_summary["active"]),
            band_sold_30d=int(band_summary["sold"]),
            linked_1to1=int(band_summary["linked"]),
            drift_band_sold_bunjang_active=drift_band_sold_bj_active,
            drift_os_sold_band_active=drift_os_sold_band_active,
            drift_metadata_mismatch=drift_meta,
            audit_critical_count=audit.critical_count,
            audit_warning_count=audit.warning_count,
        )

    def run_three_core_reconcile(self, *, days: int = 30) -> dict[str, Any]:
        """Run one-click 3-core local sync, 1:1 cross-linking, and bidirectional parity."""
        backfilled = self._band.backfill_from_band_market_posts(days=max(days, 90))
        # Propagate existing explicit Band metadata to OS before generic inference pass.
        pre_band_to_os = 0
        with self._db.read_connection() as conn:
            pre_pairs = conn.execute(
                """
                SELECT remote_pid
                FROM cross_channel_links
                WHERE LOWER(channel_code) = 'band'
                  AND match_status != 'UNLINKED';
                """
            ).fetchall()
        sync_errors = 0
        for pair in pre_pairs:
            band_pid = str(pair["remote_pid"] or "").strip()
            if not band_pid:
                continue
            try:
                if self.propagate_band_post_to_os(band_pid, mark_bunjang_dirty=True):
                    pre_band_to_os += 1
            except Exception as exc:
                sync_errors += 1
                logger.warning("Pre-reconcile Band->OS failed for %s: %s", band_pid, exc)
        repaired_band = self._band.repair_all_metadata(days=max(days, 90))
        link_result = ChannelCrossLinker(self._db).reconcile_band_to_skus(days=days)

        os_to_band_synced = 0
        band_to_os_synced = pre_band_to_os
        with self._db.read_connection() as conn:
            linked_pairs = conn.execute(
                """
                SELECT sku_id, remote_pid
                FROM cross_channel_links
                WHERE LOWER(channel_code) = 'band'
                  AND match_status != 'UNLINKED';
                """
            ).fetchall()

        for pair in linked_pairs:
            sku_id = str(pair["sku_id"] or "").strip()
            band_pid = str(pair["remote_pid"] or "").strip()
            if band_pid:
                try:
                    if self.propagate_band_post_to_os(band_pid, mark_bunjang_dirty=True):
                        band_to_os_synced += 1
                except Exception as exc:
                    sync_errors += 1
                    logger.warning("Reconcile Band->OS failed for %s: %s", band_pid, exc)
            if sku_id:
                try:
                    os_to_band_synced += self.propagate_os_sku_to_band(sku_id)
                except Exception as exc:
                    sync_errors += 1
                    logger.warning("Reconcile OS->Band failed for %s: %s", sku_id, exc)

        band_sold_synced = self.reconcile_band_sold_to_os(grace_days=7)
        snapshot = self.compute_three_core_consistency(days=days)
        return {
            "backfilled_band_posts": backfilled,
            "repaired_band_metadata": repaired_band,
            "linked_1to1": int(link_result.get("linked_1to1", 0)),
            "band_only": int(link_result.get("band_only", 0)),
            "os_to_band_synced": os_to_band_synced,
            "band_to_os_synced": band_to_os_synced,
            "band_sold_synced_to_os": band_sold_synced,
            "sync_errors": sync_errors,
            "consistency": snapshot.as_dict(),
        }

    def reconcile_band_sold_to_os(self, *, grace_days: int = 7) -> int:
        """Propagate sold Band posts to linked OS SKUs as SOLD with 7-day Bunjang grace."""
        from datetime import datetime, timedelta

        from nnos.domain.entities import kst_now
        from nnos.domain.enums import ChannelCode, SkuState
        from nnos.ledger.sku_repo import SkuRepository

        now = kst_now()
        now_iso = now.isoformat(timespec="seconds")
        sku_repo = SkuRepository(self._db)
        with self._db.read_connection() as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT
                    x.sku_id,
                    bp.band_pid,
                    bp.account_id,
                    bp.post_url,
                    bp.posted_at,
                    COALESCE(bp.sold_price_krw, bp.list_price_krw, 0) AS sold_price
                FROM cross_channel_links AS x
                JOIN band_ledger_posts AS bp ON bp.band_pid = x.remote_pid
                JOIN skus AS s ON s.sku_id = x.sku_id
                WHERE LOWER(x.channel_code) = 'band'
                  AND x.match_status != 'UNLINKED'
                  AND UPPER(COALESCE(bp.post_status, '')) = 'SOLD'
                  AND s.state NOT IN ('SOLD', 'LIQUIDATED');
                """
            ).fetchall()

        updated = 0
        for row in rows:
            sku_id = str(row["sku_id"] or "").strip()
            sku = sku_repo.get_sku(sku_id)
            if sku is None or sku.state in {SkuState.SOLD, SkuState.LIQUIDATED}:
                continue
            sold_at_raw = str(row["posted_at"] or "").strip() or now_iso
            try:
                base_dt = datetime.fromisoformat(sold_at_raw)
                if base_dt.tzinfo is None:
                    base_dt = base_dt.replace(tzinfo=now.tzinfo)
            except ValueError:
                base_dt = now
            eligible_iso = (base_dt + timedelta(days=max(1, int(grace_days)))).isoformat(
                timespec="seconds"
            )
            sold_price = int(row["sold_price"] or 0) or int(
                sku.band_list_price_krw or sku.base_list_price_krw or 0
            )
            attrs = dict(sku.attributes)
            attrs["band_sold_at"] = sold_at_raw
            attrs["bunjang_delete_eligible_at"] = eligible_iso
            attrs["bunjang_hidden"] = True
            with self._db.write_transaction():
                sku_repo.update_sku(
                    sku.sku_id,
                    expected_lock_version=sku.lock_version,
                    state=SkuState.SOLD,
                    sold_channel=ChannelCode.BAND,
                    sold_account_id=str(row["account_id"] or "default"),
                    sold_reference_url=str(row["post_url"] or "") or None,
                    final_sold_price=sold_price,
                    sold_at=sold_at_raw,
                    attributes=attrs,
                )
            try:
                from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository

                SaleOutcomeRepository(self._db).upsert_sale_outcome(
                    sku_id=sku.sku_id,
                    channel_code=ChannelCode.BAND.value,
                    initial_list_price_krw=int(sku.base_list_price_krw or sold_price or 0),
                    final_sold_price_krw=int(sold_price or 0),
                    sold_at=sold_at_raw,
                    source="MANUAL_CONFIRM",
                    brand=sku.brand or "",
                    category=sku.category or "",
                    size=sku.size or "",
                    gender_target=sku.gender_target.value if sku.gender_target else "",
                )
            except Exception:
                pass
            updated += 1
        return updated

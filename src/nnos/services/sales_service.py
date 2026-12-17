from __future__ import annotations

import logging
from pathlib import Path

# Methods are composed onto NnosRuntime; cross-mixin attribute references are
# intentionally checked by the concrete composition and covered by runtime tests.
# mypy: disable-error-code=attr-defined
from . import (
    _MANUAL_SALE_CHANNEL_MAP,
    Any,
    Callable,
    ChannelListing,
    MediaVaultMaintenance,
    RuntimeServiceMixin,
    SaleOutcome,
    SaleOutcomeRepository,
    Sku,
    SkuRepository,
    SkuState,
    SoldSignal,
    SoldTransitionCommand,
    _sale_days_to_sell,
    _sale_initial_list_price,
    _sale_int,
    _sale_metadata_for_sku,
    _snapshot_bunjang_sale_outcome,
    json,
    kst_now_iso,
    safe_delete_managed_files,
)

logger = logging.getLogger(__name__)


class SalesServiceMixin(RuntimeServiceMixin):
    def cleanup_sold_media_vault(
        self, retention_days: int = 7
    ) -> dict[str, int]:
        self._managed_media_roots()
        return MediaVaultMaintenance(self.db, self.storage).cleanup_sold_media_vault(
            retention_days
        )

    def _record_bunjang_sale_outcome(
        self,
        *,
        signal: SoldSignal,
        listing: ChannelListing,
        sku: Sku,
    ) -> SaleOutcome | None:
        """Snapshot one Bunjang sale for local self-learning; never fail the sync."""
        return _snapshot_bunjang_sale_outcome(self.db, signal, sku, listing)

    def record_manual_sale_outcome(
        self,
        sku_id: str,
        final_sold_price_krw: int,
        channel_code: str,
        notes: str = "",
    ) -> SaleOutcome:
        """Record an optional external/negotiated sale, or correct an existing one."""
        if (
            isinstance(final_sold_price_krw, bool)
            or not isinstance(final_sold_price_krw, int)
            or final_sold_price_krw <= 0
        ):
            raise ValueError("final_sold_price_krw must be a positive integer")
        normalized_channel = channel_code.strip().upper()
        if normalized_channel not in _MANUAL_SALE_CHANNEL_MAP:
            raise ValueError(f"Unsupported sale channel: {channel_code}")
        repository = SkuRepository(self.db)
        outcomes = SaleOutcomeRepository(self.db)
        sku = repository.get_sku(sku_id)
        if sku is None:
            raise ValueError(f"SKU not found: {sku_id}")
        if sku.state == SkuState.LIQUIDATED:
            raise ValueError("폐기된 상품은 판매 확정할 수 없습니다.")
        existing = outcomes.get_for_sku(sku_id)
        initial_price = (
            existing.initial_list_price_krw
            if existing is not None
            else _sale_initial_list_price(sku)
        )
        if initial_price <= 0:
            initial_price = final_sold_price_krw
        sold_at = (
            existing.sold_at
            if existing is not None
            else sku.sold_at or kst_now_iso()
        )
        attributes = sku.attributes
        days_to_sell = (
            existing.days_to_sell
            if existing is not None and existing.days_to_sell is not None
            else _sale_days_to_sell(
                attributes.get("bunjang_registered_at") or sku.first_listed_at,
                sold_at,
            )
        )
        metadata = _sale_metadata_for_sku(sku)
        with self.db.write_transaction():
            if sku.state == SkuState.SOLD:
                corrected = self.unit_of_work.correct_sold_price(
                    sku_id,
                    final_sold_price_krw,
                    actor="manual_sale_outcome",
                )
                if existing is None:
                    sold_at = corrected.sold_at or sold_at
            else:
                # Manual confirmations can arrive before a listing exists. Walk
                # the canonical lifecycle with audited UoW transitions instead
                # of trying an illegal direct transition to SOLD.
                current = repository.get_sku(sku_id)
                if current is None:
                    raise ValueError(f"SKU not found: {sku_id}")
                next_state = {
                    SkuState.SOURCED: SkuState.PHOTOGRAPHED,
                    SkuState.PHOTOGRAPHED: SkuState.ANALYZED,
                    SkuState.ANALYZED: SkuState.LISTED,
                }
                while current.state not in {SkuState.LISTED, SkuState.ROTATING}:
                    destination = next_state.get(current.state)
                    if destination is None:
                        raise ValueError(
                            f"{current.state.value} 상태의 상품은 판매 확정할 수 없습니다."
                        )
                    current = self.unit_of_work.transition_sku_state(
                        sku_id,
                        destination,
                        event_type="MANUAL_SALE_PREPARATION",
                        actor="manual_sale_outcome",
                    )
                locked = self.unit_of_work.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=sku_id,
                        sold_channel=_MANUAL_SALE_CHANNEL_MAP[normalized_channel],
                        final_sold_price=final_sold_price_krw,
                        actor="manual_sale_outcome",
                        sold_account_id="default",
                        price_source="MANUAL_CONFIRM",
                        sold_at=sold_at,
                    )
                )
                sold_at = locked.sku.sold_at or sold_at
            return outcomes.upsert_sale_outcome(
                sku_id=sku_id,
                channel_code=normalized_channel,
                initial_list_price_krw=initial_price,
                final_sold_price_krw=final_sold_price_krw,
                sold_at=sold_at,
                source="MANUAL_CONFIRM",
                days_to_sell=days_to_sell,
                views_at_sale=_sale_int(attributes.get("bunjang_views")),
                likes_at_sale=_sale_int(attributes.get("bunjang_likes")),
                notes=notes,
                brand=metadata["brand"],
                category=metadata["category"],
                size=metadata["size"],
                gender_target=metadata["gender_target"],
                market_tier=metadata["market_tier"],
                visual_condition_grade=metadata["visual_condition_grade"],
                garment_season=metadata["garment_season"],
            )

    def reset_inventory_ledger(self) -> dict[str, int]:
        """Clear inventory, listing, shipping, exception, and checkpoint rows.

        Credential files, browser profiles, external source media, AI cache, and
        weekly API usage records are intentionally outside the reset scope.
        """
        roots = self._managed_media_roots()
        managed_files = tuple(
            path
            for root in roots
            if root.is_dir()
            for path in root.rglob("*")
            if path.is_file()
        )
        db_path = Path(self.db.db_path)
        if db_path.is_file():
            import sqlite3

            stamp = kst_now_iso()[:19].replace("-", "").replace(":", "").replace("T", "_")
            backup_path = db_path.with_name(f"nnos.pre_reset_{stamp}.sqlite3")
            try:
                with sqlite3.connect(str(db_path)) as src, sqlite3.connect(
                    str(backup_path)
                ) as dst:
                    src.backup(dst)
                    check = dst.execute("PRAGMA quick_check;").fetchone()
                    if not check or str(check[0]).lower() != "ok":
                        logger.warning("Pre-reset backup quick_check warning: %s", check)
            except Exception:
                logger.warning(
                    "WAL-safe pre-reset ledger backup failed for %s", db_path, exc_info=True
                )

        deleted: dict[str, int] = {}
        with self.db.write_transaction() as conn:
            existing_tables = {
                str(row["name"])
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table';"
                ).fetchall()
            }
            rotation_tables = sorted(
                name for name in existing_tables if name.startswith("band_rotation")
            )
            if "band_market_posts" in existing_tables:
                cols = {
                    str(c["name"])
                    for c in conn.execute("PRAGMA table_info(band_market_posts);").fetchall()
                }
                if "sku_id" in cols:
                    conn.execute("UPDATE band_market_posts SET sku_id = NULL;")
            table_order = [
                "outbox_jobs",
                *rotation_tables,
                "cross_channel_links",
                "sale_outcomes",
                "optimization_proposals",
                "channel_listings",
                "sku_media",
                "sku_embeddings",
                "sku_events",
                "grouping_boundary_history",
                "skus",
                "band_ledger_posts",
                "scheduler_checkpoints",
            ]
            # The immutable-event trigger permits event deletion only for draft and
            # liquidated states. Move rows to an allowed transient state inside this
            # transaction; no intermediate state is ever visible to readers.
            conn.execute("UPDATE skus SET state = 'ANALYZED';")
            for table in dict.fromkeys(table_order):
                if table not in existing_tables:
                    continue
                quoted_table = '"' + table.replace('"', '""') + '"'
                cursor = conn.execute(f"DELETE FROM {quoted_table};")
                deleted[table] = cursor.rowcount
            if "band_market_posts" in existing_tables:
                cursor = conn.execute(
                    "DELETE FROM band_market_posts WHERE is_own_post = 1;"
                )
                deleted["band_market_posts_own"] = cursor.rowcount
            self.db.after_commit(
                lambda: safe_delete_managed_files(
                    managed_files, roots, db=self.db
                )
            )
        return deleted

    def cleanup_orphan_vault_files(self) -> int:
        self._managed_media_roots()
        return MediaVaultMaintenance(self.db, self.storage).cleanup_orphan_vault_files()

    def adjust_bunjang_prices(
        self,
        sku_ids: list[str],
        *,
        amount_krw: int | None = None,
        percent: float | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        """Apply a validated local batch price change and mark it for sync."""
        if (amount_krw is None) == (percent is None):
            raise ValueError("금액 또는 비율 조정 중 하나만 지정해야 합니다.")
        if amount_krw is not None and (
            isinstance(amount_krw, bool) or not isinstance(amount_krw, int)
        ):
            raise TypeError("가격 조정 금액은 정수 KRW여야 합니다.")
        if percent is not None and not (-90.0 <= float(percent) <= 500.0):
            raise ValueError("가격 조정 비율은 -90%~500% 범위여야 합니다.")
        selected = list(dict.fromkeys(str(sku_id) for sku_id in sku_ids if str(sku_id)))
        if not selected:
            return {"changed_count": 0, "failed_count": 0, "skipped_count": 0, "failed": []}
        changed: list[str] = []
        skipped: list[str] = []
        failed: list[dict[str, str]] = []
        placeholders = ",".join("?" for _ in selected)
        completed = 0

        def report(sku_id: str) -> None:
            nonlocal completed
            completed += 1
            if progress_callback is not None:
                progress_callback(completed, len(selected), sku_id)

        with self.db.write_transaction() as conn:
            rows = conn.execute(
                f"SELECT sku_id, lock_version, base_list_price_krw, attributes_json "
                f"FROM skus WHERE sku_id IN ({placeholders});",
                selected,
            ).fetchall()
            by_id = {str(row["sku_id"]): row for row in rows}
            for sku_id in selected:
                row = by_id.get(sku_id)
                if row is None:
                    skipped.append(sku_id)
                    report(sku_id)
                    continue
                current_price = int(row["base_list_price_krw"])
                if amount_krw is not None:
                    requested = current_price + amount_krw
                else:
                    if percent is None:
                        raise ValueError("가격 조정 비율이 지정되지 않았습니다.")
                    requested = round(current_price * (1.0 + float(percent) / 100.0))
                target = max(
                    15_000,
                    min(100_000_000, int((requested + 500) // 1_000) * 1_000),
                )
                if target == current_price:
                    skipped.append(sku_id)
                    report(sku_id)
                    continue
                try:
                    raw_attributes = json.loads(str(row["attributes_json"] or "{}"))
                except (TypeError, ValueError):
                    raw_attributes = {}
                attributes = raw_attributes if isinstance(raw_attributes, dict) else {}
                raw_dirty_fields = attributes.get("bunjang_dirty_fields", [])
                dirty_fields = (
                    [str(value) for value in raw_dirty_fields]
                    if isinstance(raw_dirty_fields, list)
                    else []
                )
                attributes["bunjang_sync_dirty"] = True
                attributes["bunjang_dirty_fields"] = list(
                    dict.fromkeys([*dirty_fields, "price"])
                )
                cursor = conn.execute(
                    """
                    UPDATE skus
                    SET base_list_price_krw = ?, band_list_price_krw = ?,
                        attributes_json = ?, lock_version = lock_version + 1, updated_at = ?
                    WHERE sku_id = ?
                      AND lock_version = ?
                      AND state NOT IN ('SOLD', 'LIQUIDATED');
                    """,
                    (
                        target,
                        target,
                        json.dumps(attributes, ensure_ascii=False, sort_keys=True),
                        kst_now_iso(),
                        sku_id,
                        int(row["lock_version"]),
                    ),
                )
                if cursor.rowcount != 1:
                    failed.append(
                        {"sku_id": sku_id, "error": "동시 수정으로 가격을 저장하지 못했습니다."}
                    )
                    report(sku_id)
                    continue
                conn.execute(
                    """
                    UPDATE channel_listings SET listed_price_krw = ?, updated_at = ?
                    WHERE sku_id = ? AND channel_code = 'bunjang'
                      AND listing_status NOT IN ('SOLD_HERE', 'DELISTED');
                    """,
                    (target, kst_now_iso(), sku_id),
                )
                changed.append(sku_id)
                report(sku_id)
        return {
            "changed_count": len(changed),
            "failed_count": len(failed),
            "skipped_count": len(skipped),
            "changed_sku_ids": changed,
            "failed": failed,
            "skipped_sku_ids": skipped,
        }


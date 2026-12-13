"""OS Core whole-inventory audit and safe price remediation service (PR-33.2)."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from nnos.domain.entities import kst_now_iso
from nnos.domain.enums import SkuState
from nnos.domain.inventory_auditor import (
    AuditSkuInput,
    InventoryAuditReport,
    audit_inventory_skus,
    extract_ai_recommended_price,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository

_ACTIVE_AUDIT_STATES: tuple[str, ...] = (
    SkuState.SOURCED.value,
    SkuState.PHOTOGRAPHED.value,
    SkuState.ANALYZED.value,
    SkuState.READY.value,
    SkuState.LISTED.value,
)


def audit_active_inventory(
    db: LedgerDatabase,
    *,
    store_profile_id: str = "ninety_nine",
) -> InventoryAuditReport:
    """Scan all active SKUs in one WAL read transaction and return an audit report."""
    placeholders = ", ".join("?" for _ in _ACTIVE_AUDIT_STATES)
    with db.read_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT
                s.sku_id,
                s.sku_code,
                s.title,
                s.brand,
                s.category,
                s.size,
                s.gender_target,
                s.base_list_price_krw,
                s.description,
                s.attributes_json,
                COALESCE(m.media_count, 0) AS media_count,
                COALESCE(bl.remote_listing_id, '') AS bunjang_pid
            FROM skus AS s
            LEFT JOIN (
                SELECT sku_id, COUNT(*) AS media_count
                FROM sku_media
                GROUP BY sku_id
            ) AS m ON m.sku_id = s.sku_id
            LEFT JOIN (
                SELECT sku_id, MAX(remote_listing_id) AS remote_listing_id
                FROM channel_listings
                WHERE channel_code = 'BUNJANG'
                  AND listing_status IN ('ACTIVE', 'PAUSED', 'PENDING_PUBLISH')
                GROUP BY sku_id
            ) AS bl ON bl.sku_id = s.sku_id
            WHERE s.state IN ({placeholders})
            ORDER BY s.updated_at DESC;
            """,
            _ACTIVE_AUDIT_STATES,
        ).fetchall()

    inputs: list[AuditSkuInput] = []
    for row in rows:
        try:
            attrs: Mapping[str, Any] = json.loads(str(row["attributes_json"] or "{}"))
            if not isinstance(attrs, Mapping):
                attrs = {}
        except Exception:
            attrs = {}
        inputs.append(
            AuditSkuInput(
                sku_id=str(row["sku_id"]),
                sku_code=str(row["sku_code"] or ""),
                title=str(row["title"] or ""),
                brand=str(row["brand"] or ""),
                category=str(row["category"] or ""),
                size=str(row["size"] or ""),
                gender_target=str(row["gender_target"] or ""),
                base_list_price_krw=int(row["base_list_price_krw"] or 0),
                description=str(row["description"] or ""),
                market_tier=str(attrs.get("market_tier") or "MAINSTREAM"),
                ai_recommended_price_krw=extract_ai_recommended_price(attrs),
                media_count=int(row["media_count"] or 0),
                bunjang_pid=str(row["bunjang_pid"] or ""),
                bunjang_hidden=bool(attrs.get("bunjang_hidden")),
                has_cashflow_backup=isinstance(attrs.get("cashflow_backup"), Mapping),
            )
        )
    return audit_inventory_skus(inputs, store_profile_id=store_profile_id)


def apply_suggested_audit_prices(
    db: LedgerDatabase,
    price_map: Mapping[str, int],
    *,
    mark_bunjang_dirty: bool = True,
) -> dict[str, int]:
    """Safely apply audited suggested prices (100 KRW step) and flag Bunjang dirty."""
    skus = SkuRepository(db)
    updated = 0
    skipped = 0
    now_iso = kst_now_iso()
    for sku_id, target_price in price_map.items():
        if (
            isinstance(target_price, bool)
            or not isinstance(target_price, int)
            or target_price < 1_000
            or target_price % 100 != 0
        ):
            skipped += 1
            continue
        sku = skus.get_sku(sku_id)
        if sku is None or sku.state == SkuState.SOLD:
            skipped += 1
            continue
        if sku.base_list_price_krw == target_price:
            skipped += 1
            continue
        attrs = dict(sku.attributes)
        attrs["audit_previous_price_krw"] = sku.base_list_price_krw
        attrs["audit_price_updated_at"] = now_iso
        if mark_bunjang_dirty:
            attrs["bunjang_sync_dirty"] = True
        skus.update_sku(
            sku.sku_id,
            expected_lock_version=sku.lock_version,
            base_list_price_krw=target_price,
            attributes=attrs,
        )
        updated += 1
    if updated > 0:
        from nnos.services.core_sync_orchestrator import CoreSyncOrchestrator

        orchestrator = CoreSyncOrchestrator(db)
        for sku_id in price_map:
            try:
                orchestrator.propagate_os_sku_to_band(sku_id)
            except Exception:
                continue
    return {"updated": updated, "skipped": skipped}


def collect_suggested_price_map(
    report: InventoryAuditReport,
    sku_ids: Sequence[str],
) -> dict[str, int]:
    """Build {sku_id: suggested_price_krw} from an audit report for selected SKUs."""
    selected = set(sku_ids)
    result: dict[str, int] = {}
    for finding in report.findings:
        if finding.sku_id not in selected:
            continue
        if finding.suggested_price_krw is None:
            continue
        # First finding wins because findings are sorted CRITICAL -> WARNING.
        if finding.sku_id not in result:
            result[finding.sku_id] = finding.suggested_price_krw
    return result

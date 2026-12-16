"""Regression tests for Patch 26 MissionControlReadRepository single-pass KPI & exceptions."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.mission_control_repo import MissionControlReadRepository

KST = timezone(timedelta(hours=9))


def _seed_sku(
    conn,
    *,
    sku_id: str,
    sku_code: str,
    state: str,
    price: int,
    attrs: dict,
    now_iso: str,
) -> None:
    is_sold = state == "SOLD"
    conn.execute(
        """
        INSERT INTO skus (
            sku_id, sku_code, content_uid, title, brand, category, state,
            base_list_price_krw, sourcing_cost_krw, final_sold_price, sold_channel,
            attributes_json, sourced_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
        """,
        (
            sku_id,
            sku_code,
            f"uid-{sku_id}",
            f"Test {sku_code}",
            "NIKE",
            "OUTER",
            state,
            price,
            5000,
            price if is_sold else None,
            "bunjang" if is_sold else None,
            json.dumps(attrs),
            now_iso,
            now_iso,
        ),
    )


def test_mission_control_single_pass_kpis_and_exceptions(tmp_path: Path) -> None:
    db_path = tmp_path / "mc_test.sqlite3"
    db = LedgerDatabase(db_path)
    now = datetime(2026, 12, 17, 6, 45, 0, tzinfo=KST)
    now_iso = now.isoformat(timespec="seconds")

    with db.write_transaction() as conn:
        _seed_sku(
            conn,
            sku_id="sku-active",
            sku_code="NN-001",
            state="LISTED",
            price=35000,
            attrs={"bunjang_hidden": 0, "garment_season": "WINTER"},
            now_iso=now_iso,
        )
        _seed_sku(
            conn,
            sku_id="sku-hidden",
            sku_code="NN-002",
            state="LISTED",
            price=42000,
            attrs={"bunjang_hidden": 1, "bunjang_sync_dirty": 1, "garment_season": "SUMMER"},
            now_iso=now_iso,
        )
        _seed_sku(
            conn,
            sku_id="sku-unlisted",
            sku_code="NN-003",
            state="ANALYZED",
            price=20000,
            attrs={},
            now_iso=now_iso,
        )
        _seed_sku(
            conn,
            sku_id="sku-sold",
            sku_code="NN-004",
            state="SOLD",
            price=50000,
            attrs={},
            now_iso=now_iso,
        )
        conn.execute(
            """
            INSERT INTO channel_listings (
                listing_id, sku_id, channel_code, account_id, remote_listing_id,
                listing_status, listed_price_krw, last_synced_at, error_detail,
                channel_payload_json, updated_at
            ) VALUES
                ('lst-1', 'sku-active', 'bunjang', 'default', '1001',
                 'ACTIVE', 35000, ?, '', '{}', ?),
                ('lst-2', 'sku-hidden', 'bunjang', 'default', '1002',
                 'DELISTED', 42000, ?, '', '{}', ?),
                ('lst-3', 'sku-sold', 'bunjang', 'default', '1003',
                 'SOLD_HERE', 50000, ?, 'sync_warn', '{}', ?),
                ('lst-err', 'sku-active', 'band', 'default', '',
                 'RECONCILE_REQUIRED', 35000, NULL, 'err', '{}', ?);
            """,
            (now_iso, now_iso, now_iso, now_iso, now_iso, now_iso, now_iso),
        )

    repo = MissionControlReadRepository(db)
    data = repo.read_ledger_data(now)
    exc_only = repo.read_exceptions_only()
    db.close()

    assert data.business.inventory_count == 3
    assert data.business.visible_count == 1
    assert data.business.hidden_count == 1
    assert data.business.synced_count == 1
    assert data.business.dirty_count == 2
    assert data.business.unlisted_count == 1
    assert data.business.platform_count == 2
    assert data.business.platform_selling_count == 1
    assert data.business.platform_hidden_count == 1
    assert data.business.platform_dirty_count == 1
    assert data.business.platform_sold_count == 1
    assert data.business.peak_count == 1
    assert data.business.off_season_count == 1
    assert data.business.shoulder_count == 1
    assert exc_only == data.exceptions
    assert len(exc_only) == 1

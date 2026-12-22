"""Integration tests for Phase 3 AI CFO P&L, 4-sheet tax XLSX, and executive briefings."""

from __future__ import annotations

import io
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient
from openpyxl import load_workbook

from nnos.ledger.connection import LedgerDatabase
from nnos.services.executive_briefing import is_quiet_hours_kst, should_deliver_push
from nnos.v3_server.app import create_app
from nnos.v3_server.config import ServerSettings, StoreConfig

KST = timezone(timedelta(hours=9))


def _seed_store_settings(tmp_path: Path) -> ServerSettings:
    nn_dir = tmp_path / "nn"
    dm_dir = tmp_path / "dm"
    for d in (nn_dir, dm_dir):
        db_file = d / "ledger" / "nnos.sqlite3"
        db_file.parent.mkdir(parents=True, exist_ok=True)
        LedgerDatabase(db_file).migrate()

    nn_db = nn_dir / "ledger" / "nnos.sqlite3"
    with sqlite3.connect(nn_db) as conn:
        # 2 sold items in 2026-12 + 2 stale active items (> 30 days)
        conn.execute(
            """
            INSERT INTO skus (
                sku_id, sku_code, content_uid, state, lock_version,
                title, brand, size, category, gender_target,
                base_list_price_krw, band_list_price_krw, sourcing_cost_krw,
                final_sold_price, sold_channel, sold_at, sourced_at, updated_at
            ) VALUES
                ('sku_s1', 'S-001', 'u1', 'SOLD', 1, '폴로 셔츠', 'Polo', 'L', '셔츠', 'MEN',
                 33000, 0, 2000, 33000, 'bunjang', '2026-12-10T12:00:00+09:00',
                 '2026-12-01T10:00:00+09:00', '2026-12-10T12:00:00+09:00'),
                ('sku_s2', 'S-002', 'u2', 'SOLD', 1, '칼하트 자켓', 'Carhartt', 'XL', '자켓', 'MEN',
                 55000, 0, 5500, 55000, 'storefront', '2026-12-12T15:00:00+09:00',
                 '2026-12-05T10:00:00+09:00', '2026-12-12T15:00:00+09:00'),
                ('sku_a1', 'A-001', 'u3', 'LISTED', 1, '체류 코트 1', 'Other', 'L', '코트', 'MEN',
                 45000, 0, 7000, NULL, NULL, NULL,
                 '2026-10-01T10:00:00+09:00', '2026-10-01T10:00:00+09:00'),
                ('sku_a2', 'A-002', 'u4', 'LISTED', 1, '체류 코트 2', 'Other', 'M', '코트', 'WOMEN',
                 40000, 0, 6000, NULL, NULL, NULL,
                 '2026-10-05T10:00:00+09:00', '2026-10-05T10:00:00+09:00');
            """
        )
        conn.commit()

    return ServerSettings(
        host="127.0.0.1",
        port=8799,
        env="test",
        auth_token="phase3-admin-secret",
        attach_daemon=False,
        dry_run=True,
        state_dir=tmp_path / "state",
        stores={
            "ninety_nine": StoreConfig("ninety_nine", "Ninety-Nine", nn_dir),
            "damine": StoreConfig("damine", "Damine", dm_dir),
        },
    )


def test_cfo_pnl_tax_export_and_briefing_routes(tmp_path: Path) -> None:
    app = create_app(_seed_store_settings(tmp_path))
    headers = {"Authorization": "Bearer phase3-admin-secret"}
    with TestClient(app) as client:
        r_pnl = client.get(
            "/api/v3/executive/cfo/pnl",
            params={
                "store_id": "ninety_nine",
                "month": "2026-12",
                "monthly_fixed_cost_krw": 50_000,
                "monthly_target_revenue_krw": 200_000,
            },
            headers=headers,
        )
        assert r_pnl.status_code == 200
        pnl = r_pnl.json()["pnl"]
        assert pnl["sold_count"] == 2
        assert pnl["gross_revenue_krw"] == 88_000
        assert pnl["sourcing_cost_krw"] == 7_500
        assert pnl["bep_progress_pct"] > 100.0
        assert pnl["cashflow_acceleration_triggered"] is True

        r_xlsx = client.get(
            "/api/v3/executive/cfo/tax-export",
            params={"store_id": "ninety_nine", "month": "2026-12", "tax_regime": "general"},
            headers=headers,
        )
        assert r_xlsx.status_code == 200
        wb = load_workbook(io.BytesIO(r_xlsx.content))
        assert wb.sheetnames == [
            "채널별_월간매출집계",
            "판매건별_상세원장",
            "취소_환불_역분개내역",
            "사입_매입배치내역",
        ]
        # Verify sheet 2 has header + 2 sold rows
        assert wb["판매건별_상세원장"].max_row == 3

        r_brief = client.get(
            "/api/v3/executive/briefing/morning",
            params={"store_id": "ninety_nine", "month": "2026-12"},
            headers=headers,
        )
        assert r_brief.status_code == 200
        brief = r_brief.json()["briefing"]
        assert brief["slot"] == "morning"
        assert "08:30" in brief["headline"]
        assert brief["bunjang_up"]["free_remaining_today"] == 5


def test_quiet_hours_and_p0_critical_override() -> None:
    night = datetime(2026, 12, 22, 23, 15, tzinfo=KST)
    morning = datetime(2026, 12, 22, 8, 30, tzinfo=KST)
    assert is_quiet_hours_kst(night) is True
    assert is_quiet_hours_kst(morning) is False
    assert should_deliver_push(severity="INFO", now=night) is False
    assert should_deliver_push(severity="P0", now=night) is True
    assert should_deliver_push(severity="INFO", now=morning) is True

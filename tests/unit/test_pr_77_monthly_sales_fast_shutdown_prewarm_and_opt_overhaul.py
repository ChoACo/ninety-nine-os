"""PR-77 unit tests: monthly sales, clockwork result verification, fast shutdown, opt overhaul."""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST, kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.viewmodels.dashboard_telemetry import (
    read_ops_health_summary,
    read_other_channel_month_sales,
    read_platform_status_snapshots,
)
from nnos.intelligence.optimization_advisor import OptimizationAdvisor
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine, ClockworkGear

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr77.sqlite3")
    db.migrate()
    return db


def test_monthly_sales_excludes_previous_month_and_counts_karrot(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    now = datetime(2026, 12, 15, 14, 0, 0, tzinfo=KST)

    with db.write_transaction() as conn:
        sku_dec = sku_repo.create_sku(
            sku_code="NN-DEC",
            content_uid="uid-dec",
            title="12월 번장 판매",
            base_list_price_krw=50_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=50_000,
        )
        sku_nov = sku_repo.create_sku(
            sku_code="NN-NOV",
            content_uid="uid-nov",
            title="11월 번장 판매",
            base_list_price_krw=40_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=40_000,
        )
        sku_karrot = sku_repo.create_sku(
            sku_code="NN-KAR-DEC",
            content_uid="uid-kar-dec",
            title="12월 당근 판매",
            base_list_price_krw=65_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.KARROT,
            final_sold_price=65_000,
        )
        for oid, sid, ch, price, sold_at in (
            ("out-1", sku_dec.sku_id, "BUNJANG", 50_000, "2026-12-10T12:00:00+09:00"),
            ("out-2", sku_nov.sku_id, "BUNJANG", 40_000, "2026-11-25T12:00:00+09:00"),
            ("out-3", sku_karrot.sku_id, "KARROT", 65_000, "2026-12-15T10:00:00+09:00"),
        ):
            conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code,
                initial_list_price_krw, final_sold_price_krw, sold_at, source
            ) VALUES (?, ?, ?, ?, ?, ?, ?);
            """,
            (oid, sid, ch, price, price, sold_at, "MANUAL_CONFIRM"),
            )

    with db.read_connection() as conn:
        bj, _bd = read_platform_status_snapshots(conn, now)
        other_cnt, other_rev = read_other_channel_month_sales(conn, "2026-12-15")
        health = read_ops_health_summary(conn, "2026-12-15")

    assert bj.sold_30d_count == 1
    assert bj.sold_30d_revenue_krw == 50_000
    assert other_cnt == 1
    assert other_rev == 65_000
    assert health["need_hide_count"] == 0


def test_clockwork_reports_error_on_hide_failure_and_reads_dataclass_reconcile(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="NN-HIDE-FAIL",
            content_uid="uid-hide-fail",
            title="당근 판매 번장 미숨김",
            base_list_price_krw=30_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.KARROT,
            final_sold_price=30_000,
        )
        listing_repo.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="777001",
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=30_000,
        )

    @dataclass
    class _FakeReconcileSummary:
        deleted_zero_comment_post_count: int = 2
        cancelled_queue_count: int = 1
        flagged_double_sale_warning_count: int = 1

    class _FakeRuntime:
        def hide_bunjang_skus(self, sku_ids: list[str]) -> dict[str, object]:
            return {"hidden_count": 0, "failed_count": len(sku_ids)}

        def run_bunjang_sync_sold(self) -> None:
            return None

        def reconcile_bunjang_sold_against_band(self) -> _FakeReconcileSummary:
            return _FakeReconcileSummary()

    now_dt = datetime(2026, 12, 15, 14, 0, 0, tzinfo=kst_now().tzinfo)
    engine = AutonomousClockworkEngine(
        db,
        _FakeRuntime(),
        startup_grace_sec=0,
        now_provider=lambda: now_dt,
    )
    hide_gear = ClockworkGear(
        gear_id="band_sold_bunjang_hide",
        label="번장 자동 숨김",
        interval_sec=300,
        priority=1,
        channel_scope="bunjang",
    )
    res_hide = engine.run_gear(hide_gear, now=now_dt)
    assert res_hide.status == "ERROR"
    assert "실패" in res_hide.summary

    sold_gear = ClockworkGear(
        gear_id="bunjang_sold_sync",
        label="번장 판매 증분",
        interval_sec=900,
        priority=4,
        channel_scope="both",
    )
    res_sold = engine.run_gear(sold_gear, now=now_dt)
    assert res_sold.status == "OK"
    assert "삭제 2/취소 1/경고 1" in res_sold.summary


def test_optimization_advisor_age_tiered_markdown_for_stale_listing(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    with db.write_transaction():
        sku = sku_repo.create_sku(
            sku_code="NN-STALE-110",
            content_uid="uid-stale-110",
            title="[95] BOSS 셔츠",
            brand="BOSS",
            base_list_price_krw=58_000,
            state=SkuState.LISTED,
        )
    proposed: dict[str, object] = {}
    OptimizationAdvisor._set_price_proposal(
        proposed,
        sku,
        tier="MAINSTREAM",
        defer_price=False,
        benchmark=None,
        age_days=110,
    )
    # 60d+ stale 58,000 KRW should drop by ~15% (58,000 -> 50,000), not a flat 2,000 KRW!
    assert int(proposed["base_list_price_krw"]) <= 51_000
    assert int(proposed["base_list_price_krw"]) >= 49_000


def test_pr77_hud_layout_prewarm_and_fast_shutdown_ast() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    ast.parse(app_src)
    assert "_prewarm_inventory_matrix" in app_src
    assert "_run_bounded_cleanup" in app_src
    assert "requestInterruption()" in app_src
    # Ensure unbounded blocking .wait() is gone from closeEvent
    assert "self._prewarm_thread.wait()" not in app_src
    assert "self._db_backup_task.wait()" not in app_src

    dash_src = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(
        encoding="utf-8"
    )
    ast.parse(dash_src)
    assert "clockwork_feed_card" in dash_src
    assert "ops_health_card" in dash_src
    assert "monthly_sales_title_label" in dash_src
    assert "setFixedHeight(24)" not in dash_src

    opt_src = (REPO_ROOT / "src/nnos/hud/views/optimization_center.py").read_text(
        encoding="utf-8"
    )
    ast.parse(opt_src)
    assert "_format_structured_diff" in opt_src

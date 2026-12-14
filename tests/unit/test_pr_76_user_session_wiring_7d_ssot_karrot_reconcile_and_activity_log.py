"""PR-76 unit tests: user session wiring, 7-day SSOT, Karrot reconcile, and activity log."""

from __future__ import annotations

import ast
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.entities import kst_now
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine, ClockworkGear
from nnos.orchestrator.session_coordinator import (
    ChannelSessionCoordinator,
    run_with_user_session,
)
from nnos.services.bunjang_service import BunjangServiceMixin

REPO_ROOT = Path(__file__).resolve().parents[2]


class _DummyBunjangService(BunjangServiceMixin):
    def __init__(self, db: LedgerDatabase) -> None:
        self.db = db


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr76.sqlite3")
    db.migrate()
    return db


def test_run_with_user_session_preempts_same_channel_and_allows_cross_channel() -> None:
    coord = ChannelSessionCoordinator()
    started = threading.Event()
    release = threading.Event()
    results: dict[str, object] = {}

    def user_job() -> str:
        started.set()
        results["owner_during"] = coord.active_owner("bunjang")
        release.wait(timeout=3.0)
        return "done"

    def worker() -> None:
        results["ret"] = run_with_user_session(coord, "bunjang", user_job)

    t = threading.Thread(target=worker)
    t.start()
    assert started.wait(timeout=2.0)

    # Same-channel autonomous attempt must yield immediately.
    with coord.try_acquire_autonomous("bunjang") as ok_bj:
        assert ok_bj is False
    # Cross-channel autonomous attempt must proceed concurrently.
    with coord.try_acquire_autonomous("band") as ok_band:
        assert ok_band is True
        assert coord.active_owner("band") == "autonomous"

    release.set()
    t.join(timeout=2.0)
    assert results["ret"] == "done"
    assert results["owner_during"] == "user"
    assert coord.active_owner("bunjang") == ""
    # None coordinator is a clean pass-through.
    assert run_with_user_session(None, "bunjang", lambda: 42) == 42


def test_7d_grace_cleanup_targets_include_karrot_and_band_with_7d_default(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    now = kst_now()
    sold_8d_ago = (now - timedelta(days=8)).isoformat(timespec="seconds")
    sold_4d_ago = (now - timedelta(days=4)).isoformat(timespec="seconds")

    with db.write_transaction():
        karrot_old = sku_repo.create_sku(
            sku_code="NN-K8",
            content_uid="uid_sku_karrot_8d",
            title="[L] 당근 8일전 판매 자켓",
            base_list_price_krw=50_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.KARROT,
            attributes={"band_sold_at": sold_8d_ago},
            final_sold_price=45_000,
        )
        band_recent = sku_repo.create_sku(
            sku_code="NN-B4",
            content_uid="uid_sku_band_4d",
            title="[M] 밴드 4일전 판매 니트",
            base_list_price_krw=20_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BAND,
            attributes={"band_sold_at": sold_4d_ago},
            final_sold_price=12_000,
        )
        listing_repo.create_listing(
            sku_id=karrot_old.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="500001",
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=50_000,
        )
        listing_repo.create_listing(
            sku_id=band_recent.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="500002",
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=20_000,
        )

    svc = _DummyBunjangService(db)
    targets = svc.list_band_sold_bunjang_cleanup_targets(now=now)
    by_id = {item["sku_id"]: item for item in targets}
    assert karrot_old.sku_id in by_id
    assert by_id[karrot_old.sku_id]["eligible"] is True
    assert band_recent.sku_id in by_id
    # Default grace_days is now 7 (not 3), so 4 days elapsed is NOT eligible yet.
    assert by_id[band_recent.sku_id]["eligible"] is False


def test_sold_reconcile_rows_support_karrot_active_and_delisted(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)

    with db.write_transaction():
        sku_ka = sku_repo.create_sku(
            sku_code="NN-KA",
            content_uid="uid_sku_k_active",
            title="[100] 당근 판매 번장 노출중",
            brand="NIKE",
            base_list_price_krw=39_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.KARROT,
            final_sold_price=35_000,
        )
        sku_kh = sku_repo.create_sku(
            sku_code="NN-KH",
            content_uid="uid_sku_k_hidden",
            title="[95] 당근 판매 번장 숨김완료",
            brand="ADIDAS",
            base_list_price_krw=32_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.KARROT,
            final_sold_price=28_000,
        )
        listing_repo.create_listing(
            sku_id=sku_ka.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="600001",
            listing_status=ListingStatus.ACTIVE,
            listed_price_krw=39_000,
        )
        listing_repo.create_listing(
            sku_id=sku_kh.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="600002",
            listing_status=ListingStatus.DELISTED,
            listed_price_krw=32_000,
        )

    rows = InventoryMatrixRepository(db).list_sold_reconcile_rows()
    by_id = {row["sku_id"]: row for row in rows}
    assert by_id[sku_ka.sku_id]["sales_platform_key"] == "karrot"
    assert "당근" in by_id[sku_ka.sku_id]["sales_platform"]
    assert by_id[sku_ka.sku_id]["reconcile_code"] == "BAND_SOLD_BJ_ACTIVE"
    assert "당근" in by_id[sku_ka.sku_id]["reconcile_label"]
    assert by_id[sku_kh.sku_id]["reconcile_code"] == "OK_BAND_HIDDEN"
    assert "당근판매·번장숨김" in by_id[sku_kh.sku_id]["reconcile_label"]


def test_clockwork_activity_log_and_double_sale_warning_counter(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    with db.write_transaction():
        sku_repo.create_sku(
            sku_code="NN-W1",
            content_uid="uid_sku_warn_1",
            title="[105] 이중판매 경고 상품",
            base_list_price_krw=50_000,
            state=SkuState.SOLD,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=50_000,
            attributes={"double_sale_warning": True},
        )

    class _FakeRuntime:
        def run_bunjang_sync_sold(self) -> None:
            time.sleep(0.001)

    gear = ClockworkGear(
        gear_id="bunjang_sold_sync",
        label="번장 판매 증분",
        interval_sec=300,
        priority=1,
        channel_scope="bunjang",
    )
    now_dt = datetime(2026, 12, 15, 14, 0, 0, tzinfo=kst_now().tzinfo)
    engine = AutonomousClockworkEngine(
        db,
        _FakeRuntime(),
        gears=(gear,),
        startup_grace_sec=0,
        now_provider=lambda: now_dt,
    )
    assert engine.count_double_sale_warnings() == 1
    result = engine.run_gear(gear, now=now_dt)
    assert result.status == "OK"
    activity = engine.recent_activity(limit=5)
    assert len(activity) == 1
    assert activity[0]["gear_id"] == "bunjang_sold_sync"
    telemetry = engine.telemetry_status(now=now_dt)
    assert telemetry["double_sale_warning_count"] == 1
    assert isinstance(telemetry["recent_activity"], list)
    assert len(telemetry["recent_activity"]) == 1


def test_hud_workers_and_dashboard_activity_log_wiring_ast() -> None:
    worker_files = (
        "src/nnos/hud/app_workers.py",
        "src/nnos/hud/views/inventory_matrix_models.py",
        "src/nnos/hud/views/optimization_center.py",
        "src/nnos/hud/views/bunjang_queue_view.py",
        "src/nnos/hud/views/cashflow_liquidation_view.py",
        "src/nnos/hud/views/channel_studio_shared.py",
    )
    for rel in worker_files:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(src)
        assert "run_with_user_session" in src, f"{rel} missing run_with_user_session"

    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    assert "count_double_sale_warnings" in app_src

    dash_src = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(
        encoding="utf-8"
    )
    ast.parse(dash_src)
    assert "clockwork_log_button" in dash_src
    assert "_open_clockwork_activity_dialog" in dash_src

    reconcile_src = (
        REPO_ROOT / "src/nnos/hud/views/inventory_matrix_reconcile_tab.py"
    ).read_text(encoding="utf-8")
    ast.parse(reconcile_src)
    assert '"karrot"' in reconcile_src
    assert "타채널판매 · 번장 노출중" in reconcile_src

    for rel in (
        "src/nnos/services/bunjang_service.py",
        "src/nnos/services/band_ledger_service.py",
        "src/nnos/services/core_sync_orchestrator.py",
        "src/nnos/hud/views/inventory_matrix_view.py",
    ):
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        assert "grace_days=3" not in src and "grace_days: int = 3" not in src, (
            f"{rel} still contains grace_days=3"
        )


def test_bootstrap_module_imports_cleanly_at_runtime() -> None:
    import nnos.bootstrap as bootstrap

    assert hasattr(bootstrap, "NnosRuntime")

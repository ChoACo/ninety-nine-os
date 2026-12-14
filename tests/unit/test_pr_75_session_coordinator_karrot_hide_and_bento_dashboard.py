"""PR-75 tests: ChannelSessionCoordinator, Karrot/manual auto-hide, Band exclusion & Bento HUD."""

from __future__ import annotations

import ast
from datetime import datetime
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.viewmodels.dashboard_telemetry import read_daily_platform_sales
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import (
    AutonomousClockworkEngine,
    ClockworkGear,
)
from nnos.orchestrator.session_coordinator import ChannelSessionCoordinator

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr75.sqlite3")
    db.migrate()
    return db


def test_session_coordinator_cross_channel_parallel_and_same_channel_yield() -> None:
    coord = ChannelSessionCoordinator()

    # Cross-channel: user on Band + autonomous on Bunjang run concurrently without collision!
    with coord.acquire_user("band") as user_ok:
        assert user_ok is True
        assert coord.active_owner("band") == "user"
        with coord.try_acquire_autonomous("bunjang") as bj_auto_ok:
            assert bj_auto_ok is True
            assert coord.active_owner("bunjang") == "autonomous"
        # Same-channel: autonomous on Band must immediately yield when user holds Band!
        with coord.try_acquire_autonomous("band") as bd_auto_ok:
            assert bd_auto_ok is False
        # Both-channel scope must also yield if Band is held by user.
        with coord.try_acquire_autonomous("both") as both_ok:
            assert both_ok is False

    assert coord.active_owner("band") == ""
    assert coord.active_owner("bunjang") == ""


def test_clockwork_engine_skips_when_user_owns_channel_and_hides_karrot_sales(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)

    # Karrot-sold SKU still visible on Bunjang -> MUST be picked up for Bunjang auto-hide!
    sku_karrot = sku_repo.create_sku(
        sku_code="SKU-KARROT-1",
        content_uid="uid-karrot-1",
        title="당근 판매 패딩",
        base_list_price_krw=65_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.KARROT,
        final_sold_price=65_000,
    )
    listing_repo.create_listing(
        sku_id=sku_karrot.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458809288",
        listed_price_krw=65_000,
        listing_status=ListingStatus.ACTIVE,
    )

    # Bunjang-sold SKU -> should NOT be picked up by non-Bunjang hide finder
    sku_bj = sku_repo.create_sku(
        sku_code="SKU-BJ-1",
        content_uid="uid-bj-1",
        title="번장 판매 셔츠",
        base_list_price_krw=20_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=20_000,
    )
    listing_repo.create_listing(
        sku_id=sku_bj.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="458809999",
        listed_price_krw=20_000,
        listing_status=ListingStatus.ACTIVE,
    )

    coord = ChannelSessionCoordinator()
    engine = AutonomousClockworkEngine(
        db,
        runtime=None,
        startup_grace_sec=0,
        session_coordinator=coord,
    )
    pending = engine._find_band_sold_unhidden_bunjang_skus()
    assert sku_karrot.sku_id in pending
    assert sku_bj.sku_id not in pending

    gear = ClockworkGear(
        gear_id="band_sold_bunjang_hide",
        label="숨김",
        interval_sec=120,
        priority=1,
        channel_scope="bunjang",
    )
    with coord.acquire_user("bunjang"):
        res = engine.run_gear(gear)
    assert res.status == "SKIPPED_BUSY"


def test_band_ledger_excludes_bunjang_sold_skus_from_band_daily_sales(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    band_repo = BandLedgerRepository(db)
    now = datetime(2026, 12, 15, 0, 15, tzinfo=KST)

    sku_bj = sku_repo.create_sku(
        sku_code="SKU-BJ-CROSS",
        content_uid="uid-bj-cross",
        title="스파이더 후드티",
        base_list_price_krw=35_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=35_000,
    )
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="bd-bj-sold",
                post_uid="uid-bd-bj",
                post_url="https://band.us/band/1/post/bd-bj-sold",
                title="스파이더 후드티",
                list_price_krw=6_000,
                sold_price_krw=6_000,
                post_status="SOLD",
                posted_at="2026-12-14",
            ),
        ]
    )
    band_repo.set_manual_cross_link("bd-bj-sold", sku_bj.sku_id)

    posts = band_repo.list_posts(days=30, now=now)
    assert len(posts) == 1
    assert posts[0].linked_sku_sold_channel == "bunjang"

    with db.read_connection() as conn:
        daily = read_daily_platform_sales(conn, now, days=14)
    # Bunjang-sold linked SKU must NOT appear as Band revenue!
    assert all(row.band_count == 0 for row in daily)


def test_pr75_manual_sale_dialog_zero_clipping_and_bento_ast() -> None:
    files = (
        "src/nnos/hud/widgets/sale_confirm_dialog.py",
        "src/nnos/hud/widgets/integrated_product_dialog.py",
        "src/nnos/hud/views/inventory_matrix_view.py",
        "src/nnos/hud/views/inventory_matrix_models.py",
        "src/nnos/hud/views/inventory_matrix_band_tab.py",
        "src/nnos/hud/views/dashboard_view.py",
        "src/nnos/hud/app.py",
    )
    texts: dict[str, str] = {}
    for rel in files:
        text = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(text)
        texts[rel] = text

    assert "🥕 당근마켓" in texts["src/nnos/hud/widgets/sale_confirm_dialog.py"]
    assert "ManualSaleConfirmDialog" in texts["src/nnos/hud/widgets/integrated_product_dialog.py"]
    assert "set_bunjang_hidden_batch" in texts["src/nnos/hud/widgets/integrated_product_dialog.py"]
    assert "ManualSaleConfirmDialog" in texts["src/nnos/hud/views/inventory_matrix_view.py"]
    assert (
        "horizontal_header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)"
        in texts["src/nnos/hud/views/inventory_matrix_view.py"]
    )
    assert (
        'status_label = "번장 판매완료"'
        in texts["src/nnos/hud/views/inventory_matrix_band_tab.py"]
    )
    assert "self.action_tabs = QTabWidget()" in texts["src/nnos/hud/views/dashboard_view.py"]
    assert "당근·기타" in texts["src/nnos/hud/views/dashboard_view.py"]
    assert "include_clockwork=False" in texts["src/nnos/hud/app.py"]

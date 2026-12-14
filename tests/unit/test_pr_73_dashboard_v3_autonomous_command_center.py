"""PR-73 tests: Dashboard v3 Autonomous Command Center, telemetry & daily sales."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    SkuState,
)
from nnos.hud.viewmodels.dashboard_telemetry import (
    read_daily_platform_sales,
    read_platform_status_snapshots,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "pr73.sqlite3")
    db.migrate()
    return db


def test_platform_status_snapshots_and_daily_sales_dedup(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    listing_repo = ListingRepository(db)
    band_repo = BandLedgerRepository(db)
    rot_repo = BandRotationRepository(db)

    now = datetime(2026, 12, 14, 15, 0, tzinfo=KST)

    # 1) Bunjang active + dirty SKU
    sku_active = sku_repo.create_sku(
        sku_code="SKU-ACT-1",
        content_uid="uid-act-1",
        title="나이키 바람막이",
        brand="NIKE",
        base_list_price_krw=35_000,
        state=SkuState.LISTED,
        attributes={"bunjang_dirty_fields": ["title"]},
    )
    listing_repo.create_listing(
        sku_id=sku_active.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-100",
        listed_price_krw=35_000,
        listing_status=ListingStatus.ACTIVE,
    )

    # 2) Bunjang hidden SKU
    sku_hidden = sku_repo.create_sku(
        sku_code="SKU-HID-1",
        content_uid="uid-hid-1",
        title="아디다스 트랙탑",
        brand="ADIDAS",
        base_list_price_krw=28_000,
        state=SkuState.LISTED,
        attributes={"bunjang_hidden": 1},
    )
    listing_repo.create_listing(
        sku_id=sku_hidden.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-101",
        listed_price_krw=28_000,
        listing_status=ListingStatus.ACTIVE,
        channel_payload={"hidden": True},
    )

    # 3) Band active post + Band sold post (linked to SKU) + Ghost rotation vs Live rotation
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="bd-active-1",
                post_uid="uid-bd-active-1",
                post_url="https://band.us/band/1/post/bd-active-1",
                title="폴로 니트",
                list_price_krw=15_000,
                post_status="ACTIVE",
                posted_at="2026-12-13",
            ),
            BandLedgerPost(
                band_pid="bd-sold-1",
                post_uid="uid-bd-sold-1",
                post_url="https://band.us/band/1/post/bd-sold-1",
                title="나이키 후드집업",
                list_price_krw=10_000,
                sold_price_krw=12_000,
                post_status="SOLD",
                posted_at="2026-12-14",
            ),
        ]
    )
    sku_band_sold = sku_repo.create_sku(
        sku_code="SKU-BDS-1",
        content_uid="uid-bds-1",
        title="나이키 후드집업",
        brand="NIKE",
        base_list_price_krw=30_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BAND,
        final_sold_price=12_000,
    )
    band_repo.set_manual_cross_link("bd-sold-1", sku_band_sold.sku_id)

    # Insert sale_outcomes for:
    # - Bunjang sale on 2026-12-14 (45,000)
    # - Linked Band sale on 2026-12-14 (12,000) -> MUST be deduplicated against band_ledger_posts!
    sku_bj_sold = sku_repo.create_sku(
        sku_code="SKU-BJS-1",
        content_uid="uid-bjs-1",
        title="스톤아일랜드 맨투맨",
        brand="STONE ISLAND",
        base_list_price_krw=45_000,
        state=SkuState.SOLD,
        sold_channel=ChannelCode.BUNJANG,
        final_sold_price=45_000,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code, initial_list_price_krw,
                final_sold_price_krw, sold_at, source
            ) VALUES (?, ?, 'BUNJANG', 45000, 45000, '2026-12-14T11:00:00+09:00', 'BUNJANG_SYNC');
            """,
            ("out-bj-1", sku_bj_sold.sku_id),
        )
        conn.execute(
            """
            INSERT INTO sale_outcomes (
                outcome_id, sku_id, channel_code, initial_list_price_krw,
                final_sold_price_krw, sold_at, source
            ) VALUES (?, ?, 'BAND', 30000, 12000, '2026-12-14T12:00:00+09:00', 'MANUAL_CONFIRM');
            """,
            ("out-bd-1", sku_band_sold.sku_id),
        )

    # Ghost rotation (no RESERVED listing) vs Real rotation (with RESERVED Band listing)
    sku_ghost = sku_repo.create_sku(
        sku_code="SKU-GH-1",
        content_uid="uid-gh-1",
        title="유령 예약",
        base_list_price_krw=10_000,
    )
    rot_repo.create_rotation(
        sku_id=sku_ghost.sku_id,
        rotation_status=BandRotationStatus.SCHEDULED,
    )
    sku_live = sku_repo.create_sku(
        sku_code="SKU-LV-1",
        content_uid="uid-lv-1",
        title="실제 예약",
        base_list_price_krw=10_000,
    )
    listing_repo.create_listing(
        sku_id=sku_live.sku_id,
        channel_code=ChannelCode.BAND,
        remote_listing_id="",
        listed_price_krw=10_000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={"scheduled_for_kst": "2026-12-15T10:00:00+09:00"},
    )
    rot_repo.create_rotation(
        sku_id=sku_live.sku_id,
        rotation_status=BandRotationStatus.SCHEDULED,
    )

    with db.read_connection() as conn:
        bj, bd = read_platform_status_snapshots(conn, now)
        daily = read_daily_platform_sales(conn, now, days=14)

    assert bj.active_count == 1
    assert bj.hidden_or_reserved_count == 1
    assert bj.dirty_or_linked_count == 1
    assert bj.sold_30d_count == 1
    assert bj.sold_30d_revenue_krw == 45_000
    assert bj.inventory_value_krw == 63_000

    assert bd.active_count == 1
    assert bd.hidden_or_reserved_count == 1  # ghost excluded, only live RESERVED counted
    assert bd.dirty_or_linked_count == 1
    assert bd.sold_30d_count == 1
    assert bd.sold_30d_revenue_krw == 12_000

    assert len(daily) == 1
    row = daily[0]
    assert row.sale_date == "2026-12-14"
    assert row.bunjang_count == 1
    assert row.bunjang_revenue_krw == 45_000
    # Linked Band sale counted once (not 24,000!)
    assert row.band_count == 1
    assert row.band_revenue_krw == 12_000
    assert row.total_count == 2
    assert row.total_revenue_krw == 57_000


def test_clockwork_telemetry_status_modes(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    t0 = datetime(2026, 12, 14, 14, 0, 0, tzinfo=KST)
    clock = [t0]
    engine = AutonomousClockworkEngine(
        db,
        runtime=None,
        store_profile_id="damine",
        startup_grace_sec=90,
        now_provider=lambda: clock[0],
    )

    # Warmup phase
    clock[0] = t0 + timedelta(seconds=30)
    warmup = engine.telemetry_status()
    assert warmup["state"] == "WARMUP"
    assert warmup["seconds_until_next"] == 60
    assert 20 <= int(warmup["progress_pct"]) <= 50

    # Active running gear
    running = engine.telemetry_status(active_gear_label="번장 판매완료 증분 동기화")
    assert running["state"] == "RUNNING"
    assert running["progress_pct"] == -1

    # Idle after warmup
    clock[0] = t0 + timedelta(seconds=100)
    idle = engine.telemetry_status()
    assert idle["state"] == "IDLE"
    assert str(idle["next_gear_label"]) != ""

    # Damine 21:00 lockout window
    lockout_time = datetime(2026, 12, 14, 20, 59, 0, tzinfo=KST)
    lockout = engine.telemetry_status(now=lockout_time)
    assert lockout["state"] == "LOCKOUT"


def test_dashboard_v3_and_app_gauge_wiring_ast() -> None:
    dash_src = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(encoding="utf-8")
    vm_src = (REPO_ROOT / "src/nnos/hud/viewmodels/mission_control_vm.py").read_text(
        encoding="utf-8"
    )
    repo_src = (REPO_ROOT / "src/nnos/ledger/mission_control_repo.py").read_text(
        encoding="utf-8"
    )
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
    for src in (dash_src, vm_src, repo_src, app_src):
        ast.parse(src)

    assert "관제 대시보드 v3 · 자율 운영 커맨드 센터" in dash_src
    assert "self.autonomous_progress_bar" in dash_src
    assert "def update_clockwork_telemetry" in dash_src
    assert "self.bunjang_status_card" in dash_src
    assert "self.band_status_card" in dash_src
    assert "self.daily_sales_table" in dash_src
    assert "operations.setVisible(False)" in dash_src

    assert "MissionControlReadRepository" in vm_src
    assert "read_platform_status_snapshots" in repo_src
    assert "read_daily_platform_sales" in repo_src
    assert "_sync_clockwork_dashboard_gauge" in app_src
    assert "self._clockwork_timer.setInterval(5_000)" in app_src

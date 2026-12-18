"""Regression tests for Single-Head SSOT Genealogy, 30-day Auto-Purge & Autonomous OS Kernel."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.band_head import (
    deduplicate_active_band_posts,
    purge_expired_archived_band_records,
    reconcile_live_reservations,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.bunjang_head import (
    deduplicate_bunjang_listings,
    mark_remote_absent_listings,
    purge_expired_archived_bunjang_listings,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_head import reconcile_sku_state_invariants
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.store_snapshot import read_store_snapshot
from nnos.orchestrator.autonomous_os import diagnose_store_drift, run_ssot_self_heal
from nnos.orchestrator.clockwork_engine import AutonomousClockworkEngine


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "ssot_test.sqlite3")
    db.migrate()
    return db


def test_bunjang_remote_absent_hidden_excluded_and_30d_auto_purged_preserving_sold(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    sku_live = skus.create_sku(
        sku_code="SKU-LIVE",
        content_uid="uid-live",
        title="나이키 윈드러너 자켓",
        base_list_price_krw=35000,
        state=SkuState.LISTED,
    )
    sku_hid_real = skus.create_sku(
        sku_code="SKU-HID-REAL",
        content_uid="uid-hid-real",
        title="폴로 랄프로렌 셔츠",
        base_list_price_krw=28000,
        state=SkuState.SOLD,
        final_sold_price=28000,
        sold_channel=ChannelCode.BAND,
        attributes={"bunjang_hidden": True},
    )
    sku_hid_ghost = skus.create_sku(
        sku_code="SKU-HID-GHOST",
        content_uid="uid-hid-ghost",
        title="아디다스 트랙탑",
        base_list_price_krw=25000,
        state=SkuState.LISTED,
        attributes={"bunjang_hidden": True},
    )
    sku_sold_ghost = skus.create_sku(
        sku_code="SKU-SOLD-GHOST",
        content_uid="uid-sold-ghost",
        title="노스페이스 패딩",
        base_list_price_krw=55000,
        state=SkuState.SOLD,
        final_sold_price=55000,
        sold_channel=ChannelCode.BUNJANG,
        attributes={"bunjang_hidden": True},
    )

    listings.create_listing(
        sku_id=sku_live.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-live-1",
        listed_price_krw=35000,
        listing_status=ListingStatus.ACTIVE,
        channel_payload={"bunjang_hidden": False},
    )
    listings.create_listing(
        sku_id=sku_hid_real.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-hid-real",
        listed_price_krw=28000,
        listing_status=ListingStatus.DELISTED,
        channel_payload={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=sku_hid_ghost.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-hid-ghost",
        listed_price_krw=25000,
        listing_status=ListingStatus.DELISTED,
        channel_payload={"bunjang_hidden": True},
    )
    listings.create_listing(
        sku_id=sku_sold_ghost.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-sold-ghost",
        listed_price_krw=55000,
        listing_status=ListingStatus.SOLD_HERE,
        channel_payload={"bunjang_hidden": True},
    )

    with db.read_connection() as conn:
        before = read_store_snapshot(conn)
    assert before.bunjang_active == 1
    assert before.bunjang_hidden == 3

    # Full scan sees only bj-live-1 and bj-hid-real; ghosts are absent on Bunjang.
    t0 = datetime(2026, 12, 19, 6, 0, tzinfo=KST)
    with db.write_transaction() as conn:
        res = mark_remote_absent_listings(
            conn,
            account_id="default",
            live_remote_pids={"bj-live-1", "bj-hid-real"},
            now_iso=t0.isoformat(timespec="seconds"),
        )
    assert res["archived_count"] == 2

    with db.read_connection() as conn:
        after = read_store_snapshot(conn)
    assert after.bunjang_active == 1
    assert after.bunjang_hidden == 1

    # Within 30 days -> preserved for recovery.
    with db.write_transaction() as conn:
        purged_early = purge_expired_archived_bunjang_listings(
            conn, retention_days=30, now=t0 + timedelta(days=20)
        )
    assert purged_early == 0

    # After 31 days -> non-SOLD ghost is purged, SOLD_HERE record is preserved!
    with db.write_transaction() as conn:
        purged_late = purge_expired_archived_bunjang_listings(
            conn, retention_days=30, now=t0 + timedelta(days=31)
        )
    assert purged_late == 1
    assert listings.list_for_sku(sku_hid_ghost.sku_id) == []
    assert len(listings.list_for_sku(sku_sold_ghost.sku_id)) == 1


def test_sku_and_bunjang_dedup_restores_exact_snapshot_identities(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    sku_dup = skus.create_sku(
        sku_code="SKU-DUP",
        content_uid="uid-dup",
        title="스투시 후드티",
        base_list_price_krw=49000,
        state=SkuState.LISTED,
    )
    sku_mismatch = skus.create_sku(
        sku_code="SKU-MISMATCH",
        content_uid="uid-mismatch",
        title="칼하트 워크팬츠",
        base_list_price_krw=39000,
        state=SkuState.ANALYZED,
    )
    listings.create_listing(
        sku_id=sku_dup.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-dup-1",
        listed_price_krw=49000,
        listing_status=ListingStatus.ACTIVE,
        channel_payload={"bunjang_hidden": False},
    )
    listings.create_listing(
        sku_id=sku_dup.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="",
        listed_price_krw=49000,
        listing_status=ListingStatus.DRAFT,
    )
    listings.create_listing(
        sku_id=sku_mismatch.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-sold-9",
        listed_price_krw=39000,
        listing_status=ListingStatus.SOLD_HERE,
    )

    with db.write_transaction() as conn:
        dedup = deduplicate_bunjang_listings(conn)
        healed = reconcile_sku_state_invariants(conn)
    assert dedup["removed_rows"] == 1
    assert healed["promoted_sold"] == 1

    with db.read_connection() as conn:
        snap = read_store_snapshot(conn)
    assert snap.total_skus == snap.active_skus + snap.sold_skus == 2
    assert snap.active_skus == snap.both + snap.bunjang_only + snap.band_only + snap.unlisted == 1
    assert snap.bunjang_active == 1


def test_band_manual_publish_reconciles_reserved_and_deduplicates_active_posts(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    band_repo = BandLedgerRepository(db)

    sku = skus.create_sku(
        sku_code="SKU-BAND-1",
        content_uid="uid-band-1",
        title="[L] 내셔널지오그래픽 로고 반팔",
        base_list_price_krw=15000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="",
        remote_url="",
        listed_price_krw=5000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={"scheduled_for_kst": "2026-12-20T10:00:00+09:00"},
    )

    t0 = datetime(2026, 12, 19, 6, 0, tzinfo=KST)
    # Two duplicate ACTIVE posts (old rotation + user manual immediate publish) + 1 SOLD post
    band_repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="72376285_104761",
                post_uid="u1",
                post_url="https://band.us/band/72376285/post/104761",
                account_id="default",
                title="[L] 내셔널지오그래픽 로고 반팔",
                list_price_krw=5000,
                post_status="ACTIVE",
                posted_at=(t0 - timedelta(days=5)).isoformat(timespec="seconds"),
            ),
            BandLedgerPost(
                band_pid="72376285_105296",
                post_uid="u2",
                post_url="https://band.us/band/72376285/post/105296",
                account_id="default",
                title="[L] 내셔널지오그래픽 로고 반팔",
                list_price_krw=5000,
                post_status="ACTIVE",
                posted_at=(t0 - timedelta(hours=1)).isoformat(timespec="seconds"),
            ),
            BandLedgerPost(
                band_pid="72376285_104000",
                post_uid="u0",
                post_url="https://band.us/band/72376285/post/104000",
                account_id="default",
                title="[L] 내셔널지오그래픽 로고 반팔",
                list_price_krw=5000,
                sold_price_krw=7000,
                post_status="SOLD",
                posted_at=(t0 - timedelta(days=40)).isoformat(timespec="seconds"),
            ),
        ]
    )

    # User published all reserved posts in Band app -> live reserved list is now empty.
    with db.write_transaction() as conn:
        rec = reconcile_live_reservations(
            conn,
            account_id="default",
            live_reserved_posts=[],
            now=t0,
        )
        dedup = deduplicate_active_band_posts(conn, now_iso=t0.isoformat(timespec="seconds"))

    assert rec["promoted_published"] == 1
    assert dedup["superseded_posts"] == 1

    with db.read_connection() as conn:
        snap = read_store_snapshot(conn, now=t0)
        statuses = {
            r["band_pid"]: r["post_status"]
            for r in conn.execute("SELECT band_pid, post_status FROM band_ledger_posts;").fetchall()
        }
    assert snap.band_reserved == 0
    assert snap.band_active == 1
    assert statuses["72376285_105296"] == "ACTIVE"
    assert statuses["72376285_104761"] == "SUPERSEDED"
    assert statuses["72376285_104000"] == "SOLD"

    # After 31 days -> SUPERSEDED post is auto-purged, SOLD post is preserved!
    with db.write_transaction() as conn:
        purged = purge_expired_archived_band_records(
            conn, retention_days=30, now=t0 + timedelta(days=31)
        )
    assert purged["purged_posts"] == 1
    with db.read_connection() as conn:
        bp_rows = conn.execute("SELECT band_pid FROM band_ledger_posts;").fetchall()
        remaining = {r["band_pid"] for r in bp_rows}
    assert "72376285_104761" not in remaining
    assert "72376285_105296" in remaining
    assert "72376285_104000" in remaining


def test_autonomous_os_kernel_diagnoses_fast_tracks_and_heals_to_100(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    sku = skus.create_sku(
        sku_code="SKU-AOS",
        content_uid="uid-aos",
        title="버버리 트렌치 코트",
        base_list_price_krw=95000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="bj-aos-1",
        listed_price_krw=95000,
        listing_status=ListingStatus.ACTIVE,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="",
        listed_price_krw=95000,
        listing_status=ListingStatus.DRAFT,
    )

    t0 = datetime(2026, 12, 19, 10, 0, tzinfo=KST)
    diag = diagnose_store_drift(db, now=t0)
    assert diag.total_drift >= 1
    assert diag.health_score < 100
    assert diag.recommended_gear_id == "ssot_drift_self_heal"

    # Clockwork engine fast-tracks ssot_drift_self_heal even before its 1800s timer!
    engine = AutonomousClockworkEngine(
        db,
        runtime=object(),
        store_profile_id="ninety_nine",
        startup_grace_sec=0,
        now_provider=lambda: t0,
    )
    picked = engine.pick_next_due_gear(now=t0)
    assert picked is not None
    assert picked.gear_id == "ssot_drift_self_heal"

    # Run self-heal -> drift becomes 0, health becomes 100.
    heal = run_ssot_self_heal(db, now=t0)
    assert heal["bunjang_dup_removed"] == 1
    assert heal["post_diagnosis"]["total_drift"] == 0
    assert heal["post_diagnosis"]["health_score"] == 100

    # Verify Damine 21:00 lockout still blocks Band CDP gears.
    t_lock = datetime(2026, 12, 19, 20, 59, tzinfo=KST)
    damine_engine = AutonomousClockworkEngine(
        db,
        runtime=object(),
        store_profile_id="damine",
        startup_grace_sec=0,
        now_provider=lambda: t_lock,
    )
    res = damine_engine.run_gear(
        next(g for g in damine_engine._gears if g.gear_id == "band_reservation_live_sync"),
        now=t_lock,
    )
    assert res.status == "SKIPPED_LOCKOUT"
    assert json.dumps(damine_engine.autonomous_os_health(now=t_lock))

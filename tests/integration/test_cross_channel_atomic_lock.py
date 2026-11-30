from __future__ import annotations

import threading
from pathlib import Path

import pytest

from nnos.domain.entities import (
    PRIORITY_CROSS_CHANNEL_DELIST,
    LiquidateTransitionCommand,
    SoldTransitionCommand,
)
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    ListingStatus,
    OutboxJobStatus,
    OutboxJobType,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import (
    InventoryAlreadyLockedError,
    LedgerUnitOfWork,
)


def _prepare_listed_multi_channel_sku(
    db: LedgerDatabase, uow: LedgerUnitOfWork, *, suffix: str = "0001"
) -> tuple[str, dict[str, str]]:
    sku = uow.register_sku(
        sku_code=f"NN-XCH-{suffix}",
        content_uid=f"uid_xch_{suffix}",
        brand="데상트",
        size="XL",
        category="자켓",
        sourcing_cost_krw=4_000,
        base_list_price_krw=29_000,
        band_list_price_krw=10_000,
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.PHOTOGRAPHED, event_type="SHOTS_READY", actor="gpu_worker"
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.ANALYZED, event_type="AI_READY", actor="ai_router"
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.LISTED, event_type="INITIAL_PUBLISH", actor="orchestrator"
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.ROTATING, event_type="BAND_ROTATION_START", actor="band_daemon"
    )

    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_rotation_state (
                sku_id, rotation_status, next_account_slot, exposure_count,
                first_posted_at, band_body_text, updated_at
            ) VALUES (
                ?, 'SCHEDULED', 'slot2', 2,
                '2026-11-25T10:00:00+09:00', 'XL 데상트\n10.000', '2026-11-30T17:00:00+09:00'
            );
            """,
            (sku.sku_id,),
        )

    bunjang = uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id=f"bj_{suffix}",
        remote_url=f"https://m.bunjang.co.kr/products/bj_{suffix}",
        listed_price_krw=29_000,
        listing_status=ListingStatus.ACTIVE,
    )
    fruits = uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.FRUITS,
        account_id="default",
        remote_listing_id=f"fr_{suffix}",
        remote_url=f"https://fruitsfamily.com/product/fr_{suffix}",
        listed_price_krw=29_000,
        listing_status=ListingStatus.ACTIVE,
    )
    band_slot1 = uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id=f"band_post_{suffix}_a",
        remote_url=f"https://www.band.us/band/72376285/post/{suffix}a",
        listed_price_krw=10_000,
        listing_status=ListingStatus.ACTIVE,
    )
    band_slot2 = uow.upsert_channel_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="slot2",
        remote_listing_id=f"band_res_{suffix}_b",
        remote_url=None,
        listed_price_krw=10_000,
        listing_status=ListingStatus.RESERVED,
    )
    return sku.sku_id, {
        "bunjang": bunjang.listing_id,
        "fruits": fruits.listing_id,
        "band_slot1": band_slot1.listing_id,
        "band_slot2": band_slot2.listing_id,
    }


def test_sold_on_band_locks_sku_records_highest_bid_and_queues_all_other_channels(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "cross_channel.sqlite3"
    with LedgerDatabase(db_file) as db:
        uow = LedgerUnitOfWork(db)
        sku_id, listing_ids = _prepare_listed_multi_channel_sku(db, uow, suffix="1001")

        result = uow.record_sold_and_lock_channels(
            SoldTransitionCommand(
                sku_id=sku_id,
                sold_channel=ChannelCode.BAND,
                sold_account_id="default",
                winning_listing_id=listing_ids["band_slot1"],
                final_sold_price=16_000,
                price_source="HIGHEST_BID",
                winning_bidder_name="홍길동",
                winning_comment_text="1.6 참여합니다",
                sold_reference_url="https://www.band.us/band/72376285/post/1001a",
                actor="band_scanner:default",
            )
        )

        # 1. Master SKU ledger reflects SOLD + highest bid price
        assert result.sku.state == SkuState.SOLD
        assert result.sku.final_sold_price == 16_000
        assert result.sku.sold_channel == ChannelCode.BAND
        assert result.sku.sold_account_id == "default"

        # 2. Winning listing is SOLD_HERE; all 3 other active/reserved listings are DELIST_QUEUED
        listings_by_id = {
            item.listing_id: item for item in uow.list_channel_listings(sku_id)
        }
        assert listings_by_id[listing_ids["band_slot1"]].listing_status == ListingStatus.SOLD_HERE
        assert (
            listings_by_id[listing_ids["bunjang"]].listing_status
            == ListingStatus.DELIST_QUEUED
        )
        assert (
            listings_by_id[listing_ids["fruits"]].listing_status
            == ListingStatus.DELIST_QUEUED
        )
        assert (
            listings_by_id[listing_ids["band_slot2"]].listing_status
            == ListingStatus.DELIST_QUEUED
        )

        # 3. Outbox has 3 urgent DELIST jobs (bunjang, fruits, band:slot2)
        jobs = uow.list_pending_outbox_jobs(sku_id=sku_id)
        assert len(jobs) == 3
        assert {job.listing_id for job in jobs} == {
            listing_ids["bunjang"],
            listing_ids["fruits"],
            listing_ids["band_slot2"],
        }
        for job in jobs:
            assert job.job_type == OutboxJobType.DELIST
            assert job.priority == PRIORITY_CROSS_CHANNEL_DELIST
            assert job.status == OutboxJobStatus.PENDING
            assert job.payload["final_sold_price"] == 16_000
            assert job.payload["correlation_id"] == result.correlation_id

        # 4. Band rotation row updated with highest bid metadata
        with db.read_connection() as conn:
            band_row = conn.execute(
                "SELECT * FROM band_rotation_state WHERE sku_id = ?;", (sku_id,)
            ).fetchone()
        assert band_row is not None
        assert band_row["rotation_status"] == BandRotationStatus.SOLD.value
        assert int(band_row["highest_bid_krw"]) == 16_000
        assert band_row["winning_bidder_name"] == "홍길동"
        assert band_row["winning_comment_text"] == "1.6 참여합니다"

        # 5. Event Sourcing shares correlation_id across SKU_SOLD + CROSS_CHANNEL_DELIST_QUEUED
        events = uow.list_events(sku_id)
        tail_events = events[-2:]
        assert [e.event_type for e in tail_events] == [
            "SKU_SOLD",
            "CROSS_CHANNEL_DELIST_QUEUED",
        ]
        assert tail_events[0].correlation_id == result.correlation_id
        assert tail_events[1].correlation_id == result.correlation_id


def test_simultaneous_cross_channel_sold_race_allows_only_one_winner(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "sold_race.sqlite3"
    with LedgerDatabase(db_file) as db:
        uow = LedgerUnitOfWork(db)
        sku_id, listing_ids = _prepare_listed_multi_channel_sku(db, uow, suffix="2002")

        barrier = threading.Barrier(2)
        outcomes: list[str] = []
        lock_errors: list[InventoryAlreadyLockedError] = []

        def claim_band_sale() -> None:
            barrier.wait()
            try:
                uow.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=sku_id,
                        sold_channel=ChannelCode.BAND,
                        sold_account_id="default",
                        winning_listing_id=listing_ids["band_slot1"],
                        final_sold_price=14_000,
                        actor="band_scanner",
                    )
                )
                outcomes.append("band")
            except InventoryAlreadyLockedError as exc:
                lock_errors.append(exc)

        def claim_bunjang_sale() -> None:
            barrier.wait()
            try:
                uow.record_sold_and_lock_channels(
                    SoldTransitionCommand(
                        sku_id=sku_id,
                        sold_channel=ChannelCode.BUNJANG,
                        sold_account_id="default",
                        winning_listing_id=listing_ids["bunjang"],
                        final_sold_price=29_000,
                        price_source="PLATFORM_ORDER",
                        actor="bunjang_scanner",
                    )
                )
                outcomes.append("bunjang")
            except InventoryAlreadyLockedError as exc:
                lock_errors.append(exc)

        t1 = threading.Thread(target=claim_band_sale)
        t2 = threading.Thread(target=claim_bunjang_sale)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        # Exactly ONE channel wins; the second receives InventoryAlreadyLockedError
        assert len(outcomes) == 1
        assert len(lock_errors) == 1

        final_sku = uow.get_sku(sku_id)
        assert final_sku.state == SkuState.SOLD
        assert final_sku.sold_channel == ChannelCode(outcomes[0])
        assert len(uow.list_pending_outbox_jobs(sku_id=sku_id)) == 3


def test_14d_liquidation_locks_sku_and_delists_all_channels(tmp_path: Path) -> None:
    db_file = tmp_path / "liquidate.sqlite3"
    with LedgerDatabase(db_file) as db:
        uow = LedgerUnitOfWork(db)
        sku_id, _ = _prepare_listed_multi_channel_sku(db, uow, suffix="3003")

        res = uow.liquidate_sku_and_delist_all(
            LiquidateTransitionCommand(
                sku_id=sku_id,
                actor="catchup_scheduler",
                reason="14일 경과 미판매 자동 폐기",
            )
        )
        assert res.sku.state == SkuState.LIQUIDATED
        assert len(res.delist_queued_listing_ids) == 4
        assert len(uow.list_pending_outbox_jobs(sku_id=sku_id)) == 4

        with pytest.raises(InventoryAlreadyLockedError):
            uow.record_sold_and_lock_channels(
                SoldTransitionCommand(
                    sku_id=sku_id,
                    sold_channel=ChannelCode.BUNJANG,
                    final_sold_price=20_000,
                    actor="late_scanner",
                )
            )

"""Phase 2-B Band ledger SSOT, NOTICE classification, and sale promotion tests."""

from __future__ import annotations

import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hub.daemon import HeadlessHubDaemon
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.store_snapshot import read_store_snapshot
from nnos.services.band_ledger_service import BandLedgerServiceMixin


class _BandRuntime(BandLedgerServiceMixin):
    def __init__(self, db: LedgerDatabase, rows: list[dict[str, object]]) -> None:
        self.db = db
        self.store_id = "ninety_nine"
        self.rows = rows

    def scan_band_own_posts_with_matches(self, **_kwargs):
        return {"rows": self.rows, "total": len(self.rows), "confirmed": 1, "candidates": 0}


def _post(
    pid: str,
    *,
    title: str,
    status: str = "ACTIVE",
    body: str = "",
    price: int = 0,
    comment_count: int = 0,
    comments: str = "",
) -> BandLedgerPost:
    return BandLedgerPost(
        band_pid=pid if pid.startswith("123_") else f"123_{pid}",
        post_uid=pid,
        post_url=f"https://www.band.us/band/123/post/{pid}",
        title=title,
        body_text=body or title,
        list_price_krw=price,
        post_status=status,
        comment_count=comment_count,
        comments_summary=comments,
    )


def test_band_active_duplicates_and_terminal_post_status_reconcile(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "phase2b_duplicates.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    sku = skus.create_sku(
        sku_id="sku-band-dedupe",
        content_uid="cnt-band-dedupe",
        sku_code="BAND-DEDUP-01",
        title="폴로 셔츠",
        brand="POLO",
        category="SHIRT",
        size="L",
        base_list_price_krw=25000,
        state=SkuState.LISTED,
    )
    old = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="123_1001",
        remote_url="https://www.band.us/band/123/post/1001",
        listed_price_krw=25000,
        listing_status=ListingStatus.ACTIVE,
        published_at="2026-12-01T09:00:00+09:00",
    )
    newest = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="123_1002",
        remote_url="https://www.band.us/band/123/post/1002",
        listed_price_krw=25000,
        listing_status=ListingStatus.ACTIVE,
        published_at="2026-12-10T09:00:00+09:00",
    )
    repo = BandLedgerRepository(db)
    repo.upsert_posts([_post("1002", title="폴로 셔츠", body="L 사이즈")])
    repo.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code="band",
        remote_pid="123_1002",
        account_id="default",
        remote_url="https://www.band.us/band/123/post/1002",
    )

    first = repo.reconcile_channel_listings()
    assert first["duplicates_delisted"] == 1
    current = {item.listing_id: item for item in listings.list_for_sku(sku.sku_id)}
    assert current[old.listing_id].listing_status == ListingStatus.DELISTED
    assert current[newest.listing_id].listing_status == ListingStatus.ACTIVE
    assert repo.reconcile_channel_listings() == {
        "status_transitions": 0,
        "notice_listings_delisted": 0,
        "duplicates_delisted": 0,
    }

    repo.mark_band_post_sold(band_pid="123_1002", sold_price_krw=22000)
    sold = repo.reconcile_channel_listings()
    assert sold["status_transitions"] == 1
    assert listings.get_listing(newest.listing_id).listing_status == ListingStatus.SOLD_HERE

    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE channel_listings SET listing_status = 'ACTIVE' WHERE listing_id = ?;",
            (newest.listing_id,),
        )
        conn.execute(
            "UPDATE band_ledger_posts SET post_status = 'DELETED' WHERE band_pid = '123_1002';"
        )
    assert repo.reconcile_channel_listings()["status_transitions"] == 1
    assert listings.get_listing(newest.listing_id).listing_status == ListingStatus.DELISTED


def test_notice_posts_are_separated_and_excluded_from_store_snapshot(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "phase2b_notice.db")
    skus = SkuRepository(db)
    sku = skus.create_sku(
        sku_id="sku-notice-link",
        content_uid="cnt-notice-link",
        sku_code="NOTICE-LINK-01",
        title="공지 테스트 SKU",
        brand="UNKNOWN",
        category="OTHER",
        size="Free",
        base_list_price_krw=10000,
        state=SkuState.ANALYZED,
    )
    rows = [
        {
            "post_url": "https://www.band.us/band/123/post/2001",
            "title": "좋은아침입니다 ~~^^",
            "body_text": "좋은아침입니다 ~~^^ 방금 업뎃했어요",
            "list_price_krw": 0,
            "status_label": "",
            "account_id": "default",
        },
        {
            "post_url": "https://www.band.us/band/123/post/2002",
            "title": "66-77가능 상태굿",
            "body_text": "66-77가능 상태굿",
            "list_price_krw": 0,
            "status_label": "",
            "account_id": "default",
        },
        {
            "post_url": "https://www.band.us/band/123/post/2003",
            "title": "마감 안내 5.000원",
            "body_text": "마감했습니다. 상품 가격 5.000원",
            "list_price_krw": 0,
            "status_label": "",
            "account_id": "default",
        },
    ]
    runtime = _BandRuntime(db, rows)
    repo = BandLedgerRepository(db)
    repo.upsert_posts(
        [
            BandLedgerPost(
                band_pid="123_1999",
                post_uid="old-notice",
                post_url="https://www.band.us/band/123/post/1999",
                title="좋은아침입니다 ~~^^",
                body_text="좋은아침입니다 ~~^^",
                list_price_krw=0,
                post_status="ACTIVE",
                posted_at="2020-01-01T09:00:00+09:00",
            )
        ]
    )
    # Model an old pre-Phase-2B row that is outside the three-day scan result.
    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE band_ledger_posts SET post_status = 'ACTIVE' WHERE band_pid = '123_1999';"
        )

    with (
        patch(
            "nnos.intelligence.channel_cross_linker.ChannelCrossLinker.reconcile_band_to_skus",
            return_value={},
        ),
        patch(
            "nnos.services.core_sync_orchestrator.CoreSyncOrchestrator.reconcile_band_sold_to_os",
            return_value=0,
        ),
    ):
        import_result = runtime.import_band_30d_ledger(days=3)

    posts = {post.title: post for post in repo.list_posts(days=30)}
    assert posts["좋은아침입니다 ~~^^"].post_status == "NOTICE"
    assert posts["66-77가능 상태굿"].post_status == "ACTIVE"
    assert posts["마감 안내 5.000원"].post_status == "ACTIVE"
    assert import_result["notice_posts"] == 1
    assert repo.get_post("123_1999").post_status == "NOTICE"

    repo.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code="band",
        remote_pid="123_2001",
        account_id="default",
        remote_url="https://www.band.us/band/123/post/2001",
    )
    notice_listing = ListingRepository(db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="123_2001",
        remote_url="https://www.band.us/band/123/post/2001",
        listed_price_krw=0,
        listing_status=ListingStatus.ACTIVE,
    )
    assert repo.reconcile_channel_listings()["notice_listings_delisted"] == 1
    assert (
        ListingRepository(db).get_listing(notice_listing.listing_id).listing_status
        == ListingStatus.DELISTED
    )
    with db.read_connection() as conn:
        snapshot = read_store_snapshot(conn)
    assert snapshot.band_active == 2
    assert snapshot.band_only == 0


def test_comment_buyer_sale_promotion_and_band_scan_mutation(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "phase2b_sold.db")
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    sku = skus.create_sku(
        sku_id="sku-band-sold",
        content_uid="cnt-band-sold",
        sku_code="BAND-SOLD-01",
        title="폴로 옥스포드 셔츠",
        brand="POLO",
        category="SHIRT",
        size="L",
        base_list_price_krw=45000,
        state=SkuState.LISTED,
    )
    listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="bj-45001",
        listed_price_krw=45000,
        listing_status=ListingStatus.ACTIVE,
    )
    band_listing = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="123_3001",
        remote_url="https://www.band.us/band/123/post/3001",
        listed_price_krw=45000,
        listing_status=ListingStatus.ACTIVE,
    )
    rows = [
        {
            "post_url": "https://www.band.us/band/123/post/3001",
            "title": "폴로 옥스포드 셔츠",
            "body_text": "L 사이즈 폴로 옥스포드 셔츠",
            "list_price_krw": 45000,
            "sold_price_krw": 42000,
            "status_label": "낙찰 확정",
            "comment_count": 2,
            "comments_summary": "다미네계정1: 확인했습니다\nbuyerone: 구매합니다",
            "winning_or_last_comment": "buyerone: 구매합니다",
            "account_id": "default",
        }
    ]
    runtime = _BandRuntime(db, rows)
    repo = BandLedgerRepository(db)
    repo.upsert_cross_link(
        sku_id=sku.sku_id,
        channel_code="band",
        remote_pid="123_3001",
        account_id="default",
        remote_url="https://www.band.us/band/123/post/3001",
    )

    def link_known_post(*, days: int) -> dict[str, int]:
        repo.upsert_cross_link(
            sku_id=sku.sku_id,
            channel_code="band",
            remote_pid="123_3001",
            account_id="default",
            remote_url="https://www.band.us/band/123/post/3001",
        )
        return {"linked_1to1": 1, "created_listings": 0}

    bus_runtime = runtime
    daemon = HeadlessHubDaemon(
        runtimes={"ninety_nine": bus_runtime},
        engines={"ninety_nine": SimpleNamespace()},
        tick_interval_sec=60.0,
    )
    with (
        daemon.event_bus.subscribe() as queue,
        patch(
            "nnos.intelligence.channel_cross_linker.ChannelCrossLinker.reconcile_band_to_skus",
            side_effect=link_known_post,
        ),
    ):
        daemon.start_band_scan("ninety_nine", mode="incremental", days=3)
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if daemon.get_band_scan_status("ninety_nine")["status"] == "COMPLETED":
                break
            time.sleep(0.02)
        assert daemon.get_band_scan_status("ninety_nine")["status"] == "COMPLETED"
        result = daemon.get_band_scan_status("ninety_nine")
        assert result["ssot_reconcile"]["status_transitions"] in {0, 1}
        mutation_events = []
        while not queue.empty():
            mutation_events.append(queue.get_nowait())

    sold_post = BandLedgerRepository(db).get_post("123_3001")
    assert sold_post is not None
    assert sold_post.buyer_name == "buyerone"
    assert SkuRepository(db).get_sku(sku.sku_id).state == SkuState.SOLD
    assert listings.get_listing(band_listing.listing_id).listing_status == ListingStatus.SOLD_HERE
    assert any(
        event.event_type == "ledger_changed"
        and event.payload.get("action") == "band_scan_incremental"
        for event in mutation_events
    )
    sold_sku = SkuRepository(db).get_sku(sku.sku_id)
    assert bool(sold_sku.attributes.get("bunjang_hidden"))

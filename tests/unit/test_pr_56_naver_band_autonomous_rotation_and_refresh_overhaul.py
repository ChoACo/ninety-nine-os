"""Unit tests for PR-56: Naver Band autonomous 60-item rotation and UI refresh fixes."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from nnos.domain.band_rotation_planner import (
    assign_two_account_slots,
    classify_rotation_slot,
    inspect_band_listings_for_rotation,
    interleave_rotation_batch,
    is_sku_marked_sold_in_attributes,
)
from nnos.domain.entities import (
    KST,
    ChannelListing,
    Sku,
    kst_now,
)
from nnos.domain.enums import (
    BandRotationStatus,
    ChannelCode,
    GenderTarget,
    ListingStatus,
    SkuState,
)
from nnos.ledger.band_ledger_repo import BandLedgerPost, BandLedgerRepository
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_models import CashflowPolicy
from nnos.services.cashflow_service import CashflowService


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "ledger.sqlite3")
    db.migrate()
    return db


def _insert_sku(
    db: LedgerDatabase,
    sku_id: str,
    *,
    brand: str = "Nike",
    category: str = "상의/티셔츠",
    gender: GenderTarget = GenderTarget.MEN,
    size: str = "100",
    state: SkuState = SkuState.LISTED,
    base_price: int = 19000,
    band_price: int | None = 5000,
    attributes: dict[str, object] | None = None,
) -> Sku:
    created = (kst_now() - timedelta(days=20)).isoformat()
    sku = SkuRepository(db).create_sku(
        sku_id=sku_id,
        sku_code=sku_id.upper(),
        content_uid=f"uid_{sku_id}",
        state=state,
        title=f"[{size}] {brand} {category} {sku_id}",
        brand=brand,
        category=category,
        gender_target=gender,
        size=size,
        condition_grade="A",
        base_list_price_krw=base_price,
        band_list_price_krw=band_price,
        attributes=dict(attributes or {}),
        final_sold_price=5000 if state is SkuState.SOLD else None,
        sold_channel=ChannelCode.BAND if state is SkuState.SOLD else None,
        sourced_at=created,
    )
    return sku


def _insert_band_listing(
    db: LedgerDatabase,
    sku_id: str,
    *,
    status: ListingStatus,
    scheduled_for_kst: str | None = None,
    remote_id: str | None = "band_post_1",
    updated_at: datetime | None = None,
) -> None:
    payload: dict[str, object] = {}
    if scheduled_for_kst is not None:
        payload["scheduled_for_kst"] = scheduled_for_kst
    listing = ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5000,
        listing_status=status,
        remote_listing_id=remote_id,
        channel_payload=payload,
    )
    if updated_at is not None:
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE channel_listings SET updated_at = ?, published_at = ? "
                "WHERE listing_id = ?;",
                (updated_at.isoformat(), updated_at.isoformat(), listing.listing_id),
            )


def test_past_band_active_and_expired_reserved_rotate_cleanly() -> None:
    now_kst = datetime(2026, 12, 13, 14, 0, tzinfo=KST)
    past_active = ChannelListing(
        listing_id="lst_past_active",
        sku_id="sku_1",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="104718",
        channel_payload={},
        updated_at=(now_kst - timedelta(days=9)).isoformat(),
    )
    expired_reserved = ChannelListing(
        listing_id="lst_expired_res",
        sku_id="sku_2",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="104719",
        channel_payload={"scheduled_for_kst": "2026-12-10T10:00:00+09:00"},
        updated_at=(now_kst - timedelta(days=4)).isoformat(),
    )
    future_reserved = ChannelListing(
        listing_id="lst_future_res",
        sku_id="sku_3",
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="104720",
        channel_payload={"scheduled_for_kst": "2026-12-14T10:00:00+09:00"},
        updated_at=(now_kst - timedelta(hours=1)).isoformat(),
    )

    state_active = inspect_band_listings_for_rotation([past_active], now_kst=now_kst)
    assert state_active.has_active_future_reservation is False
    assert state_active.past_post_count == 1
    assert state_active.latest_posted_at is not None

    state_expired = inspect_band_listings_for_rotation(
        [expired_reserved], now_kst=now_kst
    )
    assert state_expired.has_active_future_reservation is False
    assert state_expired.past_post_count == 1

    state_future = inspect_band_listings_for_rotation(
        [future_reserved], now_kst=now_kst
    )
    assert state_future.has_active_future_reservation is True
    assert state_future.active_reservation_scheduled_at is not None

    slot_active = classify_rotation_slot(
        exposure_count=state_active.past_post_count,
        last_posted_at=state_active.latest_posted_at,
        has_active_future_reservation=state_active.has_active_future_reservation,
        active_reservation_at=state_active.active_reservation_scheduled_at,
        now_kst=now_kst,
    )
    assert slot_active.selectable is True
    assert slot_active.tier == 1
    assert "재순환" in slot_active.status_label

    slot_future = classify_rotation_slot(
        exposure_count=0,
        last_posted_at=None,
        has_active_future_reservation=state_future.has_active_future_reservation,
        active_reservation_at=state_future.active_reservation_scheduled_at,
        now_kst=now_kst,
    )
    assert slot_future.selectable is False
    assert slot_future.tier == 9
    assert slot_future.status_label == "예약중 (12-14 10:00)"


def test_zero_leak_sold_exclusion_across_all_six_sources(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    now_kst = datetime(2026, 12, 13, 14, 0, tzinfo=KST)

    # 1 healthy SKU
    _insert_sku(db, "sku_ok", brand="Polo")

    # Source 1: skus.state == SOLD
    _insert_sku(db, "sku_sold_state", state=SkuState.SOLD)

    # Source 2: channel_listings.listing_status == SOLD (even if skus.state == LISTED)
    _insert_sku(db, "sku_sold_listing", state=SkuState.LISTED)
    _insert_band_listing(
        db,
        "sku_sold_listing",
        status=ListingStatus.SOLD_HERE,
        updated_at=now_kst - timedelta(days=1),
    )

    # Source 3: band_rotation_state.rotation_status == SOLD
    _insert_sku(db, "sku_sold_rotation", state=SkuState.LISTED)
    BandRotationRepository(db).create_rotation(
        "sku_sold_rotation",
        rotation_status=BandRotationStatus.SOLD,
        exposure_count=1,
        last_posted_at=(now_kst - timedelta(days=2)).isoformat(),
        next_account_slot="slot2",
    )

    # Source 4: band_ledger_posts.post_status == SOLD joined via cross_channel_links
    _insert_sku(db, "sku_sold_ledger", state=SkuState.LISTED)
    BandLedgerRepository(db).upsert_posts(
        [
            BandLedgerPost(
                band_pid="999001",
                post_uid="uid_999001",
                account_id="default",
                post_url="https://band.us/band/123/post/999001",
                title="[100] Sold Ledger Item",
                post_status="SOLD",
                list_price_krw=5000,
                sold_price_krw=5000,
                posted_at=(now_kst - timedelta(days=1)).isoformat(),
            )
        ]
    )
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO cross_channel_links (
                link_id, sku_id, channel_code, remote_pid, account_id,
                remote_url, match_status, confidence, match_rationale, verified_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "lnk_sold_1",
                "sku_sold_ledger",
                "band",
                "999001",
                "default",
                "https://band.us/band/123/post/999001",
                "CONFIRMED",
                1.0,
                "URL",
                now_kst.isoformat(),
            ),
        )

    # Source 5: band_market_posts.is_sold == 1
    _insert_sku(db, "sku_sold_market", state=SkuState.LISTED)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO band_market_posts (
                post_uid, band_id, account_id, is_own_post, post_url, posted_at,
                body_text, list_price_krw, is_sold, sold_price_krw, scraped_at, sku_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                "bmp_sold_1",
                "123",
                "default",
                1,
                "https://band.us/band/123/post/999002",
                (now_kst - timedelta(days=1)).isoformat(),
                "[100] Sold Market Item",
                5000,
                1,
                5000,
                now_kst.isoformat(),
                "sku_sold_market",
            ),
        )

    # Source 6: sku.attributes sold markers
    _insert_sku(
        db,
        "sku_sold_attr",
        state=SkuState.LISTED,
        attributes={"bunjang_hidden_reason": "밴드 판매완료 (자동숨김)"},
    )
    assert is_sku_marked_sold_in_attributes({"sale_status": "SOLD"}) is True
    assert is_sku_marked_sold_in_attributes({"band_sold": True}) is True
    assert is_sku_marked_sold_in_attributes({"sale_status": "ACTIVE"}) is False

    service = CashflowService(db)
    pool = service.list_band_rotation_pool(CashflowPolicy(exclude_new_sourcing=False))
    pool_ids = {item.sku_id for item in pool}
    assert pool_ids == {"sku_ok"}

    # Even if forced directly into enqueue_band_channeling_reservations, SOLD SKUs are blocked
    result = service.enqueue_band_channeling_reservations(
        [
            "sku_ok",
            "sku_sold_state",
            "sku_sold_listing",
            "sku_sold_rotation",
            "sku_sold_ledger",
            "sku_sold_market",
            "sku_sold_attr",
        ],
        policy=CashflowPolicy(exclude_new_sourcing=False),
        direct_shell=True,
    )
    assert result["queued_count"] == 1
    assert result["queued"][0]["sku_id"] == "sku_ok"
    assert len(result["blocked"]) >= 5


def test_autonomous_60_item_daily_rotation_fills_and_splits_30_plus_30(
    tmp_path: Path,
) -> None:
    db = _make_db(tmp_path)
    now_kst = datetime.now(KST).replace(microsecond=0)
    rot_repo = BandRotationRepository(db)

    # 15 Tier 0 (brand-new)
    for i in range(15):
        _insert_sku(
            db,
            f"sku_new_{i:02d}",
            brand=f"BrandA{i % 5}",
            category="상의/티셔츠",
        )

    # 20 Tier 1 (posted 8 days ago -> cooled down, ready to re-rotate!)
    for i in range(20):
        sku_id = f"sku_t1_{i:02d}"
        _insert_sku(db, sku_id, brand=f"BrandB{i % 5}", category="하의/팬츠")
        _insert_band_listing(
            db,
            sku_id,
            status=ListingStatus.ACTIVE,
            remote_id=f"old_active_{i}",
            updated_at=now_kst - timedelta(days=8),
        )
        rot_repo.create_rotation(
            sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            exposure_count=1,
            last_posted_at=(now_kst - timedelta(days=8)).isoformat(),
            next_account_slot="slot2" if i % 2 == 0 else "default",
        )

    # 15 Tier 2 (posted 4 days ago -> medium fill)
    for i in range(15):
        sku_id = f"sku_t2_{i:02d}"
        _insert_sku(db, sku_id, brand=f"BrandC{i % 5}", category="아우터/자켓")
        rot_repo.create_rotation(
            sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            exposure_count=1,
            last_posted_at=(now_kst - timedelta(days=4)).isoformat(),
            next_account_slot="slot2",
        )

    # 15 Tier 3 (posted 2 days ago -> 60-item fill)
    for i in range(15):
        sku_id = f"sku_t3_{i:02d}"
        _insert_sku(db, sku_id, brand=f"BrandD{i % 5}", category="원피스")
        rot_repo.create_rotation(
            sku_id,
            rotation_status=BandRotationStatus.ELIGIBLE,
            exposure_count=2,
            last_posted_at=(now_kst - timedelta(days=2)).isoformat(),
            next_account_slot="default",
        )

    # 5 Active future reservations (must NOT be selectable and must sort to the end)
    future_ts = (now_kst + timedelta(hours=6)).isoformat()
    for i in range(5):
        sku_id = f"sku_fut_{i:02d}"
        _insert_sku(db, sku_id, brand="LockedBrand")
        _insert_band_listing(
            db,
            sku_id,
            status=ListingStatus.RESERVED,
            scheduled_for_kst=future_ts,
            remote_id=f"fut_{i}",
            updated_at=now_kst,
        )

    service = CashflowService(db)
    pool = service.list_band_rotation_pool(CashflowPolicy(exclude_new_sourcing=False))
    assert len(pool) == 70

    top60 = pool[:60]
    assert all(item.band_selectable for item in top60)
    assert sum(1 for item in top60 if item.band_planned_account == "계정1") == 30
    assert sum(1 for item in top60 if item.band_planned_account == "계정2") == 30

    # All 15 Tier 0 + 20 Tier 1 + 15 Tier 2 must be inside top 60, plus 10 from Tier 3
    top60_ids = {item.sku_id for item in top60}
    assert sum(1 for sid in top60_ids if sid.startswith("sku_new_")) == 15
    assert sum(1 for sid in top60_ids if sid.startswith("sku_t1_")) == 20
    assert sum(1 for sid in top60_ids if sid.startswith("sku_t2_")) == 15
    assert sum(1 for sid in top60_ids if sid.startswith("sku_t3_")) == 10

    # Future reserved items are at the bottom and unselectable
    tail5 = pool[-5:]
    assert all(not item.band_selectable for item in tail5)
    assert all(item.sku_id.startswith("sku_fut_") for item in tail5)
    assert all(item.band_rotation_status.startswith("예약중") for item in tail5)

    # Enqueueing the top 60 batch queues 30 default + 30 slot2 cleanly
    res = service.enqueue_band_channeling_reservations(
        top60,
        policy=CashflowPolicy(exclude_new_sourcing=False),
        direct_shell=True,
    )
    assert res["queued_count"] == 60
    queued_slots = [row["account_id"] for row in res["queued"]]
    assert queued_slots.count("default") == 30
    assert queued_slots.count("slot2") == 30


def test_interleave_and_two_account_slot_helpers() -> None:
    items = [
        ("a1", "Nike", "상의", "남성", "default"),
        ("a2", "Nike", "상의", "남성", "default"),
        ("b1", "Adidas", "하의", "여성", "slot2"),
        ("b2", "Adidas", "하의", "여성", "slot2"),
    ]
    interleaved = interleave_rotation_batch(
        items, key_fn=lambda row: (row[1], row[2], row[3]), max_count=4
    )
    assert interleaved[0][1] != interleaved[1][1]

    assigned = assign_two_account_slots(
        interleaved, preferred_slot_fn=lambda row: row[4], per_account=2
    )
    slots = [slot for _, slot in assigned]
    assert slots.count("default") == 2
    assert slots.count("slot2") == 2


def test_ui_refresh_counters_and_progress_wiring_guards() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "nnos" / "hud" / "views"

    native_src = (root / "band_native_inventory_panel.py").read_text(encoding="utf-8")
    assert "self.summary_label" not in native_src
    assert "self.count_label.setText" in native_src

    band_tab_src = (root / "inventory_matrix_band_tab.py").read_text(encoding="utf-8")
    assert 'len(getattr(self, "_band_all_rows", ()))' in band_tab_src
    assert 'r.get("matched_sku_id")' in band_tab_src

    cf_src = (root / "cashflow_liquidation_view.py").read_text(encoding="utf-8")
    assert 'QPushButton("🎯 오늘 60벌 자동 편성")' in cf_src
    assert 'QCheckBox("오늘 작업 60벌만 보기")' in cf_src
    assert "progress_callback=report" in cf_src
    assert 'band_rotation_status != "예약중"' not in cf_src
    assert 'band_rotation_status == "예약중"' not in cf_src

    studio_src = (root / "band_studio_view.py").read_text(encoding="utf-8")
    assert "_sold_or_unavailable_sku_ids" in studio_src

"""Regression tests for Legacy OS Band rotation, pricing recovery, and LAN access check."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from nnos.domain.entities import KST, Sku
from nnos.domain.enums import (
    ChannelCode,
    GenderTarget,
    ListingStatus,
    SkuState,
)
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.mobile_rotation_repo import list_bunjang_rotation_candidates
from nnos.ledger.sku_repo import SkuRepository
from nnos.services.cashflow_models import CashflowPolicy, _compute_band_price_krw
from nnos.services.cashflow_service import CashflowService
from nnos.v3_server.routers.legacy_compat import compat_access_check


def _make_db(tmp_path: Path) -> LedgerDatabase:
    return LedgerDatabase(tmp_path / "nnos.sqlite3", auto_migrate=True)


def _seed_sku(
    skus: SkuRepository,
    *,
    sku_id: str,
    title: str,
    brand: str = "POLO",
    category: str = "니트",
    gender: GenderTarget = GenderTarget.MEN,
    state: SkuState = SkuState.LISTED,
    base_price: int = 38_000,
    band_price: int = 0,
    attributes: dict | None = None,
) -> Sku:
    return skus.create_sku(
        sku_id=sku_id,
        sku_code=sku_id.upper(),
        content_uid=sku_id,
        state=state,
        title=title,
        brand=brand,
        size="L",
        category=category,
        gender_target=gender,
        base_list_price_krw=base_price,
        band_list_price_krw=band_price,
        attributes=attributes or {},
    )


def test_legacy_band_pricing_bounds_and_override_preservation(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)

    men_padding = _seed_sku(
        skus,
        sku_id="sku-men-pad",
        title="나이키 덕다운 패딩 점퍼",
        category="패딩",
        gender=GenderTarget.MEN,
        base_price=42_000,
    )
    women_tee = _seed_sku(
        skus,
        sku_id="sku-women-tee",
        title="자라 베이직 니트",
        category="니트",
        gender=GenderTarget.WOMEN,
        base_price=18_000,
    )
    for sku in (men_padding, women_tee):
        listings.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id=f"bj-{sku.sku_id}",
            listed_price_krw=sku.base_list_price_krw,
            listing_status=ListingStatus.ACTIVE,
        )

    policy = CashflowPolicy()
    men_pad_price = _compute_band_price_krw(
        men_padding, "MAINSTREAM", 42_000, 0, policy
    )
    men_pad_under40k = _compute_band_price_krw(
        men_padding, "MAINSTREAM", 35_000, 0, policy
    )
    women_tee_price = _compute_band_price_krw(
        women_tee, "NON_MAINSTREAM", 18_000, 0, policy
    )
    assert men_pad_price == 21_000  # >=40k: 50% AI markdown
    assert men_pad_under40k == 10_000  # <40k padding base
    assert women_tee_price == 5_000  # <40k normal base

    # Stale high-price SKUs must apply 30%~80% AI markdown floored at base price
    stale_45d = _compute_band_price_krw(
        women_tee, "MAINSTREAM", 42_000, 0, policy, age_days=45
    )
    assert 8_000 <= stale_45d <= 21_000

    stale_95d_pad = _compute_band_price_krw(
        men_padding, "NON_MAINSTREAM", 100_000, 0, policy, age_days=95, exposure_count=2
    )
    assert 20_000 <= stale_95d_pad <= 30_000

    # Explicit override and schedule_date with zero interval must use exact start_time
    from nnos.domain.entities import kst_now

    svc = CashflowService(db)
    now = kst_now().replace(hour=9, minute=0, second=0, microsecond=0)
    target_sched_date = (now.date() + timedelta(days=7)).isoformat()
    res = svc.enqueue_band_channeling_reservations(
        [men_padding.sku_id, women_tee.sku_id],
        policy=CashflowPolicy(
            band_accounts=("default",),
            band_start_hour_kst=11,
            band_start_minute_kst=20,
            band_interval_minutes=0,
            band_schedule_date_kst=target_sched_date,
            band_price_override_krw=13_000,
        ),
        now_kst=now,
        direct_shell=True,
        allow_excluded=True,
    )
    assert res["queued_count"] == 2
    assert [q["price_krw"] for q in res["queued"]] == [13_000, 13_000]
    assert [q["scheduled_for_kst"] for q in res["queued"]] == [
        f"{target_sched_date}T11:20:00+09:00",
        f"{target_sched_date}T11:20:00+09:00",
    ]
    assert skus.get_sku(men_padding.sku_id).band_list_price_krw == 13_000
    assert skus.get_sku(women_tee.sku_id).band_list_price_krw == 13_000


def test_rotation_recycling_sold_guards_and_unlisted_toggle(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    skus = SkuRepository(db)
    listings = ListingRepository(db)
    now = datetime(2026, 12, 18, 12, 0, tzinfo=KST)

    # 1. Recycled item: Band ACTIVE 10 days ago -> Tier 1 (selectable=True)
    recycled = _seed_sku(
        skus,
        sku_id="sku-recycled",
        title="폴로 랄프로렌 셔츠",
        base_price=28_000,
    )
    listings.create_listing(
        sku_id=recycled.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="bj-recycled",
        listed_price_krw=28_000,
        listing_status=ListingStatus.ACTIVE,
    )
    listings.create_listing(
        sku_id=recycled.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id="band-old-1",
        listed_price_krw=10_000,
        listing_status=ListingStatus.ACTIVE,
        published_at=(now - timedelta(days=10)).isoformat(timespec="seconds"),
    )

    # 2. Future reserved item -> Tier 9 (selectable=False)
    reserved = _seed_sku(
        skus,
        sku_id="sku-reserved",
        title="빈폴 가디건",
        base_price=25_000,
    )
    listings.create_listing(
        sku_id=reserved.sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        remote_listing_id="bj-reserved",
        listed_price_krw=25_000,
        listing_status=ListingStatus.ACTIVE,
    )
    listings.create_listing(
        sku_id=reserved.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=8_000,
        listing_status=ListingStatus.RESERVED,
        channel_payload={
            "scheduled_for_kst": (now + timedelta(days=1)).isoformat(timespec="seconds")
        },
    )

    # 3. Sold via attributes_json -> must be excluded by 6-source sold guard
    _seed_sku(
        skus,
        sku_id="sku-attr-sold",
        title="판매완료 숨김 상품",
        base_price=20_000,
        attributes={"sold": True},
    )

    # 4. Unlisted Bunjang (ANALYZED, no Bunjang listing) -> only returned when include_unlisted=True
    _seed_sku(
        skus,
        sku_id="sku-unlisted",
        title="번장 미등록 신상 자켓",
        state=SkuState.ANALYZED,
        base_price=30_000,
    )

    res_with_unlisted = list_bunjang_rotation_candidates(
        db,
        store_id="ninety_nine",
        sort_by="tier",
        include_unlisted=True,
        captured_at=now,
    )
    by_id = {it["sku_id"]: it for it in res_with_unlisted["items"]}
    assert "sku-attr-sold" not in by_id
    assert "sku-unlisted" in by_id
    assert by_id["sku-unlisted"]["rotation_tier"] == 0
    assert by_id["sku-unlisted"]["selectable"] is True

    assert "sku-recycled" in by_id
    assert by_id["sku-recycled"]["rotation_tier"] == 1
    assert by_id["sku-recycled"]["selectable"] is True
    assert "재순환" in by_id["sku-recycled"]["rotation_status_label"]

    assert "sku-reserved" in by_id
    assert by_id["sku-reserved"]["rotation_tier"] == 9
    assert by_id["sku-reserved"]["selectable"] is False

    res_bunjang_only = list_bunjang_rotation_candidates(
        db,
        store_id="ninety_nine",
        sort_by="tier",
        include_unlisted=False,
        captured_at=now,
    )
    only_ids = {it["sku_id"] for it in res_bunjang_only["items"]}
    assert "sku-unlisted" not in only_ids
    assert "sku-recycled" in only_ids


def test_access_check_lan_vs_external_ip() -> None:
    def _req(client_host: str, headers: dict[str, str]):
        return SimpleNamespace(client=SimpleNamespace(host=client_host), headers=headers)

    lan_data = compat_access_check(_req("127.0.0.1", {"cf-connecting-ip": "192.168.219.103"}))
    assert lan_data["web_allowed"] is True
    assert lan_data["prefer_lan"] is False
    assert lan_data["lan_origin"] == ""
    assert lan_data["canonical_origin"] == "https://os.ninety-nine-vintage.store"

    wan_home_data = compat_access_check(_req("127.0.0.1", {"cf-connecting-ip": "112.150.97.68"}))
    assert wan_home_data["web_allowed"] is True
    assert wan_home_data["prefer_lan"] is False

    ext_data = compat_access_check(_req("127.0.0.1", {"cf-connecting-ip": "8.8.8.8"}))
    assert ext_data["web_allowed"] is False
    assert ext_data["prefer_lan"] is False

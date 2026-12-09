"""PR-21.0 tests for tiered urgent-sale liquidation and Band reservation rules."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.bootstrap import NnosRuntime
from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.app import MissionControlWindow
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import (
    SAME_DAY_TAG,
    URGENT_SALE_NOTICE,
    CashflowPolicy,
    CashflowService,
)


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    app = QApplication.instance() or QApplication(["nnos-cashflow-tests"])
    return app  # type: ignore[return-value]


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "cashflow-test.sqlite3")
    yield db
    db.close()


def _create_sku(
    db: LedgerDatabase,
    suffix: str,
    *,
    title: str | None = None,
    description: str | None = None,
    brand: str = "테스트",
    size: str = "M",
    category: str = "자켓",
    sourcing_cost_krw: int = 20_000,
    base_list_price_krw: int = 50_000,
    attributes: dict[str, object] | None = None,
    sourced_at: str | None = None,
) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-CF-{suffix}",
        content_uid=f"cashflow-content-{suffix}",
        title=title or f"급매 상품 {suffix}",
        brand=brand,
        size=size,
        category=category,
        sourcing_cost_krw=sourcing_cost_krw,
        base_list_price_krw=base_list_price_krw,
        band_list_price_krw=base_list_price_krw,
    )
    skus = SkuRepository(db)
    fields: dict[str, object] = {}
    if description is not None:
        fields["description"] = description
    if attributes is not None:
        fields["attributes"] = dict(attributes)
    if fields:
        skus.update_sku(
            sku.sku_id,
            expected_lock_version=sku.lock_version,
            **fields,
        )
    if sourced_at is not None:
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET sourced_at = ? WHERE sku_id = ?;",
                (sourced_at, sku.sku_id),
            )
    return sku.sku_id


def test_cutoff_excludes_new_sourcing_and_manual_exclusions(
    ledger_db: LedgerDatabase,
) -> None:
    old_id = _create_sku(
        ledger_db,
        "old",
        sourced_at="2026-01-15T09:00:00+09:00",
    )
    new_id = _create_sku(
        ledger_db,
        "new",
        sourced_at="2026-07-01T09:00:00+09:00",
    )
    manual_id = _create_sku(
        ledger_db,
        "manual",
        attributes={"cashflow_excluded": True},
        sourced_at="2026-01-15T09:00:00+09:00",
    )

    service = CashflowService(ledger_db)
    candidates = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(cutoff_date_kst="2026-06-01")
    )
    candidate_ids = {item.sku_id for item in candidates}

    assert old_id in candidate_ids
    assert new_id not in candidate_ids
    assert manual_id not in candidate_ids


def test_tier_discounts_are_applied_per_market_tier(
    ledger_db: LedgerDatabase,
) -> None:
    high_id = _create_sku(
        ledger_db,
        "high",
        attributes={"market_tier": "HIGH_END", "garment_season": "WINTER"},
    )
    main_id = _create_sku(
        ledger_db,
        "main",
        attributes={"market_tier": "MAINSTREAM", "garment_season": "SPRING_FALL"},
    )
    low_id = _create_sku(
        ledger_db,
        "low",
        attributes={"market_tier": "NON_MAINSTREAM", "garment_season": "ALL_SEASON"},
    )

    service = CashflowService(ledger_db)
    candidates = {
        item.sku_id: item
        for item in service.list_candidates(
            "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
        )
    }

    high = candidates[high_id]
    main = candidates[main_id]
    low = candidates[low_id]
    assert high.applied_bunjang_discount_pct == 12
    assert main.applied_bunjang_discount_pct == 18
    assert low.applied_bunjang_discount_pct == 25
    assert high.recommended_bunjang_price_krw == 44_000
    assert main.recommended_bunjang_price_krw == 41_000
    assert low.recommended_bunjang_price_krw == 38_000
    assert high.recommended_bunjang_price_krw > main.recommended_bunjang_price_krw
    assert main.recommended_bunjang_price_krw > low.recommended_bunjang_price_krw
    assert high.recommended_band_price_krw == 42_000
    assert all(
        item.recommended_bunjang_price_krw % 1_000 == 0
        for item in candidates.values()
    )


def test_loss_guard_blocks_prices_below_floor(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "guard",
        sourcing_cost_krw=60_000,
        base_list_price_krw=50_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    service = CashflowService(ledger_db)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]
    assert candidate.bunjang_floor_krw == 69_000

    below_floor = replace(
        candidate,
        recommended_bunjang_price_krw=30_000,
    )
    blocked = service.apply_bunjang_urgent_prices([below_floor])
    assert blocked["blocked_count"] == 1
    assert blocked["applied_count"] == 0
    current = SkuRepository(ledger_db).get_sku(sku_id)
    assert current is not None
    assert current.base_list_price_krw == 50_000

    applied = service.apply_bunjang_urgent_prices(
        [below_floor], allow_below_floor=True
    )
    assert applied["applied_count"] == 1
    current = SkuRepository(ledger_db).get_sku(sku_id)
    assert current is not None
    assert current.base_list_price_krw == 30_000


def test_bunjang_backup_restore_dedupes_same_day_tag(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "backup",
        title="오리지널 자켓",
        description="오리지널 설명",
        attributes={"market_tier": "MAINSTREAM"},
    )
    service = CashflowService(ledger_db)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]

    first = service.apply_bunjang_urgent_prices(
        [candidate], add_same_day_tag=True, add_bundle_notice=True
    )
    second = service.apply_bunjang_urgent_prices(
        [candidate], add_same_day_tag=True, add_bundle_notice=True
    )
    assert first["applied_count"] == 1
    assert second["applied_count"] == 1

    skus = SkuRepository(ledger_db)
    boosted = skus.get_sku(sku_id)
    assert boosted is not None
    assert boosted.title.count(SAME_DAY_TAG) == 1
    assert boosted.title.startswith(f"{SAME_DAY_TAG} 오리지널 자켓")
    assert boosted.description.count(URGENT_SALE_NOTICE) == 1
    assert boosted.base_list_price_krw == candidate.recommended_bunjang_price_krw

    restored = service.restore_bunjang_backup_prices([sku_id])
    assert restored["restored_count"] == 1
    back = skus.get_sku(sku_id)
    assert back is not None
    assert back.title == "오리지널 자켓"
    assert back.description == "오리지널 설명"
    assert back.base_list_price_krw == 50_000
    assert back.attributes["bunjang_sync_dirty"] is True


def test_band_reservations_use_two_accounts_and_ten_minute_grid(
    ledger_db: LedgerDatabase,
) -> None:
    ids = [
        _create_sku(
            ledger_db,
            f"band-{index:02d}",
            sourcing_cost_krw=10_000,
            base_list_price_krw=30_000,
            attributes={"market_tier": "NON_MAINSTREAM"},
        )
        for index in range(60)
    ]
    policy = CashflowPolicy(
        exclude_new_sourcing=False,
        band_daily_limit=60,
        band_per_account_limit=30,
        band_accounts=("default", "slot2"),
        band_start_hour_kst=10,
        band_start_minute_kst=0,
        band_interval_minutes=10,
    )
    now_kst = datetime(2026, 12, 9, 9, 0, tzinfo=KST)
    service = CashflowService(ledger_db)

    result = service.enqueue_band_channeling_reservations(
        [*ids, ids[0]],
        policy=policy,
        now_kst=now_kst,
    )
    assert result["queued_count"] == 60
    accounts = Counter(item["account_id"] for item in result["queued"])
    assert accounts == {"default": 30, "slot2": 30}
    assert result["days_span"] == 1
    assert result["band_interval_minutes"] == 10

    for item in result["queued"]:
        scheduled = datetime.fromisoformat(item["scheduled_for_kst"])
        assert scheduled.date().isoformat() == "2026-12-09"
        assert scheduled.minute % 10 == 0
        assert scheduled.hour == 10

    first = result["queued"][0]
    price_text = f"{first['price_krw']:,}".replace(",", ".")
    assert first["body"] == f"M 테스트\n{price_text}"

    duplicate = service.enqueue_band_channeling_reservations(
        ids,
        policy=policy,
        now_kst=now_kst,
    )
    assert duplicate["queued_count"] == 0
    assert len(duplicate["already_channeled"]) == 60

    overflow_id = _create_sku(
        ledger_db,
        "band-overflow",
        sourcing_cost_krw=10_000,
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    overflow = service.enqueue_band_channeling_reservations(
        [overflow_id],
        policy=policy,
        now_kst=now_kst,
    )
    assert overflow["queued_count"] == 1
    assert overflow["queued"][0]["account_id"] == "default"
    scheduled = datetime.fromisoformat(overflow["queued"][0]["scheduled_for_kst"])
    assert scheduled.date().isoformat() == "2026-12-10"
    assert scheduled.hour == 10
    assert scheduled.minute % 10 == 0


def test_one_click_channeling_applies_bunjang_and_queues_band(
    ledger_db: LedgerDatabase,
) -> None:
    ids = [
        _create_sku(
            ledger_db,
            f"one-click-{index}",
            sourcing_cost_krw=15_000,
            base_list_price_krw=40_000,
            attributes={"market_tier": "MAINSTREAM"},
        )
        for index in range(2)
    ]
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db

    result = runtime.execute_full_cashflow_channeling(
        ids,
        push_bunjang=False,
        enqueue_band=True,
        policy=CashflowPolicy(
            exclude_new_sourcing=False,
            band_daily_limit=60,
        ),
    )

    assert result["bunjang_local_applied_count"] == 2
    assert result["bunjang_applied_count"] == 2
    assert result["band_queued_count"] == 2
    assert set(result["skus_changed"]) == set(ids)

    listings = ListingRepository(ledger_db)
    for sku_id in ids:
        band_listings = [
            listing
            for listing in listings.list_for_sku(sku_id)
            if listing.channel_code is ChannelCode.BAND
        ]
        assert len(band_listings) == 1
        assert band_listings[0].listing_status is ListingStatus.RESERVED
        sku = SkuRepository(ledger_db).get_sku(sku_id)
        assert sku is not None
        assert sku.base_list_price_krw == 33_000


def test_offscreen_hud_renders_cashflow_tab_and_switches_sidebar(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "hud",
        attributes={"market_tier": "MAINSTREAM"},
    )
    window = MissionControlWindow(ledger_db)
    try:
        assert window.stack.count() == 8
        assert window.stack.widget(7) is window.cashflow
        assert len(window.nav_buttons) == 6
        assert window.cashflow_nav_button.text() == "🔥 급매 현금화"
        assert window.sidebar_layout.indexOf(window.cashflow_nav_button) == 4
        assert window.cashflow.band_limit_spin.value() == 60
        assert "계정당 30×2" in window.cashflow.band_limit_spin.suffix()
        assert window.cashflow.band_time_edit.time().toString("HH:mm") == "10:00"

        window.cashflow_nav_button.click()
        qapp.processEvents()  # type: ignore[attr-defined]
        assert window.stack.currentWidget() is window.cashflow
        assert window.cashflow.table.rowCount() == 1
        assert window.cashflow.table.item(0, 1).text() == sku_id
        assert window.cashflow_nav_button.property("navActive") is True
    finally:
        window.close()

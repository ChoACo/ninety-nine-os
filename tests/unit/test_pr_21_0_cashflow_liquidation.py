"""Cashflow AI urgent-pricing and Band reservation regression tests."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import QApplication

from nnos.bootstrap import NnosRuntime
from nnos.channels.band.shell_bridge import ShellBandBridge
from nnos.channels.base import SoldSignal
from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.hud.app import MissionControlWindow
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.band_rotation_repo import BandRotationRepository
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import (
    BAND_ALLOWED_PRICES,
    SAME_DAY_TAG,
    URGENT_SALE_NOTICE,
    CashflowPolicy,
    CashflowService,
    _compute_band_price_krw,
    _estimate_garment_weight_kg,
    _is_band_padding_or_coat,
    _round_1000,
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


def test_ai_prices_are_individual_and_tier_caps_are_not_fixed_discounts(
    ledger_db: LedgerDatabase,
) -> None:
    now = datetime(2026, 12, 9, 12, tzinfo=KST)
    high_id = _create_sku(
        ledger_db,
        "high",
        attributes={
            "market_tier": "HIGH_END",
            "season_status": "PEAK",
            "bunjang_views": 100,
            "bunjang_likes": 3,
        },
        sourced_at=(now - timedelta(days=70)).isoformat(),
    )
    main_id = _create_sku(
        ledger_db,
        "main",
        attributes={
            "market_tier": "MAINSTREAM",
            "season_status": "OFF_SEASON",
            "market_p25_krw": 42_000,
            "bunjang_views": 55,
            "bunjang_likes": 3,
        },
        sourced_at=(now - timedelta(days=34)).isoformat(),
    )
    low_id = _create_sku(
        ledger_db,
        "low",
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "season_status": "SHOULDER",
            "bunjang_views": 20,
            "market_p25_krw": 35_000,
        },
        sourced_at=(now - timedelta(days=20)).isoformat(),
    )

    service = CashflowService(ledger_db, clock=lambda: now)
    candidates = {
        item.sku_id: item
        for item in service.list_candidates(
            "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
        )
    }

    high = candidates[high_id]
    main = candidates[main_id]
    low = candidates[low_id]
    assert high.applied_bunjang_discount_pct <= 18
    assert main.applied_bunjang_discount_pct <= 32
    assert low.applied_bunjang_discount_pct <= 45
    assert len(
        {
            high.recommended_bunjang_price_krw,
            main.recommended_bunjang_price_krw,
            low.recommended_bunjang_price_krw,
        }
    ) == 3
    assert high.recommended_bunjang_price_krw > main.recommended_bunjang_price_krw
    assert low.recommended_bunjang_price_krw > main.recommended_bunjang_price_krw
    assert "찜저항" in main.ai_price_rationale
    assert "역시즌 급매" in main.ai_price_rationale
    assert low.recommended_bunjang_price_krw == 35_000
    assert "시세앵커 35,000원" in low.ai_price_rationale
    assert all(
        item.recommended_bunjang_price_krw % 1_000 == 0
        for item in candidates.values()
    )


def test_age_uses_earliest_of_bunjang_first_listed_and_sourced_dates(
    ledger_db: LedgerDatabase,
) -> None:
    now = datetime(2026, 12, 9, 12, tzinfo=KST)
    sku_id = _create_sku(
        ledger_db,
        "age-earliest",
        attributes={
            "market_tier": "MAINSTREAM",
            "bunjang_registered_at": (now - timedelta(days=40)).isoformat(),
        },
        sourced_at=(now - timedelta(days=4)).isoformat(),
    )
    with ledger_db.write_transaction() as conn:
        conn.execute(
            "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
            ((now - timedelta(days=20)).isoformat(), sku_id),
        )

    candidate = CashflowService(ledger_db, clock=lambda: now).list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]
    assert candidate.age_days == 40
    assert "40일 정체" in candidate.ai_price_rationale


def test_low_exposure_limits_markdown_even_for_old_off_season_stock(
    ledger_db: LedgerDatabase,
) -> None:
    now = datetime(2026, 12, 9, 12, tzinfo=KST)
    sku_id = _create_sku(
        ledger_db,
        "low-exposure",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "season_status": "OFF_SEASON",
            "bunjang_views": 5,
        },
        sourced_at=(now - timedelta(days=100)).isoformat(),
    )
    candidate = CashflowService(ledger_db, clock=lambda: now).list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]
    assert candidate.sku_id == sku_id
    assert candidate.recommended_bunjang_price_krw == 85_000
    assert candidate.applied_bunjang_discount_pct == 15
    assert "노출부족 시세-12~15%" in candidate.ai_price_rationale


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
    assert candidate.bunjang_floor_krw == 70_000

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
    assert "cashflow_bunjang_state" not in back.attributes


def test_bunjang_urgent_price_reuses_original_backup_cost_on_reapply(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "urgent-idempotent",
        title="오리지널 상품명",
        description="오리지널 설명",
        base_list_price_krw=100_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    service = CashflowService(ledger_db)
    policy = CashflowPolicy(exclude_new_sourcing=False)

    original = service.list_candidates("ALL_EXISTING", policy)[0]
    first = service.apply_bunjang_urgent_prices([original])
    first_backup = dict(
        SkuRepository(ledger_db).get_sku(sku_id).attributes["cashflow_backup"]
    )
    after_first = service.list_candidates("ALL_EXISTING", policy)[0]
    second = service.apply_bunjang_urgent_prices([after_first])
    after_second = service.list_candidates("ALL_EXISTING", policy)[0]

    assert first["applied_count"] == second["applied_count"] == 1
    assert after_first.current_price_krw == 100_000
    assert after_second.current_price_krw == 100_000
    assert after_second.recommended_bunjang_price_krw == (
        after_first.recommended_bunjang_price_krw
    )
    boosted = SkuRepository(ledger_db).get_sku(sku_id)
    assert boosted is not None
    assert boosted.base_list_price_krw == after_first.recommended_bunjang_price_krw
    assert boosted.attributes["cashflow_backup"] == first_backup
    assert first_backup["base_list_price_krw"] == 100_000


def test_bunjang_same_day_reapply_does_not_mark_down_twice(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "same-day-rotation",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "season_status": "OFF_SEASON",
            "bunjang_views": 0,
            "bunjang_likes": 0,
        },
    )
    now = [datetime(2026, 12, 10, 10, 0, tzinfo=KST)]
    service = CashflowService(ledger_db, clock=lambda: now[0])
    policy = CashflowPolicy(exclude_new_sourcing=False)
    first_candidate = service.list_candidates("ALL_EXISTING", policy)[0]
    first_price = first_candidate.recommended_bunjang_price_krw
    assert first_price is not None

    first = service.apply_bunjang_urgent_prices([first_candidate], policy=policy)
    same_day_candidate = service.list_candidates("ALL_EXISTING", policy)[0]
    same_day = service.apply_bunjang_urgent_prices(
        [same_day_candidate], policy=policy
    )
    refreshed = service.list_candidates("ALL_EXISTING", policy)[0]
    sku = SkuRepository(ledger_db).get_sku(sku_id)

    assert first["applied_count"] == same_day["applied_count"] == 1
    assert refreshed.recommended_bunjang_price_krw == first_price
    assert "오늘 반영됨" in refreshed.ai_price_rationale
    assert refreshed.unsold_urgent_days == 0
    assert refreshed.urgent_round == 1
    assert sku is not None
    assert sku.base_list_price_krw == first_price
    state = sku.attributes["cashflow_bunjang_state"]
    assert state["first_applied_date"] == "2026-12-10"
    assert state["last_applied_date"] == "2026-12-10"
    assert state["last_applied_price_krw"] == first_price
    assert state["rounds"] == 1


def test_bunjang_unsold_repricing_increases_daily_markdown(
    ledger_db: LedgerDatabase,
) -> None:
    _create_sku(
        ledger_db,
        "daily-rotation",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "season_status": "OFF_SEASON",
            "bunjang_views": 0,
            "bunjang_likes": 0,
        },
    )
    now = [datetime(2026, 12, 10, 10, 0, tzinfo=KST)]
    service = CashflowService(ledger_db, clock=lambda: now[0])
    policy = CashflowPolicy(exclude_new_sourcing=False)
    first = service.list_candidates("ALL_EXISTING", policy)[0]
    service.apply_bunjang_urgent_prices([first], policy=policy)

    now[0] += timedelta(days=1)
    day_one = service.list_candidates("ALL_EXISTING", policy)[0]
    assert day_one.unsold_urgent_days == 1
    assert day_one.recommended_bunjang_price_krw < first.recommended_bunjang_price_krw
    assert "재급매 1일차(추가 -4%p)" in day_one.ai_price_rationale
    service.apply_bunjang_urgent_prices([day_one], policy=policy)

    now[0] += timedelta(days=1)
    day_two = service.list_candidates("ALL_EXISTING", policy)[0]
    assert day_two.unsold_urgent_days == 2
    assert day_two.recommended_bunjang_price_krw < day_one.recommended_bunjang_price_krw
    assert "재급매 2일차(추가 -8%p)" in day_two.ai_price_rationale
    applied = service.apply_bunjang_urgent_prices([day_two], policy=policy)
    sku = SkuRepository(ledger_db).get_sku(day_two.sku_id)
    assert applied["applied_count"] == 1
    assert sku is not None
    assert sku.base_list_price_krw == day_two.recommended_bunjang_price_krw
    assert "price" in sku.attributes["bunjang_dirty_fields"]
    assert sku.attributes["bunjang_sync_dirty"] is True
    assert sku.attributes["cashflow_bunjang_state"]["rounds"] == 3


def test_bunjang_daily_repricing_never_crosses_loss_floor(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "daily-floor",
        sourcing_cost_krw=60_000,
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "MAINSTREAM",
            "season_status": "OFF_SEASON",
            "bunjang_views": 0,
            "bunjang_likes": 0,
        },
    )
    now = [datetime(2026, 12, 10, 10, 0, tzinfo=KST)]
    service = CashflowService(ledger_db, clock=lambda: now[0])
    policy = CashflowPolicy(exclude_new_sourcing=False)
    candidate = service.list_candidates("ALL_EXISTING", policy)[0]
    floor = candidate.bunjang_floor_krw
    service.apply_bunjang_urgent_prices([candidate], policy=policy)

    for days in (1, 2, 30, 60):
        now[0] = datetime(2026, 12, 10, 10, 0, tzinfo=KST) + timedelta(
            days=days
        )
        candidate = service.list_candidates("ALL_EXISTING", policy)[0]
        assert candidate.bunjang_floor_krw == floor
        assert candidate.recommended_bunjang_price_krw is not None
        assert candidate.recommended_bunjang_price_krw >= floor
        service.apply_bunjang_urgent_prices([candidate], policy=policy)

    now[0] += timedelta(days=1)
    final = service.list_candidates("ALL_EXISTING", policy)[0]
    sku = SkuRepository(ledger_db).get_sku(sku_id)
    assert final.recommended_bunjang_price_krw == floor
    assert "최저방어 도달" in final.ai_price_rationale
    assert sku is not None
    assert sku.base_list_price_krw >= floor


def test_bunjang_same_day_title_is_word_trimmed_to_40_characters(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "long-title",
        title="빈티지 울 체크 패턴 오버핏 겨울용 여성 롱 코트 새상품 인기브랜드",
        attributes={"market_tier": "MAINSTREAM"},
    )
    service = CashflowService(ledger_db)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]

    result = service.apply_bunjang_urgent_prices([candidate], add_same_day_tag=True)

    assert result["applied_count"] == 1
    boosted = SkuRepository(ledger_db).get_sku(sku_id)
    assert boosted is not None
    assert boosted.title.startswith(f"{SAME_DAY_TAG} ")
    assert len(boosted.title) <= 40
    assert boosted.title.endswith("새상품")


@pytest.mark.parametrize("mode", ["SHELL", "SAFE_AUCTION", "BUNDLE", "URGENT_SALE"])
def test_band_copy_body_uses_backup_title_and_only_two_lines(
    ledger_db: LedgerDatabase, mode: str
) -> None:
    _create_sku(
        ledger_db,
        f"copy-{mode.lower()}",
        title="[당일발송] [급매] 임시 상품명",
        base_list_price_krw=30_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "cashflow_backup": {
                "title": "[36] BOSS 배색 스트라이프 셔츠 블라우스"
            },
        },
    )
    service = CashflowService(ledger_db)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]

    copied = service.build_band_copy_text([candidate], mode=mode)
    price = (
        candidate.recommended_auction_start_krw
        if mode == "SAFE_AUCTION"
        else candidate.recommended_band_price_krw
    )

    assert copied == (
        "[36] BOSS 배색 스트라이프 셔츠 블라우스\n"
        f"{price:,}"
    )
    assert len(copied.splitlines()) == 2


def test_band_reservations_use_two_accounts_and_ten_minute_grid(
    ledger_db: LedgerDatabase,
) -> None:
    ids = [
        _create_sku(
            ledger_db,
            f"band-{index:02d}",
            title=(
                "[당일발송] [급매] [36] BOSS 배색 스트라이프 셔츠 블라우스"
                if index == 0
                else None
            ),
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
    progress_reports: list[tuple[int, int, str]] = []

    result = service.enqueue_band_channeling_reservations(
        [*ids, ids[0]],
        policy=policy,
        now_kst=now_kst,
        progress_callback=lambda current, total, label: progress_reports.append(
            (current, total, label)
        ),
    )
    assert result["queued_count"] == 60
    assert progress_reports[-1][:2] == (60, 60)
    accounts = Counter(item["account_id"] for item in result["queued"])
    assert accounts == {"default": 30, "slot2": 30}
    assert result["days_span"] == 1
    assert result["band_interval_minutes"] == 10

    for item in result["queued"]:
        scheduled = datetime.fromisoformat(item["scheduled_for_kst"])
        assert scheduled.date().isoformat() == "2026-12-09"
        assert scheduled.minute % 10 == 0
        assert scheduled.hour == 10

    first = next(item for item in result["queued"] if item["sku_id"] == ids[0])
    assert first["body"] == (
        "[36] BOSS 배색 스트라이프 셔츠 블라우스\n"
        f"{first['price_krw']:,}"
    )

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


def test_band_rotation_pool_ignores_cutoff_and_orders_unexposed_candidates(
    ledger_db: LedgerDatabase,
) -> None:
    now = datetime(2026, 12, 10, 9, 0, tzinfo=KST)
    fresh_id = _create_sku(
        ledger_db,
        "rotation-new",
        title="신규 밴드 후보",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
        sourced_at=now.isoformat(),
    )
    one_exposure_id = _create_sku(
        ledger_db,
        "rotation-one",
        title="1회 노출 후보",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
        sourced_at=(now - timedelta(days=60)).isoformat(),
    )
    two_exposures_id = _create_sku(
        ledger_db,
        "rotation-two",
        title="2회 노출 후보",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
        sourced_at=(now - timedelta(days=90)).isoformat(),
    )
    reserved_id = _create_sku(
        ledger_db,
        "rotation-reserved",
        title="예약중 후보",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
        sourced_at=(now - timedelta(days=45)).isoformat(),
    )
    rotations = BandRotationRepository(ledger_db)
    rotations.create_rotation(
        one_exposure_id,
        exposure_count=1,
        last_posted_at=(now - timedelta(days=2)).isoformat(),
    )
    rotations.create_rotation(
        two_exposures_id,
        exposure_count=2,
        last_posted_at=(now - timedelta(days=20)).isoformat(),
    )
    rotations.create_rotation(reserved_id, exposure_count=0)
    ListingRepository(ledger_db).create_listing(
        sku_id=reserved_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=10_000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="remote-reserved-post",
    )
    cutoff = (now - timedelta(days=1)).date().isoformat()
    pool = CashflowService(ledger_db).list_band_rotation_pool(
        CashflowPolicy(cutoff_date_kst=cutoff, exclude_new_sourcing=True),
        now_kst=now,
    )
    by_id = {item.sku_id: item for item in pool}

    assert fresh_id in by_id
    assert [item.sku_id for item in pool] == [
        fresh_id,
        two_exposures_id,
        one_exposure_id,
        reserved_id,
    ]
    assert by_id[fresh_id].band_exposure_count == 0
    assert by_id[fresh_id].band_rotation_status == "신규 대기"
    assert by_id[two_exposures_id].band_rotation_status == "2회 노출 · 20일 경과 (재순환)"
    assert by_id[one_exposure_id].band_rotation_status == "1회 노출 · 2일 경과 (60벌 채움)"
    assert by_id[reserved_id].band_rotation_status == "예약중"


def test_direct_shell_band_batch_uses_fixed_account_slots_and_start_time(
    ledger_db: LedgerDatabase,
) -> None:
    ids = [
        _create_sku(
            ledger_db,
            f"direct-slot-{index:02d}",
            base_list_price_krw=30_000,
            attributes={"market_tier": "NON_MAINSTREAM"},
        )
        for index in range(60)
    ]
    policy = CashflowPolicy(
        exclude_new_sourcing=False,
        band_daily_limit=60,
        band_start_hour_kst=10,
        band_start_minute_kst=0,
    )
    result = CashflowService(ledger_db).enqueue_band_channeling_reservations(
        ids,
        policy=policy,
        now_kst=datetime(2026, 12, 10, 9, 0, tzinfo=KST),
        direct_shell=True,
    )

    assert result["queued_count"] == 60
    queued = result["queued"]
    assert [item["account_id"] for item in queued[:30]] == ["default"] * 30
    assert [item["account_id"] for item in queued[30:]] == ["slot2"] * 30
    assert {
        datetime.fromisoformat(item["scheduled_for_kst"]).strftime("%H:%M")
        for item in queued
    } == {"10:00"}
    assert {
        datetime.fromisoformat(item["scheduled_for_kst"]).date().isoformat()
        for item in queued
    } == {"2026-12-10"}


def test_cashflow_shell_publish_updates_rotation_exposure_and_next_account(
    ledger_db: LedgerDatabase,
    tmp_path: Path,
) -> None:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-CF-rotation-publish",
        content_uid="rotation-publish-content",
        title="예약 완료 밴드 상품",
        brand="브랜드",
        size="M",
        category="상의",
    )
    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=5_000,
        listing_status=ListingStatus.DRAFT,
    )
    rotations = BandRotationRepository(ledger_db)
    rotations.create_rotation(
        sku.sku_id,
        exposure_count=2,
        next_account_slot="default",
    )
    photo_paths = []
    for index in range(3):
        photo = tmp_path / f"rotation-{index}.jpg"
        photo.write_bytes(b"photo")
        photo_paths.append(str(photo))

    class MockPublisher:
        def __init__(self, _session: object) -> None:
            pass

        def run(self, jobs: list[Any], **kwargs: Any) -> dict[str, Any]:
            for job in jobs:
                job.account_id = "default"
                job.post_key = "https://www.band.us/band/1/post/rotation"
                job.status = "완료"
                kwargs["on_completed"](job)
            return {"jobs": jobs}

    class MockBatch:
        def __init__(
            self,
            _store: object,
            _accounts: object,
            _journal: Path,
            *,
            publisher: Any,
            inventory_store: Any,
        ) -> None:
            self.publisher = publisher
            self.inventory_store = inventory_store

        def run(self, jobs: list[Any], **_kwargs: Any) -> dict[str, Any]:
            ledger_publisher = self.publisher(object())
            ledger_publisher.run(jobs, on_completed=lambda _job: None)
            return {"jobs": jobs}

    bridge = ShellBandBridge.__new__(ShellBandBridge)
    bridge.storage = SimpleNamespace(app_root=tmp_path / "app-data")
    bridge.db = ledger_db
    bridge.channel_registry = None
    bridge.accounts_store = SimpleNamespace(
        load=lambda: [
            SimpleNamespace(id="default", enabled=True),
            SimpleNamespace(id="slot2", enabled=True),
        ]
    )
    bridge._batch_factory = MockBatch
    bridge._publisher_factory = MockPublisher
    bridge._photos_for_sku = lambda *_args: (tuple(photo_paths), None)
    bridge._cleanup_staging = lambda *_args: None
    scheduled = (datetime.now(KST) + timedelta(days=2)).replace(
        hour=10, minute=0, second=0, microsecond=0
    )

    report = bridge.publish_cashflow_reservations(
        [
            {
                "sku_id": sku.sku_id,
                "listing_id": listing.listing_id,
                "body": "예약 완료 밴드 상품\n5,000",
                "price_krw": 5_000,
                "scheduled_for_kst": scheduled.isoformat(timespec="seconds"),
            }
        ]
    )
    rotation = rotations.get_rotation(sku.sku_id)

    assert report["queued_count"] == 1
    assert rotation is not None
    assert rotation.exposure_count == 3
    assert rotation.last_posted_at == scheduled.isoformat(timespec="seconds")
    assert rotation.next_account_slot == "slot2"


def test_band_unpublished_reservations_can_be_retried_but_published_ones_dedupe(
    ledger_db: LedgerDatabase,
) -> None:
    retry_reserved_id = _create_sku(
        ledger_db,
        "band-retry-reserved",
        sourcing_cost_krw=10_000,
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    retry_draft_id = _create_sku(
        ledger_db,
        "band-retry-draft",
        sourcing_cost_krw=10_000,
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    published_id = _create_sku(
        ledger_db,
        "band-already-published",
        sourcing_cost_krw=10_000,
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    listings = ListingRepository(ledger_db)
    reserved = listings.create_listing(
        sku_id=retry_reserved_id,
        channel_code=ChannelCode.BAND,
        listed_price_krw=8_000,
        listing_status=ListingStatus.RESERVED,
    )
    draft = listings.create_listing(
        sku_id=retry_draft_id,
        channel_code=ChannelCode.BAND,
        listed_price_krw=8_000,
        listing_status=ListingStatus.DRAFT,
        remote_listing_id="  ",
    )
    published = listings.create_listing(
        sku_id=published_id,
        channel_code=ChannelCode.BAND,
        listed_price_krw=8_000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="band-post-complete",
    )
    service = CashflowService(ledger_db)

    assert service._band_channeled_sku_ids(
        [retry_reserved_id, retry_draft_id, published_id]
    ) == {published_id}

    result = service.enqueue_band_channeling_reservations(
        [retry_reserved_id, retry_draft_id, published_id],
        policy=CashflowPolicy(exclude_new_sourcing=False),
        now_kst=datetime(2026, 12, 9, 9, 0, tzinfo=KST),
        direct_shell=True,
    )

    assert result["queued_count"] == 2
    assert result["already_channeled"] == [published_id]
    assert {item["sku_id"] for item in result["queued"]} == {
        retry_reserved_id,
        retry_draft_id,
    }
    for listing in (reserved, draft):
        refreshed = listings.get_listing(listing.listing_id)
        assert refreshed is not None
        assert refreshed.listing_status is listing.listing_status
        assert not (refreshed.remote_listing_id or "").strip()
        assert sum(
            item.channel_code is ChannelCode.BAND
            for item in listings.list_for_sku(listing.sku_id)
        ) == 1
    assert published is not None


def test_band_reservations_accept_progress_callback(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "band-progress-callback",
        sourcing_cost_krw=10_000,
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    progress_reports: list[tuple[int, int, str]] = []

    result = CashflowService(ledger_db).enqueue_band_channeling_reservations(
        [sku_id],
        policy=CashflowPolicy(exclude_new_sourcing=False),
        now_kst=datetime(2026, 12, 9, 9, 0, tzinfo=KST),
        progress_callback=lambda current, total, label: progress_reports.append(
            (current, total, label)
        ),
    )

    assert result["queued_count"] == 1
    assert progress_reports
    assert progress_reports[-1][:2] == (1, 1)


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
            sourced_at=(datetime.now(KST) - timedelta(days=30)).isoformat(),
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
        assert sku.base_list_price_krw == 35_000


def test_apply_and_push_skips_already_synced_cashflow_skus(
    ledger_db: LedgerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clean_id = _create_sku(
        ledger_db,
        "already-synced",
        attributes={
            "market_tier": "MAINSTREAM",
            "cashflow_backup": {"title": "이전 제목", "base_list_price_krw": 50_000},
            "bunjang_sync_dirty": False,
        },
    )
    dirty_id = _create_sku(
        ledger_db,
        "still-dirty",
        attributes={
            "market_tier": "MAINSTREAM",
            "cashflow_backup": {"title": "이전 제목", "base_list_price_krw": 50_000},
            "bunjang_sync_dirty": True,
        },
    )
    new_id = _create_sku(
        ledger_db,
        "not-yet-backed-up",
        attributes={"market_tier": "MAINSTREAM"},
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    push_calls: list[list[str]] = []

    def push(sku_ids: list[str], *, progress_callback=None):
        push_calls.append(list(sku_ids))
        return {
            "applied_sku_ids": [sku_ids[0]],
            "failed_count": max(0, len(sku_ids) - 1),
            "failed": ([{"sku_id": sku_ids[-1], "error": "injected timeout"}]
                       if len(sku_ids) > 1 else []),
        }

    monkeypatch.setattr(runtime, "push_bunjang_updates", push, raising=False)
    result = runtime.apply_and_push_bunjang_urgent(
        [clean_id, dirty_id, new_id],
        policy=CashflowPolicy(exclude_new_sourcing=False),
    )

    assert push_calls == [[dirty_id, new_id]]
    assert result["already_synced_count"] == 1
    assert result["already_synced_sku_ids"] == [clean_id]
    assert result["local_applied_count"] == 2
    assert result["applied_count"] == 1
    assert result["failed_count"] == 1
    clean_sku = SkuRepository(ledger_db).get_sku(clean_id)
    assert clean_sku is not None
    assert clean_sku.base_list_price_krw == 50_000
    assert clean_sku.attributes["bunjang_sync_dirty"] is False


def test_full_channeling_summary_reports_partial_bunjang_push(
    ledger_db: LedgerDatabase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sku_ids = [
        _create_sku(
            ledger_db,
            f"partial-push-{index}",
            attributes={"market_tier": "MAINSTREAM"},
        )
        for index in range(3)
    ]
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db

    def partial_push(_items, **_kwargs):
        return {
            "applied_count": 1,
            "applied_sku_ids": [sku_ids[0]],
            "local_applied_count": 2,
            "local_applied_sku_ids": sku_ids[:2],
            "failed_count": 1,
            "blocked_count": 0,
            "excluded_count": 0,
            "local_failed": [],
            "already_synced_count": 1,
            "already_synced_sku_ids": [sku_ids[1]],
            "push": {
                "failed": [{"sku_id": sku_ids[2], "error": "injected timeout"}]
            },
        }

    monkeypatch.setattr(runtime, "apply_and_push_bunjang_urgent", partial_push)
    result = runtime.execute_full_cashflow_channeling(
        sku_ids,
        push_bunjang=True,
        enqueue_band=False,
        policy=CashflowPolicy(exclude_new_sourcing=False),
    )

    assert result["bunjang_not_applied_count"] == 1
    assert result["bunjang_summary"].startswith("번개 반영 2건 / 미반영 1건")
    assert "injected timeout" in result["bunjang_summary"]


def test_reconcile_band_sales_preserves_os_ledger_and_hides_only_bunjang(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "band-sold",
        title="밴드 판매완료 자켓",
        brand="테스트브랜드",
        size="L",
        attributes={"market_tier": "MAINSTREAM"},
    )
    title_only_id = _create_sku(
        ledger_db,
        "band-title-match",
        title="정규화 제목 매칭 니트",
        brand="나이키",
        size="M",
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    fail_sku_id = _create_sku(
        ledger_db,
        "band-delete-fail",
        title="번개 삭제 실패 자켓",
        attributes={"market_tier": "MAINSTREAM"},
    )
    listings = ListingRepository(ledger_db)
    band_listing = listings.create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=8_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="band-post-1",
    )
    bunjang_listing = listings.create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="123456",
    )
    title_band_listing = listings.create_listing(
        sku_id=title_only_id,
        channel_code=ChannelCode.BAND,
        account_id="slot2",
        listed_price_krw=7_000,
        listing_status=ListingStatus.ACTIVE,
    )
    fail_band_listing = listings.create_listing(
        sku_id=fail_sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        listed_price_krw=8_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="band-post-3",
    )
    fail_bunjang_listing = listings.create_listing(
        sku_id=fail_sku_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
        remote_listing_id="999999",
    )
    signals_default = (
        SoldSignal(
            channel_code=ChannelCode.BAND,
            account_id="default",
            remote_listing_id="band-post-1",
            final_sold_price_krw=9_000,
            sku_id=sku_id,
            remote_url="https://www.band.us/band/1/post/1",
        ),
        SoldSignal(
            channel_code=ChannelCode.BAND,
            account_id="default",
            remote_listing_id="band-post-3",
            final_sold_price_krw=7_500,
            sku_id=fail_sku_id,
        ),
    )
    signals_slot2 = (
        SoldSignal(
            channel_code=ChannelCode.BAND,
            account_id="slot2",
            remote_listing_id="band-post-2",
            final_sold_price_krw=6_500,
            raw_metadata={
                "title": "정규화 제목 매칭 니트",
                "brand": "나이키",
                "size": "M",
            },
        ),
    )

    class FakeBandAdapter:
        def __init__(self, account_id: str, signals: tuple[SoldSignal, ...]) -> None:
            self.account_id = account_id
            self.signals = signals
            self.scanned = 0

        def sync_sold(self, active_listings=()):
            self.scanned += 1
            return self.signals

    band_default = FakeBandAdapter("default", signals_default)
    band_slot2 = FakeBandAdapter("slot2", signals_slot2)
    hidden_calls: list[tuple[list[str], bool]] = []

    def hide_batch(sku_ids: list[str], *, hidden: bool):
        hidden_calls.append((list(sku_ids), hidden))
        return {
            "changed_sku_ids": [sku_id for sku_id in sku_ids if sku_id != fail_sku_id],
            "failed": ([{"sku_id": fail_sku_id, "error": "숨김 확인 실패"}]
                       if fail_sku_id in sku_ids else []),
        }

    service = CashflowService(ledger_db)

    result = service.reconcile_band_sales_and_hide_bunjang(
        band_adapters=[band_default, band_slot2],
        hide_callback=hide_batch,
    )

    assert result["band_sold_detected"] == 3
    assert set(result["os_marked_sold"]) == {sku_id, title_only_id, fail_sku_id}
    assert result["bunjang_hidden"] == [sku_id, title_only_id]
    assert len(result["bunjang_hide_failed"]) == 1
    failed_entry = result["bunjang_hide_failed"][0]
    assert failed_entry["sku_id"] == fail_sku_id
    assert failed_entry["error"] == "숨김 확인 실패"
    assert result["unmatched_signals"] == []
    assert band_default.scanned == 1
    assert band_slot2.scanned == 1
    assert hidden_calls == [([sku_id, fail_sku_id, title_only_id], True)]

    skus = SkuRepository(ledger_db)
    sold = skus.get_sku(sku_id)
    assert sold is not None
    assert sold.state is SkuState.SOLD
    assert sold.sold_channel is ChannelCode.BAND
    assert sold.final_sold_price == 9_000
    assert sold.sold_account_id == "default"
    assert sold.sold_at is not None

    title_only = skus.get_sku(title_only_id)
    assert title_only is not None
    assert title_only.state is SkuState.SOLD
    assert title_only.sold_account_id == "slot2"

    refreshed_band = listings.get_listing(band_listing.listing_id)
    assert refreshed_band is not None
    assert refreshed_band.listing_status is ListingStatus.SOLD_HERE
    refreshed_title_band = listings.get_listing(title_band_listing.listing_id)
    assert refreshed_title_band is not None
    assert refreshed_title_band.listing_status is ListingStatus.SOLD_HERE
    refreshed_bunjang = listings.get_listing(bunjang_listing.listing_id)
    assert refreshed_bunjang is not None
    assert refreshed_bunjang.listing_status is ListingStatus.ACTIVE
    assert refreshed_bunjang.delisted_at is None

    fail_band = skus.get_sku(fail_sku_id)
    assert fail_band is not None
    assert fail_band.state is SkuState.SOLD
    refreshed_fail_band = listings.get_listing(fail_band_listing.listing_id)
    assert refreshed_fail_band is not None
    assert refreshed_fail_band.listing_status is ListingStatus.SOLD_HERE
    refreshed_fail_bunjang = listings.get_listing(
        fail_bunjang_listing.listing_id
    )
    assert refreshed_fail_bunjang is not None
    assert refreshed_fail_bunjang.listing_status is ListingStatus.ACTIVE


def test_high_end_and_expensive_mainstream_are_excluded_from_band(
    ledger_db: LedgerDatabase,
) -> None:
    high_id = _create_sku(
        ledger_db,
        "elig-high",
        base_list_price_krw=120_000,
        attributes={"market_tier": "HIGH_END"},
    )
    expensive_main_id = _create_sku(
        ledger_db,
        "elig-main-high",
        base_list_price_krw=45_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    normal_main_id = _create_sku(
        ledger_db,
        "elig-main",
        base_list_price_krw=34_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    policy = CashflowPolicy(exclude_new_sourcing=False)
    service = CashflowService(ledger_db)
    candidates = {
        item.sku_id: item for item in service.list_candidates("ALL_EXISTING", policy)
    }

    high = candidates[high_id]
    expensive_main = candidates[expensive_main_id]
    normal_main = candidates[normal_main_id]
    assert high.band_eligible is False
    assert high.band_ineligible_reason == "고가 상품 밴드 제외"
    assert expensive_main.band_eligible is False
    assert expensive_main.band_ineligible_reason == "고가 주류 밴드 제외"
    assert normal_main.band_eligible is True

    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db
    full = runtime.execute_full_cashflow_channeling(
        [high_id, expensive_main_id, normal_main_id],
        push_bunjang=False,
        enqueue_band=True,
        policy=policy,
    )
    assert full["bunjang_local_applied_count"] == 3
    assert full["band_queued_count"] == 1
    assert full["band_skipped_ineligible_count"] == 2
    assert {
        item["sku_id"] for item in full["band_skipped_ineligible"]
    } == {high_id, expensive_main_id}

    fresh_high_id = _create_sku(
        ledger_db,
        "elig-fresh-high",
        base_list_price_krw=60_000,
        attributes={"market_tier": "HIGH_END"},
    )
    fresh_expensive_id = _create_sku(
        ledger_db,
        "elig-fresh-main-high",
        base_list_price_krw=45_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    queued = service.enqueue_band_channeling_reservations(
        [fresh_high_id, fresh_expensive_id], policy=policy
    )
    assert queued["queued_count"] == 0
    assert queued["skipped_ineligible_count"] == 2


def test_channel_eligible_prices_render_only_for_the_targeted_channel(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    band_only_id = _create_sku(
        ledger_db,
        "channel-band-only",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM", "band_only": True},
    )
    expensive_id = _create_sku(
        ledger_db,
        "channel-bunjang-only",
        base_list_price_krw=60_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    both_id = _create_sku(
        ledger_db,
        "channel-both",
        base_list_price_krw=30_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    high_end_id = _create_sku(
        ledger_db,
        "channel-high-end",
        base_list_price_krw=30_000,
        attributes={"market_tier": "HIGH_END"},
    )
    listed_id = _create_sku(
        ledger_db,
        "channel-listed",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM", "band_only": True},
    )
    ListingRepository(ledger_db).create_listing(
        sku_id=listed_id,
        channel_code=ChannelCode.BUNJANG,
        account_id="default",
        listed_price_krw=30_000,
        listing_status=ListingStatus.DRAFT,
    )
    candidates = CashflowService(ledger_db).list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )
    by_id = {item.sku_id: item for item in candidates}
    assert by_id[band_only_id].bunjang_eligible is False
    assert by_id[band_only_id].recommended_bunjang_price_krw is None
    assert by_id[expensive_id].band_eligible is False
    assert by_id[expensive_id].recommended_band_price_krw is None
    assert by_id[expensive_id].recommended_auction_start_krw is None
    assert by_id[high_end_id].band_eligible is False
    assert by_id[high_end_id].recommended_band_price_krw is None
    assert by_id[both_id].bunjang_eligible is True
    assert by_id[both_id].band_eligible is True
    assert by_id[listed_id].bunjang_eligible is True

    view = CashflowLiquidationView(ledger_db)
    try:
        view._set_candidates(candidates)
        view._set_band_candidates(
            CashflowService(ledger_db).list_band_rotation_pool(
                CashflowPolicy(exclude_new_sourcing=False)
            )
        )
        rows = {
            view.table.item(row, 1).text(): row
            for row in range(view.table.rowCount())
        }
        band_row = rows[band_only_id]
        bunjang_price = view.table.item(band_row, 9)
        assert bunjang_price.text() == "-"
        assert not (bunjang_price.flags() & Qt.ItemFlag.ItemIsEditable)
        assert view.table.columnCount() == 14
        band_rows = {
            view.band_table.item(row, 1).text()
            for row in range(view.band_table.rowCount())
        }
        assert band_only_id in band_rows
        assert both_id in band_rows
        assert expensive_id not in band_rows
        assert high_end_id not in band_rows
        both_band_row = next(
            row
            for row in range(view.band_table.rowCount())
            if view.band_table.item(row, 1).text() == both_id
        )
        assert view.band_table.item(both_band_row, 8).text() in {"계정1", "계정2", "-"}
        assert view.band_table.item(both_band_row, 9).text() == by_id[both_id].band_rationale
        assert view.band_table.item(both_band_row, 10).text() == "신규 대기"
        assert both_id in view._band_selected_ids
        assert not hasattr(view, "high_discount_spin")
        assert not hasattr(view, "main_discount_spin")
        assert not hasattr(view, "low_discount_spin")
        assert not hasattr(view, "band_extra_spin")
        assert not hasattr(CashflowPolicy(), "bunjang_discount_high_pct")
    finally:
        view.close()


def test_band_prices_are_snapped_to_allowed_trade_units(
    ledger_db: LedgerDatabase,
) -> None:
    ids = [
        _create_sku(
            ledger_db,
            "band-range-padding",
            category="패딩",
            title="남성 롱패딩",
            sourcing_cost_krw=0,
            base_list_price_krw=300_000,
            attributes={"market_tier": "NON_MAINSTREAM"},
        ),
        _create_sku(
            ledger_db,
            "band-range-cheap",
            category="티셔츠",
            title="반팔 티셔츠",
            sourcing_cost_krw=0,
            base_list_price_krw=1_000,
            attributes={"market_tier": "MAINSTREAM"},
        ),
        _create_sku(
            ledger_db,
            "band-range-high",
            category="코트",
            title="명품 울 코트",
            sourcing_cost_krw=200_000,
            base_list_price_krw=30_000,
            attributes={"market_tier": "MAINSTREAM"},
        ),
    ]
    service = CashflowService(ledger_db)
    candidates = service.list_candidates(
        "ALL_EXISTING",
        CashflowPolicy(
            exclude_new_sourcing=False,
            band_max_bunjang_price_for_mainstream_krw=1_000_000,
        ),
    )
    by_id = {item.sku_id: item for item in candidates}
    for sku_id in ids:
        candidate = by_id[sku_id]
        if candidate.recommended_band_price_krw is not None:
            assert candidate.recommended_band_price_krw in BAND_ALLOWED_PRICES
        if candidate.recommended_auction_start_krw is not None:
            assert candidate.recommended_auction_start_krw in BAND_ALLOWED_PRICES

    assert _round_1000(2_400) == 3_000
    assert _round_1000(12_600) == 13_000
    assert _round_1000(25_000, min_krw=5_000) == 25_000
    policy = CashflowPolicy(
        band_min_price_krw=6_000,
        band_max_price_krw=9_000,
        band_max_bunjang_price_for_mainstream_krw=1_000_000,
    )
    sku = SkuRepository(ledger_db).get_sku(ids[2])
    assert sku is not None
    assert _compute_band_price_krw(
        sku, "HIGH_END", 900_000, 9_000, policy
    ) == 10_000


def test_band_padding_and_coats_always_use_ten_thousand_krw(
    ledger_db: LedgerDatabase,
) -> None:
    products = (
        ("long-padding", "롱패딩", "겨울 롱패딩"),
        ("light-padding", "경량패딩", "여성 경량패딩"),
        ("down", "다운", "남성 다운 아우터"),
        ("trench-coat", "코트", "트렌치코트"),
        ("single-coat", "아우터", "싱글코트"),
        ("duffle-coat", "아우터", "더플코트"),
    )
    learned_pricer = SimpleNamespace(
        recommend=lambda *_args, **_kwargs: SimpleNamespace(
            learned=True, price_krw=99_000
        )
    )
    for suffix, category, title in products:
        sku_id = _create_sku(
            ledger_db,
            f"fixed-padding-coat-{suffix}",
            category=category,
            title=title,
            sourcing_cost_krw=10_000,
            base_list_price_krw=30_000,
            attributes={"market_tier": "NON_MAINSTREAM"},
        )
        stored = SkuRepository(ledger_db).get_sku(sku_id)
        assert stored is not None
        assert _is_band_padding_or_coat(stored) is True
        for gender in GenderTarget:
            sku = replace(stored, gender_target=gender)
            for tier in ("HIGH_END", "MAINSTREAM", "NON_MAINSTREAM"):
                for current_price in (1_000, 100_000):
                    assert (
                        _compute_band_price_krw(
                            sku,
                            tier,
                            current_price,
                            90_000,
                            CashflowPolicy(),
                            age_days=365,
                            learned_pricer=learned_pricer,
                        )
                        == 10_000
                    )


def test_all_other_band_clothing_always_uses_five_thousand_krw(
    ledger_db: LedgerDatabase,
) -> None:
    products = (
        ("t-shirt", "상의", "반팔 티셔츠"),
        ("knit", "상의", "울 니트"),
        ("pants", "바지", "데님 바지"),
        ("jacket", "자켓", "여성 자켓"),
        ("windbreaker", "아우터", "바람막이"),
        ("kids", "아동복", "아동복 상의"),
        ("mens", "남성복", "남성 셔츠"),
        ("womens", "여성복", "여성 블라우스"),
    )
    learned_pricer = SimpleNamespace(
        recommend=lambda *_args, **_kwargs: SimpleNamespace(
            learned=True, price_krw=99_000
        )
    )
    for suffix, category, title in products:
        sku_id = _create_sku(
            ledger_db,
            f"fixed-general-{suffix}",
            category=category,
            title=title,
            sourcing_cost_krw=10_000,
            base_list_price_krw=30_000,
            attributes={"market_tier": "NON_MAINSTREAM"},
        )
        stored = SkuRepository(ledger_db).get_sku(sku_id)
        assert stored is not None
        assert _is_band_padding_or_coat(stored) is False
        for gender in GenderTarget:
            sku = replace(stored, gender_target=gender)
            for tier in ("HIGH_END", "MAINSTREAM", "NON_MAINSTREAM"):
                for current_price in (1_000, 100_000):
                    assert (
                        _compute_band_price_krw(
                            sku,
                            tier,
                            current_price,
                            90_000,
                            CashflowPolicy(),
                            age_days=365,
                            learned_pricer=learned_pricer,
                        )
                        == 5_000
                    )


def test_band_candidate_rationale_describes_fixed_price(
    ledger_db: LedgerDatabase,
) -> None:
    padding_id = _create_sku(
        ledger_db,
        "rationale-padding",
        category="패딩",
        title="롱패딩",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    general_id = _create_sku(
        ledger_db,
        "rationale-general",
        category="니트",
        title="울 니트",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    candidates = CashflowService(ledger_db).list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )
    by_id = {candidate.sku_id: candidate for candidate in candidates}

    assert by_id[padding_id].band_rationale == "패딩·코트 고정가 · 10,000원"
    assert by_id[general_id].band_rationale == "일반 의류 고정가 · 5,000원"


def test_band_reservation_floor_does_not_block_fixed_price(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "fixed-price-below-gender-floor",
        title="남성 셔츠",
        size="105",
        category="상의",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    policy = CashflowPolicy(exclude_new_sourcing=False)
    service = CashflowService(ledger_db)
    candidate = next(
        item
        for item in service.list_candidates("ALL_EXISTING", policy)
        if item.sku_id == sku_id
    )
    assert candidate.recommended_band_price_krw == 5_000
    assert candidate.band_floor_krw > candidate.recommended_band_price_krw

    result = service.enqueue_band_channeling_reservations(
        [candidate],
        policy=policy,
        now_kst=datetime(2026, 12, 10, 9, 0, tzinfo=KST),
    )

    assert result["queued_count"] == 1
    assert result["queued"][0]["price_krw"] == 5_000


def test_mainstream_39k_recent_item_is_excluded_by_plan_b(
    ledger_db: LedgerDatabase,
) -> None:
    now = datetime(2026, 12, 10, 10, 0, tzinfo=KST)
    sku_id = _create_sku(
        ledger_db,
        "mainstream-protected",
        title="DEWL 닥스 여성 자켓",
        brand="DEWL",
        base_list_price_krw=39_000,
        attributes={"market_tier": "MAINSTREAM"},
        sourced_at=(now - timedelta(days=10)).isoformat(),
    )
    service = CashflowService(ledger_db, clock=lambda: now)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]

    assert candidate.sku_id == sku_id
    assert candidate.age_days == 10
    assert candidate.band_eligible is False
    assert candidate.band_ineligible_reason == (
        "주류 브랜드 번개 보호 (3.5만원+ · 30일 미만)"
    )


def test_bunjang_floor_uses_weight_cost_and_fee(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id = _create_sku(
        ledger_db,
        "weight-floor",
        category="청바지",
        title="리바이스 데님 청바지",
        sourcing_cost_krw=0,
        base_list_price_krw=30_000,
        attributes={"market_tier": "MAINSTREAM"},
    )
    service = CashflowService(ledger_db)
    candidate = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]

    assert candidate.estimated_weight_kg == 0.6
    assert candidate.effective_cost_krw == 3_000
    # ceil((3,000 + 5,000) / 0.94 / 1,000) * 1,000 = 9,000
    assert candidate.bunjang_floor_krw == 9_000
    assert candidate.recommended_bunjang_price_krw >= 9_000

    service.update_sourcing_cost(sku_id, 10_000)
    updated = service.list_candidates(
        "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
    )[0]
    assert updated.cost_known is True
    assert updated.effective_cost_krw == 10_000
    # ceil((10,000 + 5,000) / 0.94 / 1,000) * 1,000 = 16,000
    assert updated.bunjang_floor_krw == 16_000

    assert _estimate_garment_weight_kg("패딩", "롱패딩") == 1.2
    assert _estimate_garment_weight_kg("자켓", "바람막이") == 0.7
    assert _estimate_garment_weight_kg("청바지", "데님") == 0.6
    assert _estimate_garment_weight_kg("니트", "가디건") == 0.55
    assert _estimate_garment_weight_kg("티셔츠", "반팔") == 0.3
    assert _estimate_garment_weight_kg("기타", "미분류") == 0.5


def test_ai_optimal_price_uses_age_views_tier_and_never_undercuts_floor(
    ledger_db: LedgerDatabase,
) -> None:
    today = datetime.now(KST).date()
    high_id = _create_sku(
        ledger_db,
        "ai-high",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "HIGH_END",
            "season_status": "PEAK",
            "ai_recommended_price_krw": 95_000,
        },
        sourced_at=datetime.combine(today, datetime.min.time(), KST).isoformat(),
    )
    stale_id = _create_sku(
        ledger_db,
        "ai-stale",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "season_status": "OFF_SEASON",
            "market_p25_krw": 60_000,
            "market_median_krw": 70_000,
            "bunjang_views": 500,
            "bunjang_likes": 30,
        },
        sourced_at=datetime.combine(
            today - timedelta(days=70), datetime.min.time(), KST
        ).isoformat(),
    )
    mid_id = _create_sku(
        ledger_db,
        "ai-mid",
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "MAINSTREAM",
            "season_status": "OFF_SEASON",
        },
        sourced_at=datetime.combine(
            today - timedelta(days=34), datetime.min.time(), KST
        ).isoformat(),
    )
    floor_guard_id = _create_sku(
        ledger_db,
        "ai-floor",
        sourcing_cost_krw=90_000,
        base_list_price_krw=100_000,
        attributes={
            "market_tier": "NON_MAINSTREAM",
            "ai_recommended_price_krw": 10_000,
        },
        sourced_at=datetime.combine(
            today - timedelta(days=90), datetime.min.time(), KST
        ).isoformat(),
    )

    service = CashflowService(ledger_db)
    candidates = {
        item.sku_id: item
        for item in service.list_candidates(
            "ALL_EXISTING", CashflowPolicy(exclude_new_sourcing=False)
        )
    }
    high = candidates[high_id]
    stale = candidates[stale_id]
    mid = candidates[mid_id]
    floor_guard = candidates[floor_guard_id]

    for candidate in (high, stale, mid, floor_guard):
        assert candidate.ai_price_rationale.startswith("AI -")
        assert "일 정체" in candidate.ai_price_rationale
        assert "kg방어" in candidate.ai_price_rationale
        assert candidate.recommended_bunjang_price_krw >= candidate.bunjang_floor_krw

    assert stale.age_days >= 69
    assert "찜저항" in stale.ai_price_rationale
    assert "역시즌 급매" in stale.ai_price_rationale
    assert high.recommended_bunjang_price_krw > mid.recommended_bunjang_price_krw
    assert mid.recommended_bunjang_price_krw > stale.recommended_bunjang_price_krw
    assert floor_guard.recommended_bunjang_price_krw >= floor_guard.bunjang_floor_krw
    assert floor_guard.recommended_bunjang_price_krw >= 100_000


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
        assert window.stack.count() == 6
        assert window.stack.widget(3) is window.bunjang_workspace
        assert window.stack.widget(4) is window.band_workspace
        assert len(window.nav_buttons) == 5
        assert window.cashflow.band_time_edit.time().toString("HH:mm") == "10:00"
        assert "1순위" in window.cashflow.band_reconcile_button.text()
        assert window.cashflow.sub_tabs.count() == 1
        assert window.cashflow.sub_tabs.tabText(0) == "⚡ 번개장터 급매"
        assert window.cashflow.sub_tabs.tabBar().isHidden()

        window.nav_buttons[3].click()
        qapp.processEvents()  # type: ignore[attr-defined]
        assert window.stack.currentWidget() is window.bunjang_workspace
        window.bunjang_workspace.setCurrentIndex(3)
        assert window.bunjang_workspace.currentIndex() == 3
        window.cashflow.reload(sync=True)
        assert window.cashflow.table.rowCount() == 1
        assert window.cashflow.table.columnCount() == 14
        assert window.cashflow.table.item(0, 1).text() == sku_id
        assert "kg ·" in window.cashflow.table.item(0, 7).text()
        assert window.cashflow.table.item(0, 10).text() == "27,000"
        assert window.cashflow.table.item(0, 13).text().startswith("AI -")
        assert window.cashflow.band_table.rowCount() == sum(
            candidate.band_eligible for candidate in window.cashflow._candidates
        )
        assert window.nav_buttons[3].property("navActive") is True
    finally:
        window.close()


def test_cashflow_subtabs_remove_one_click_shell_and_target_cash(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = CashflowLiquidationView(ledger_db)
    try:
        view.take_band_reservation_tab()
        assert view.sub_tabs.count() == 1
        assert view.sub_tabs.tabText(0) == "⚡ 번개장터 급매"
        assert view.sub_tabs.tabBar().isHidden()
        assert not hasattr(view, "target_spin")
        assert not hasattr(view, "full_button")
        assert view.table.columnCount() == 14
        assert view.band_table.columnCount() == 11
    finally:
        view.close()


def test_bunjang_confirmation_is_channel_specific(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = CashflowLiquidationView(ledger_db)
    try:
        items = [
            SimpleNamespace(
                bunjang_eligible=True,
                recommended_bunjang_price_krw=12_000,
            ),
            SimpleNamespace(
                bunjang_eligible=True,
                recommended_bunjang_price_krw=8_000,
            ),
        ]
        summary = view._bunjang_confirm_summary(items)  # type: ignore[arg-type]
        assert "선택 2건의 번개장터 급매 가격·제목" in summary
        assert "번개 예상 합계: ₩20,000" in summary
        assert "손실 가드(최저 방어가 미만 차단): 사용" in summary
        assert "밴드" not in summary
        assert "회차" not in summary
    finally:
        view.close()


def test_band_confirmation_uses_only_first_60_for_batch_summary(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = CashflowLiquidationView(ledger_db)
    try:
        items = [
            SimpleNamespace(recommended_auction_start_krw=1_000)
            for _ in range(61)
        ]
        summary = view._band_confirm_summary(items)  # type: ignore[arg-type]
        assert "선택 61건 중 이번 회차 상위 60건" in summary
        assert "계정1(default) 30건 + 계정2(slot2) 30건" in summary
        assert "KST 10:00 (입력 10:00)" in summary
        assert "이번 회차 밴드 시작가 합계: ₩60,000" in summary
        assert "번개" not in summary
    finally:
        view.close()


def test_band_rotation_pool_excludes_unanalyzed_zero_price_skus(
    ledger_db: LedgerDatabase,
) -> None:
    valid_id = _create_sku(
        ledger_db,
        "band-pool-valid",
        title="정상 밴드 후보",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    blank_title_id = _create_sku(
        ledger_db,
        "band-pool-blank-title",
        title="   ",
        base_list_price_krw=30_000,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )
    zero_price_id = _create_sku(
        ledger_db,
        "band-pool-zero-price",
        title="0원 미분석 후보",
        base_list_price_krw=0,
        attributes={"market_tier": "NON_MAINSTREAM"},
    )

    pool = CashflowService(ledger_db).list_band_rotation_pool(
        CashflowPolicy(exclude_new_sourcing=False)
    )
    pool_ids = {item.sku_id for item in pool}

    assert valid_id in pool_ids
    assert blank_title_id not in pool_ids
    assert zero_price_id not in pool_ids


def test_inventory_matrix_has_four_sessions_and_visible_band_scan_default(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(
        ledger_db, runtime=SimpleNamespace(chrome_background_mode=False)
    )
    try:
        assert view.session_tabs.count() == 4
        assert [view.session_tabs.tabText(index) for index in range(4)] == [
            "📦 전체 통합 관리",
            "⚡ 번개장터 전용 관리",
            "🟢 네이버밴드 전용 관리",
            "💰 판매완료 · 숨김 대조",
        ]
        assert not hasattr(view, "band_blind_checkbox")
        assert view._runtime.chrome_background_mode is False
        assert view.band_sold_table.columnCount() == 13
        assert view.band_confirm_sold_button.text() == (
            "✅ 선택 판매 확정 (OS SOLD + 번개 숨김)"
        )
    finally:
        view.close()
    _ = qapp

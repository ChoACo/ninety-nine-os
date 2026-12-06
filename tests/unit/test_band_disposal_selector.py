from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from nnos.channels.band.planner import next_band_reservation_datetime
from nnos.domain.entities import KST, SoldTransitionCommand
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.intelligence.band_disposal_selector import BandDisposalSelector
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


@pytest.fixture
def ledger_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "band-disposal.sqlite3")
    yield db
    db.close()


def _add_sku(
    db: LedgerDatabase,
    code: str,
    *,
    gender: GenderTarget = GenderTarget.MEN,
    tier: str = "NON_MAINSTREAM",
    price: int = 20_000,
    registered: str = "2026-01-01T10:00:00+09:00",
    state: SkuState = SkuState.LISTED,
    views: int | None = 0,
    condition: str = "사용감 적음",
) -> str:
    attributes: dict[str, object] = {"market_tier": tier}
    if views is not None:
        attributes["bunjang_views"] = views
    sku = SkuRepository(db).create_sku(
        sku_code=code,
        content_uid=f"band-disposal-{code}",
        state=state,
        title=f"상품 {code}",
        gender_target=gender,
        condition_grade=condition,
        base_list_price_krw=price,
        attributes=attributes,
        sourced_at=registered,
    )
    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE skus SET first_listed_at = ? WHERE sku_id = ?;",
            (registered, sku.sku_id),
        )
    return sku.sku_id


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (datetime(2026, 12, 7, 7, 24, tzinfo=KST), datetime(2026, 12, 7, 10, 0, tzinfo=KST)),
        (datetime(2026, 12, 7, 9, 31, tzinfo=KST), datetime(2026, 12, 8, 10, 0, tzinfo=KST)),
        (datetime(2026, 12, 7, 9, 30, tzinfo=KST), datetime(2026, 12, 7, 10, 0, tzinfo=KST)),
    ],
)
def test_reservation_datetime_respects_thirty_minute_lead_time(
    now: datetime, expected: datetime
) -> None:
    assert next_band_reservation_datetime(now) == expected


def test_selector_excludes_high_end_and_mainstream_50000_and_keeps_disposal_pool(
    ledger_db: LedgerDatabase,
) -> None:
    high_end = _add_sku(ledger_db, "HIGH", tier="HIGH_END", price=15_000)
    mainstream_50k = _add_sku(
        ledger_db, "MAIN-50K", tier="MAINSTREAM", price=50_000
    )
    mainstream_new = _add_sku(
        ledger_db,
        "MAIN-NEW",
        tier="MAINSTREAM",
        price=30_000,
        registered="2026-12-01T10:00:00+09:00",
    )
    woman = _add_sku(
        ledger_db,
        "WOMAN",
        gender=GenderTarget.WOMEN,
        tier="NON_MAINSTREAM",
        price=38_000,
    )
    man = _add_sku(ledger_db, "MAN", price=25_000)
    kids = _add_sku(
        ledger_db, "KIDS", gender=GenderTarget.KIDS, price=25_000
    )
    stale_mainstream = _add_sku(
        ledger_db, "MAIN-OLD", tier="MAINSTREAM", price=35_000
    )
    sold = _add_sku(ledger_db, "SOLD")
    LedgerUnitOfWork(ledger_db).record_sold_and_lock_channels(
        SoldTransitionCommand(
            sku_id=sold,
            sold_channel=ChannelCode.BUNJANG,
            final_sold_price=10_000,
            actor="band_disposal_test",
        )
    )

    result = BandDisposalSelector(
        ledger_db, clock=datetime(2026, 12, 7, 8, 0, tzinfo=KST)
    ).recommend()

    by_id = {candidate.sku_id: candidate for candidate in result.candidates}
    assert set(by_id) == {woman, man, kids, stale_mainstream}
    assert high_end not in by_id
    assert mainstream_50k not in by_id
    assert mainstream_new not in by_id
    assert sold not in by_id
    assert by_id[woman].starting_price_krw == 3_000
    assert by_id[man].starting_price_krw == 7_000
    assert by_id[kids].starting_price_krw == 3_000
    assert by_id[stale_mainstream].starting_price_krw == 10_000


@pytest.mark.parametrize(
    ("pool_size", "recommended"), [(40, 15), (150, 30), (400, 60), (12, 12)]
)
def test_recommendation_count_scales_with_pool_and_caps_at_sixty(
    ledger_db: LedgerDatabase, pool_size: int, recommended: int
) -> None:
    now = datetime(2026, 12, 7, 8, 0, tzinfo=KST)
    for index in range(pool_size):
        _add_sku(ledger_db, f"POOL-{pool_size}-{index:03d}")

    selection = BandDisposalSelector(ledger_db, clock=now).recommend()

    assert selection.eligible_pool_count == pool_size
    assert len(selection.candidates) == recommended


def test_selector_excludes_band_reserved_skus(ledger_db: LedgerDatabase) -> None:
    sku_id = _add_sku(ledger_db, "RESERVED")
    ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BAND,
        listed_price_krw=7_000,
        listing_status=ListingStatus.RESERVED,
        remote_listing_id="reserved://default/2026-12-08T10:00:00+09:00/test",
    )

    assert BandDisposalSelector(
        ledger_db, clock=datetime(2026, 12, 7, 8, 0, tzinfo=KST)
    ).recommend().eligible_pool_count == 0

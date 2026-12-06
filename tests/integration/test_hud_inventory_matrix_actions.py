from __future__ import annotations

from conftest import create_sku

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


def test_inventory_bulk_price_change_uses_optimistic_lock_and_floor(
    ledger_db: object,
) -> None:
    sku_id = create_sku(ledger_db, "MATRIX-PRICE")
    listing = ListingRepository(ledger_db).create_listing(
        sku_id=sku_id,
        channel_code=ChannelCode.BUNJANG,
        remote_listing_id="matrix-price-pid",
        listed_price_krw=30_000,
        listing_status=ListingStatus.ACTIVE,
    )
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]
    progress: list[tuple[int, int, str]] = []

    result = runtime.adjust_bunjang_prices(
        [sku_id],
        percent=-90,
        progress_callback=lambda completed, total, identity: progress.append(
            (completed, total, identity)
        ),
    )

    updated = SkuRepository(ledger_db).get_sku(sku_id)  # type: ignore[arg-type]
    updated_listing = ListingRepository(ledger_db).get_listing(listing.listing_id)  # type: ignore[arg-type]
    assert result["changed_count"] == 1
    assert updated is not None and updated.base_list_price_krw == 15_000
    assert updated.lock_version > 1
    assert updated.attributes["bunjang_sync_dirty"] is True
    assert updated_listing is not None and updated_listing.listed_price_krw == 15_000
    assert progress == [(1, 1, sku_id)]


def test_inventory_bulk_price_change_rejects_invalid_adjustment_modes(
    ledger_db: object,
) -> None:
    sku_id = create_sku(ledger_db, "MATRIX-PRICE-INVALID")
    runtime = NnosRuntime.__new__(NnosRuntime)
    runtime.db = ledger_db  # type: ignore[assignment]

    try:
        runtime.adjust_bunjang_prices([sku_id], amount_krw=1_000, percent=5)
    except ValueError as exc:
        assert "하나만" in str(exc)
    else:
        raise AssertionError("금액과 비율을 함께 허용하면 안 됩니다.")

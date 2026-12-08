from __future__ import annotations

from conftest import create_sku
from PyQt6.QtTest import QTest

from nnos.bootstrap import NnosRuntime
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository


def _wait_for_matrix(view: InventoryMatrixView) -> None:
    for _ in range(500):
        QTest.qWait(10)
        if view._task is None:
            return
    raise AssertionError("Inventory matrix load did not finish")


def test_inventory_matrix_select_all_toggles_filtered_rows_and_actions(
    qapp: object, ledger_db: object
) -> None:
    selected_ids = {
        create_sku(ledger_db, "SELECT-A"),  # type: ignore[arg-type]
        create_sku(ledger_db, "SELECT-B"),  # type: ignore[arg-type]
    }
    other_id = create_sku(ledger_db, "OTHER-C")  # type: ignore[arg-type]
    for sku_id in (*selected_ids, other_id):
        ListingRepository(ledger_db).create_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id=f"matrix-{sku_id}",
            listed_price_krw=30_000,
            listing_status=ListingStatus.ACTIVE,
        )
    view = InventoryMatrixView(ledger_db)  # type: ignore[arg-type]
    _wait_for_matrix(view)

    view.search.setCurrentText("SELECT")
    view.reload()
    _wait_for_matrix(view)

    assert view.proxy.rowCount() == 2
    assert view.count_label.text() == "총 2벌 / 선택 0벌"
    assert not any(button.isEnabled() for button in view._action_buttons)

    view.select_all_checkbox.click()
    assert set(view.model.checked_sku_ids) == selected_ids
    assert view.count_label.text() == "총 2벌 / 선택 2벌"
    assert all(button.isEnabled() for button in view._action_buttons)

    view.table.horizontalHeader().sectionClicked.emit(0)  # type: ignore[union-attr]
    assert view.model.checked_sku_ids == ()
    assert view.count_label.text() == "총 2벌 / 선택 0벌"
    assert not any(button.isEnabled() for button in view._action_buttons)

    view.close()
    _ = qapp


def test_inventory_matrix_header_sort_reloads_in_database_order(
    qapp: object, ledger_db: object
) -> None:
    prices = (15_000, 45_000, 25_000)
    for index, price in enumerate(prices):
        sku_id = create_sku(ledger_db, f"HEADER-SORT-{index}")  # type: ignore[arg-type]
        ListingRepository(ledger_db).create_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id=f"header-sort-{index}",
            listed_price_krw=price,
            listing_status=ListingStatus.ACTIVE,
        )
    view = InventoryMatrixView(ledger_db)  # type: ignore[arg-type]
    _wait_for_matrix(view)
    view._page = 2

    view.table.horizontalHeader().sectionClicked.emit(10)  # type: ignore[union-attr]
    _wait_for_matrix(view)
    assert view._page == 1
    assert view._sort_by == "현재가"
    assert view._sort_dir == "ASC"
    assert [row.price_krw for row in view.model.rows] == sorted(prices)

    view.table.horizontalHeader().sectionClicked.emit(10)  # type: ignore[union-attr]
    _wait_for_matrix(view)
    assert view._sort_dir == "DESC"
    assert [row.price_krw for row in view.model.rows] == sorted(prices, reverse=True)
    view.close()
    _ = qapp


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

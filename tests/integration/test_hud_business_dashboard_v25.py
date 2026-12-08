from __future__ import annotations

from datetime import datetime

from conftest import create_sku

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.viewmodels.mission_control_vm import MissionControlViewModel
from nnos.hud.views.dashboard_view import DashboardView
from nnos.ledger.historical_sale_repo import HistoricalSaleRepository
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sale_outcome_repo import SaleOutcomeRepository
from nnos.ledger.sku_repo import SkuRepository


def test_business_dashboard_aggregates_sales_inventory_and_action_links(
    qapp: object, ledger_db: object
) -> None:
    now = datetime(2026, 12, 10, 12, 0, tzinfo=KST)
    first_id = create_sku(ledger_db, "DASH-FIRST")
    second_id = create_sku(ledger_db, "DASH-SECOND")
    skus = SkuRepository(ledger_db)  # type: ignore[arg-type]
    for sku_id, tier, season, views in (
        (first_id, "HIGH_END", "WINTER", 180),
        (second_id, "MAINSTREAM", "SUMMER", 25),
    ):
        sku = skus.get_sku(sku_id)
        assert sku is not None
        skus.update_sku(
            sku_id,
            expected_lock_version=sku.lock_version,
            attributes={
                "market_tier": tier,
                "garment_season": season,
                "bunjang_views": views,
                "bunjang_registered_at": "2026-11-01T12:00:00+09:00",
            },
        )
        ListingRepository(ledger_db).create_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id=f"pid-{sku_id[-6:]}",
            listed_price_krw=30_000,
            listing_status=ListingStatus.ACTIVE,
            last_synced_at="2026-12-01T12:00:00+09:00",
            published_at="2026-11-01T12:00:00+09:00",
        )

    outcomes = SaleOutcomeRepository(ledger_db)  # type: ignore[arg-type]
    outcomes.upsert_sale_outcome(
        sku_id=first_id,
        channel_code="BUNJANG",
        initial_list_price_krw=30_000,
        final_sold_price_krw=24_000,
        sold_at="2026-12-03T12:00:00+09:00",
        source="MANUAL_CONFIRM",
        days_to_sell=8,
        brand="Brand",
        category="코트",
        market_tier="HIGH_END",
    )
    HistoricalSaleRepository(ledger_db).insert_if_absent(
        external_order_id="dash-historical-1",
        raw_title="Brand vintage sale",
        sold_price_krw=18_000,
        sold_at="2026-11-29T12:00:00+09:00",
        sold_month=11,
        days_to_sell=12,
        brand="Brand",
        category="자켓",
    )

    view_model = MissionControlViewModel(ledger_db, clock=lambda: now)  # type: ignore[arg-type]
    dashboard = DashboardView()
    jumps: list[str] = []
    optimization_calls: list[bool] = []
    dashboard.sku_open_requested.connect(jumps.append)
    dashboard.optimization_requested.connect(lambda: optimization_calls.append(True))
    try:
        snapshot = view_model.read_snapshot()
        dashboard.bind(snapshot)
        assert snapshot.business.inventory_count == 2
        assert snapshot.business.inventory_value_krw == 60_000
        assert snapshot.business.visible_count == 2
        assert snapshot.business.recent_revenue_krw == 42_000
        assert snapshot.business.recent_sale_count == 2
        assert snapshot.business.average_ticket_krw == 21_000
        assert snapshot.business.learned_sale_count == 2
        assert snapshot.business.average_days_to_sell == 10
        assert snapshot.business.synced_count == 2
        assert snapshot.business.peak_count == 1
        assert snapshot.business.off_season_count == 1
        assert snapshot.portfolio[0].market_tier == "MAINSTREAM"
        assert snapshot.stale_inventory[0].sku_id in {first_id, second_id}
        assert snapshot.high_view_inventory[0].sku_id == first_id
        assert all(button.minimumHeight() == 56 for button in dashboard.stale_buttons)
        assert all(button.minimumHeight() == 56 for button in dashboard.views_buttons)
        assert all(button.minimumHeight() == 56 for button in dashboard.dirty_buttons)
        assert "₩42,000" in dashboard.kpi_values["sales"].text()
        dashboard.kpi_values["optimization"].clicked.emit()  # type: ignore[attr-defined]
        dashboard.stale_buttons[0].click()
        assert optimization_calls == [True]
        assert jumps == [snapshot.stale_inventory[0].sku_id]
    finally:
        dashboard.close()
        view_model.close()
        _ = qapp

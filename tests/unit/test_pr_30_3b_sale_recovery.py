from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import SoldTransitionCommand
from nnos.domain.enums import ChannelCode, GenderTarget, ListingStatus, SkuState
from nnos.domain.sku_axes import SaleSettlementAxis, compute_sku_four_axis_status
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.unit_of_work import (
    LedgerUnitOfWork,
    RestockFromSaleCommand,
)
from nnos.services.cross_channel_reconcile_service import (
    CrossChannelReconcileService,
)


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-3b-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "sale-recovery.sqlite3")
    yield db
    db.close()


def _create_sold_sku(
    db: LedgerDatabase,
    suffix: str,
    *,
    include_bunjang: bool,
) -> tuple[str, str | None, str]:
    uow = LedgerUnitOfWork(db)
    sku = uow.register_sku(
        sku_code=f"NN-PR303B-{suffix}",
        content_uid=f"pr303b-content-{suffix}",
        title=f"판매 복구 상품 {suffix}",
        brand="테스트 브랜드",
        size="M",
        category="의류",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
        band_list_price_krw=10_000,
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.PHOTOGRAPHED, event_type="TEST_PHOTOGRAPHED", actor="test"
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.ANALYZED, event_type="TEST_ANALYZED", actor="test"
    )
    uow.transition_sku_state(
        sku.sku_id, SkuState.LISTED, event_type="TEST_LISTED", actor="test"
    )
    listings = ListingRepository(db)
    band_listing = listings.create_listing(
        sku_id=sku.sku_id,
        channel_code=ChannelCode.BAND,
        account_id="default",
        remote_listing_id=f"band-{suffix}",
        remote_url=f"https://band.us/post/{suffix}",
        listed_price_krw=10_000,
        listing_status=ListingStatus.ACTIVE,
    )
    bunjang_listing_id: str | None = None
    if include_bunjang:
        bunjang = listings.create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            remote_listing_id=f"bunjang-{suffix}",
            remote_url=f"https://m.bunjang.co.kr/products/{suffix}",
            listed_price_krw=30_000,
            listing_status=ListingStatus.DELISTED,
        )
        bunjang_listing_id = bunjang.listing_id
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET attributes_json = ? WHERE sku_id = ?;",
                ('{"bunjang_hidden": true}', sku.sku_id),
            )
    uow.record_sold_and_lock_channels(
        SoldTransitionCommand(
            sku_id=sku.sku_id,
            sold_channel=ChannelCode.BAND,
            final_sold_price=10_000,
            actor="test",
            winning_listing_id=band_listing.listing_id,
            sold_reference_url=band_listing.remote_url,
            winning_bidder_name="구매자",
        )
    )
    with db.write_transaction() as conn:
        conn.execute(
            """UPDATE skus SET attributes_json = json_set(
                   attributes_json, '$.double_sale_warning', true,
                   '$.band_sold_confirmed', true
               ) WHERE sku_id = ?;""",
            (sku.sku_id,),
        )
    return sku.sku_id, bunjang_listing_id, band_listing.listing_id


def test_no_show_recovery_restocks_and_unhides_bunjang(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id, bunjang_listing_id, band_listing_id = _create_sold_sku(
        ledger_db, "NO-SHOW", include_bunjang=True
    )
    callback_targets: list[tuple[str, ...]] = []

    def unhide_callback(targets):
        callback_targets.append(tuple(targets))
        return {"changed_sku_ids": list(targets), "changed_count": len(targets)}

    summary = CrossChannelReconcileService(ledger_db).recover_no_show_or_return(
        [sku_id], reason="NO_SHOW", note="입금 기한 경과", unhide_callback=unhide_callback
    )

    sku = LedgerUnitOfWork(ledger_db).get_sku(sku_id)
    assert sku.state is SkuState.LISTED
    assert sku.sold_channel is None
    assert sku.final_sold_price is None
    assert sku.sold_at is None
    assert sku.sold_reference_url is None
    assert sku.attributes["last_sale_reversal"]["sold_channel"] == "band"
    assert sku.attributes["last_sale_reversal"]["sold_price_krw"] == 10_000
    assert sku.attributes["last_sale_reversal"]["reason"] == "NO_SHOW"
    assert "double_sale_warning" not in sku.attributes
    assert "band_sold_confirmed" not in sku.attributes
    assert callback_targets == [(sku_id,)]
    assert summary.recovered_count == 1
    assert summary.bunjang_unhidden_count == 1
    assert summary.band_relisting_ready_count == 1
    assert compute_sku_four_axis_status(sku).sale_settlement is (
        SaleSettlementAxis.CANCELLED_RESTOCKED
    )
    with ledger_db.read_connection() as conn:
        listings = conn.execute(
            "SELECT listing_id, listing_status FROM channel_listings WHERE sku_id = ?;",
            (sku_id,),
        ).fetchall()
        event = conn.execute(
            """SELECT event_type, from_state, to_state FROM sku_events
               WHERE sku_id = ? AND event_type = 'SKU_SALE_REVERSED_RESTOCKED';""",
            (sku_id,),
        ).fetchone()
    assert event is not None
    assert event["from_state"] == "SOLD"
    assert event["to_state"] == "LISTED"
    listing_status = {row["listing_id"]: row["listing_status"] for row in listings}
    assert listing_status[bunjang_listing_id] == ListingStatus.DELISTED.value
    assert listing_status[band_listing_id] == ListingStatus.DELISTED.value


def test_return_without_bunjang_is_ready_and_band_can_be_relisted(
    ledger_db: LedgerDatabase,
) -> None:
    sku_id, _, band_listing_id = _create_sold_sku(
        ledger_db, "RETURN", include_bunjang=False
    )
    summary = CrossChannelReconcileService(ledger_db).recover_no_show_or_return(
        [sku_id], reason="RETURN", unhide_bunjang=False
    )
    sku = LedgerUnitOfWork(ledger_db).get_sku(sku_id)
    assert sku.state is SkuState.READY
    assert sku.state is SkuState.ANALYZED
    assert summary.recovered_count == 1
    assert summary.band_relisting_ready_count == 1
    with ledger_db.read_connection() as conn:
        row = conn.execute(
            "SELECT listing_status FROM channel_listings WHERE listing_id = ?;",
            (band_listing_id,),
        ).fetchone()
    assert row["listing_status"] == ListingStatus.DELISTED.value


def test_non_sold_recovery_fails_without_mutation(ledger_db: LedgerDatabase) -> None:
    sku = LedgerUnitOfWork(ledger_db).register_sku(
        sku_code="NN-PR303B-NOT-SOLD",
        content_uid="pr303b-content-not-sold",
    )
    with pytest.raises(ValueError, match="must be SOLD"):
        LedgerUnitOfWork(ledger_db).restock_from_sale(
            RestockFromSaleCommand(sku_id=sku.sku_id, reason="NO_SHOW")
        )
    summary = CrossChannelReconcileService(ledger_db).recover_no_show_or_return(
        [sku.sku_id], unhide_bunjang=False
    )
    assert summary.recovered_count == 0
    assert summary.failed_count == 1
    assert LedgerUnitOfWork(ledger_db).get_sku(sku.sku_id).state is SkuState.SOURCED


def test_recovery_button_exists_and_hud_views_have_no_raw_sql(
    qapp: QApplication,
    ledger_db: LedgerDatabase,
) -> None:
    view = InventoryMatrixView(ledger_db)
    try:
        task = view._task
        if task is not None and task.isRunning():
            task.wait()
        assert view.session_tabs.tabText(3) == "💰 판매완료 · 숨김 대조"
        assert view.sold_reconcile_recover_button.text() == "↩ 노쇼 · 반품 원장 복구"
        paths = (
            Path(__file__).parents[2]
            / "src"
            / "nnos"
            / "hud"
            / "views"
            / "inventory_matrix_view.py",
            Path(__file__).parents[2]
            / "src"
            / "nnos"
            / "hud"
            / "views"
            / "inventory_matrix_reconcile_tab.py",
        )
        sql_tokens = re.compile(
            r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b",
            re.I | re.S,
        )
        for path in paths:
            tree = ast.parse(path.read_text(encoding="utf-8"))
            literals = [
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            ]
            assert not any(sql_tokens.search(value) for value in literals), path
    finally:
        view.close()
    _ = qapp

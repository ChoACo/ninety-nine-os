from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6.QtWidgets import QApplication

from nnos.domain.entities import SoldTransitionCommand
from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.unit_of_work import LedgerUnitOfWork


@pytest.fixture(scope="session")
def qapp() -> Iterator[QApplication]:
    app = QApplication.instance() or QApplication(["nnos-hud-tests"])
    yield app


@pytest.fixture
def ledger_db(tmp_path: Path) -> Iterator[LedgerDatabase]:
    db = LedgerDatabase(tmp_path / "hud-test.sqlite3")
    yield db
    db.close()


def create_sku(
    db: LedgerDatabase,
    suffix: str,
    *,
    sourcing_cost_krw: int = 5_000,
    target_state: SkuState = SkuState.LISTED,
) -> str:
    uow = LedgerUnitOfWork(db)
    sku = uow.register_sku(
        sku_code=f"NN-HUD-{suffix}",
        content_uid=f"hud-content-{suffix}",
        title=f"HUD item {suffix}",
        sourcing_cost_krw=sourcing_cost_krw,
        base_list_price_krw=30_000,
        band_list_price_krw=12_000,
    )
    state_sequence = (
        SkuState.PHOTOGRAPHED,
        SkuState.ANALYZED,
        SkuState.LISTED,
        SkuState.ROTATING,
    )
    if target_state != SkuState.SOURCED:
        for state in state_sequence:
            uow.transition_sku_state(
                sku.sku_id,
                state,
                event_type=f"TEST_{state.value}",
                actor="hud_test",
            )
            if state == target_state:
                break
    if target_state == SkuState.SOLD:
        uow.record_sold_and_lock_channels(
            SoldTransitionCommand(
                sku_id=sku.sku_id,
                sold_channel=ChannelCode.BAND,
                final_sold_price=12_000,
                actor="hud_test",
            )
        )
    elif target_state == SkuState.LIQUIDATED:
        from nnos.domain.entities import LiquidateTransitionCommand

        uow.liquidate_sku_and_delist_all(
            LiquidateTransitionCommand(
                sku_id=sku.sku_id,
                actor="hud_test",
                reason="fixture",
            )
        )
    return sku.sku_id


def create_exception_listing(
    db: LedgerDatabase,
    suffix: str,
    *,
    channel: ChannelCode = ChannelCode.BUNJANG,
) -> tuple[str, str]:
    sku_id = create_sku(db, suffix, target_state=SkuState.LISTED)
    from nnos.ledger.listing_repo import ListingRepository

    listing = ListingRepository(db).create_listing(
        sku_id=sku_id,
        channel_code=channel,
        listed_price_krw=30_000,
        listing_status=ListingStatus.RECONCILE_REQUIRED,
        remote_listing_id=f"remote-{suffix}",
        error_detail="원격 상태 확인 필요",
    )
    return sku_id, listing.listing_id

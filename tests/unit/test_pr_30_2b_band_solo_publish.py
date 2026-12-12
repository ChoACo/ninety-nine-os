from __future__ import annotations

import time
from pathlib import Path

from PyQt6.QtTest import QTest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import ChannelCode, ListingStatus, SkuState
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import CashflowService


def _create_sku(
    db: LedgerDatabase,
    suffix: str,
    *,
    base_price: int = 28_000,
    band_price: int = 0,
    attributes: dict[str, object] | None = None,
) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-30-2B-{suffix}",
        content_uid=f"pr-30-2b-{suffix}",
        title=f"테스트 상품 {suffix}",
        brand="테스트 브랜드",
        category="자켓",
        sourcing_cost_krw=5_000,
        base_list_price_krw=base_price,
        band_list_price_krw=band_price,
    )
    if attributes:
        SkuRepository(db).update_sku(
            sku.sku_id,
            expected_lock_version=sku.lock_version,
            attributes=attributes,
        )
    return sku.sku_id


def test_unlisted_ledger_sku_queues_band_only_without_bunjang_listing(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "band-solo.sqlite3")
    try:
        sku_id = _create_sku(db, "unlisted", band_price=17_000)
        result = CashflowService(db).enqueue_band_solo_reservations([sku_id])

        sku = SkuRepository(db).get_sku(sku_id)
        listings = ListingRepository(db).list_for_sku(sku_id)
        assert sku is not None
        assert sku.attributes["band_only"] is True
        assert sku.band_list_price_krw == 17_000
        assert not any(item.channel_code is ChannelCode.BUNJANG for item in listings)
        assert result["queued_count"] == 1
        assert result["queued"][0]["sku_id"] == sku_id
        assert any(item.channel_code is ChannelCode.BAND for item in listings)
    finally:
        db.close()


def test_sold_and_liquidated_skus_are_skipped(tmp_path: Path) -> None:
    db = LedgerDatabase(tmp_path / "band-solo-terminal.sqlite3")
    try:
        sold_id = _create_sku(db, "sold")
        liquidated_id = _create_sku(db, "liquidated")
        with db.write_transaction() as conn:
            conn.execute(
                "UPDATE skus SET state = ?, final_sold_price = ?, "
                "sold_channel = ? WHERE sku_id = ?;",
                (SkuState.SOLD.value, 1, ChannelCode.BUNJANG.value, sold_id),
            )
            conn.execute(
                "UPDATE skus SET state = ?, liquidated_at = ? WHERE sku_id = ?;",
                (
                    SkuState.LIQUIDATED.value,
                    "2026-12-01T00:00:00+09:00",
                    liquidated_id,
                ),
            )

        result = CashflowService(db).enqueue_band_solo_reservations(
            [sold_id, liquidated_id]
        )

        assert result["queued_count"] == 0
        assert result["skipped_count"] == 2
        assert {item["sku_id"] for item in result["skipped"]} == {
            sold_id,
            liquidated_id,
        }
        assert all(
            not ListingRepository(db).list_for_sku(sku_id)
            for sku_id in (sold_id, liquidated_id)
        )
    finally:
        db.close()


def test_active_bunjang_listing_preserves_simultaneous_distribution(
    tmp_path: Path,
) -> None:
    db = LedgerDatabase(tmp_path / "band-solo-active.sqlite3")
    try:
        sku_id = _create_sku(
            db,
            "active-bunjang",
            attributes={"band_only": True},
        )
        ListingRepository(db).create_listing(
            sku_id=sku_id,
            channel_code=ChannelCode.BUNJANG,
            account_id="default",
            listed_price_krw=28_000,
            listing_status=ListingStatus.ACTIVE,
            remote_listing_id="bunjang-active-30-2b",
        )

        result = CashflowService(db).enqueue_band_solo_reservations([sku_id])

        sku = SkuRepository(db).get_sku(sku_id)
        assert sku is not None
        assert sku.attributes["band_only"] is False
        assert result["queued_count"] == 1
        assert any(
            item.channel_code is ChannelCode.BUNJANG
            and item.listing_status is ListingStatus.ACTIVE
            for item in ListingRepository(db).list_for_sku(sku_id)
        )
    finally:
        db.close()


def test_studio_band_solo_button_calls_command_in_background(tmp_path: Path) -> None:
    app = QApplication.instance() or QApplication(["pr-30-2b-band-solo"])
    db = LedgerDatabase(tmp_path / "band-solo-studio.sqlite3")
    called: list[tuple[str, ...]] = []
    try:
        sku_id = _create_sku(db, "studio")

        def publish(sku_ids: object) -> dict[str, object]:
            called.append(tuple(str(value) for value in sku_ids))  # type: ignore[union-attr]
            return {"queued_count": 1, "failed_count": 0, "skipped_count": 0}

        view = StudioWorkspace(db, band_solo_publish_command=publish)  # type: ignore[arg-type]
        try:
            item = view.inventory_list.item(0)
            assert item is not None
            view.inventory_list.setCurrentItem(item)
            item.setSelected(True)
            view.band_solo_publish_button.click()
            deadline = time.monotonic() + 3
            while view._active_task is not None and time.monotonic() < deadline:
                QTest.qWait(10)

            assert called == [(sku_id,)]
        finally:
            view.close()
    finally:
        db.close()
    _ = app


def test_hud_view_files_contain_no_raw_sql() -> None:
    views_dir = Path(__file__).parents[2] / "src" / "nnos" / "hud" / "views"
    source_files = tuple(views_dir.glob("*.py"))
    assert source_files
    for source_path in source_files:
        source = source_path.read_text(encoding="utf-8")
        assert "read_connection(" not in source, source_path.name
        assert "write_transaction(" not in source, source_path.name
        assert ".execute(" not in source, source_path.name

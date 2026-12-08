from __future__ import annotations

from datetime import datetime
from pathlib import Path

from PyQt6.QtCore import Qt

from nnos.domain.entities import KST
from nnos.domain.enums import ChannelCode, ListingStatus
from nnos.hud.views.inventory_matrix_view import InventorySortProxyModel, InventoryTableModel
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import (
    InventoryMatrixFilters,
    InventoryMatrixRepository,
    InventoryMatrixRow,
)
from nnos.ledger.listing_repo import ListingRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_inventory_matrix_single_join_applies_filters_and_typed_fields(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "inventory-matrix.sqlite3") as db:
        sku = LedgerUnitOfWork(db).register_sku(
            sku_code="NN-MATRIX-1",
            content_uid="matrix-content-1",
            title="Vintage Brand Winter Coat",
            brand="Brand",
            category="코트",
            size="M",
            base_list_price_krw=48_000,
        )
        current = SkuRepository(db).get_sku(sku.sku_id)
        assert current is not None
        SkuRepository(db).update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            attributes={
                "market_tier": "HIGH_END",
                "visual_condition_grade": "A+",
                "garment_season": "WINTER",
                "ai_recommended_price_krw": 52_000,
                "bunjang_views": 56,
                "bunjang_likes": 4,
                "hashtags": ["빈티지", "겨울코트"],
            },
        )
        ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="PID-001",
            listed_price_krw=48_000,
            listing_status=ListingStatus.ACTIVE,
            last_synced_at="2026-12-01T12:00:00+09:00",
            published_at="2026-11-20T12:00:00+09:00",
        )
        statements: list[str] = []
        with db.read_connection() as conn:
            conn.set_trace_callback(statements.append)
        repository = InventoryMatrixRepository(db)
        filters = InventoryMatrixFilters(
            search="겨울코트",
            visibility="VISIBLE",
            sync="SYNCED",
            market_tier="HIGH_END",
            visual_grade="A+",
            season="PEAK",
            gender="MEN",
            category="코트",
            age="7+",
        )
        rows = repository.list_rows(filters, now=datetime(2026, 12, 7, tzinfo=KST))
        selects = [
            statement for statement in statements if statement.lstrip().upper().startswith("WITH")
        ]

        assert len(selects) == 2
        assert len(rows) == 1
        assert rows[0].sku_id == sku.sku_id
        assert rows[0].pid == "PID-001"
        assert rows[0].ai_price_krw == 52_000
        assert rows[0].season_status == "PEAK"
        assert rows[0].views == 56
        assert rows[0].likes == 4
        assert rows[0].daily_views == 56 / 17


def test_inventory_matrix_dirty_and_hidden_filters(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "inventory-matrix-state.sqlite3") as db:
        sku = LedgerUnitOfWork(db).register_sku(
            sku_code="NN-MATRIX-2",
            content_uid="matrix-content-2",
            title="Brand jacket",
            brand="Brand",
            category="자켓",
            base_list_price_krw=25_000,
        )
        current = SkuRepository(db).get_sku(sku.sku_id)
        assert current is not None
        SkuRepository(db).update_sku(
            sku.sku_id,
            expected_lock_version=current.lock_version,
            attributes={"bunjang_hidden": True, "bunjang_sync_dirty": True},
        )
        ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="PID-002",
            listed_price_krw=25_000,
            listing_status=ListingStatus.DELISTED,
        )
        repository = InventoryMatrixRepository(db)

        assert len(repository.list_rows(InventoryMatrixFilters(visibility="HIDDEN"))) == 1
        assert len(repository.list_rows(InventoryMatrixFilters(sync="DIRTY"))) == 1
        assert repository.list_rows(InventoryMatrixFilters(visibility="VISIBLE")) == []


def test_inventory_matrix_price_sort_is_continuous_across_database_pages(
    tmp_path: Path,
) -> None:
    with LedgerDatabase(tmp_path / "inventory-matrix-pagination.sqlite3") as db:
        unit_of_work = LedgerUnitOfWork(db)
        listings = ListingRepository(db)
        for index in range(120):
            sku = unit_of_work.register_sku(
                sku_code=f"NN-SORT-{index:03d}",
                content_uid=f"sort-content-{index:03d}",
                title=f"Sorted item {index:03d}",
                base_list_price_krw=1_000 + index,
            )
            listings.create_listing(
                sku_id=sku.sku_id,
                channel_code=ChannelCode.BUNJANG,
                remote_listing_id=f"PID-SORT-{index:03d}",
                listed_price_krw=1_000 + index,
                listing_status=ListingStatus.ACTIVE,
            )

        repository = InventoryMatrixRepository(db)
        first_page, total = repository.list_page(
            page=1, page_size=50, sort_by="현재가", sort_dir="DESC"
        )
        second_page, second_total = repository.list_page(
            page=2, page_size=50, sort_by="현재가", sort_dir="DESC"
        )

        assert total == second_total == 120
        assert len(first_page) == len(second_page) == 50
        assert first_page[0].price_krw == 1_119
        assert first_page[-1].price_krw >= second_page[0].price_krw
        assert [row.price_krw for row in first_page + second_page] == sorted(
            (row.price_krw for row in first_page + second_page), reverse=True
        )


def test_inventory_matrix_uses_primary_media_without_extra_queries(tmp_path: Path) -> None:
    with LedgerDatabase(tmp_path / "inventory-matrix-media.sqlite3") as db:
        sku = LedgerUnitOfWork(db).register_sku(
            sku_code="NN-MATRIX-3",
            content_uid="matrix-content-3",
            title="Brand top",
            brand="Brand",
            category="티셔츠",
        )
        with db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO sku_media (
                    media_id, sku_id, sort_order, shot_type, media_role,
                    original_path, original_sha256, is_primary, created_at
                ) VALUES (?, ?, 0, 'FRONT', 'ORIGINAL', ?, ?, 1, ?);
                """,
                (
                    "media-matrix-3",
                    sku.sku_id,
                    str(tmp_path / "front.jpg"),
                    "a" * 64,
                    "2026-12-01T00:00:00+09:00",
                ),
            )
        ListingRepository(db).create_listing(
            sku_id=sku.sku_id,
            channel_code=ChannelCode.BUNJANG,
            remote_listing_id="PID-MEDIA",
            listed_price_krw=20_000,
            listing_status=ListingStatus.ACTIVE,
        )
        rows = InventoryMatrixRepository(db).list_rows()
        assert rows[0].thumbnail_path == str(tmp_path / "front.jpg")


def test_inventory_table_model_has_sixteen_columns_checked_ids_and_numeric_sort() -> None:
    def row(sku_id: str, price: int) -> InventoryMatrixRow:
        return InventoryMatrixRow(
            sku_id=sku_id,
            pid=sku_id,
            title=f"상품 {sku_id}",
            brand="Brand",
            category="코트",
            gender_target="MEN",
            size="M",
            market_tier="MAINSTREAM",
            visual_grade="A",
            sku_state="LISTED",
            season_status="PEAK",
            price_krw=price,
            ai_price_krw=None,
            listing_status="ACTIVE",
            hidden=False,
            sync_status="SYNCED",
            registered_at="2026-12-01T00:00:00+09:00",
            age_days=6,
            views=price,
            likes=0,
            thumbnail_path=None,
            tags=(),
            lock_version=1,
        )

    model = InventoryTableModel()
    model.set_rows([row("sku-expensive", 90_000), row("sku-cheap", 15_000)])
    assert model.columnCount() == 16
    assert model.data(model.index(0, 10)) == "90,000원"
    assert model.setData(model.index(1, 0), Qt.CheckState.Checked, Qt.ItemDataRole.CheckStateRole)
    assert model.checked_sku_ids == ("sku-cheap",)

    proxy = InventorySortProxyModel()
    proxy.setSourceModel(model)
    proxy.sort(10, Qt.SortOrder.AscendingOrder)
    first_source = proxy.mapToSource(proxy.index(0, 10))
    assert model.rows[first_source.row()].sku_id == "sku-cheap"
    model.close()

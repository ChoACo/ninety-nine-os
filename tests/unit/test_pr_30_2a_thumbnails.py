from __future__ import annotations

import re
from pathlib import Path

import pytest
from PyQt6.QtCore import QSize
from PyQt6.QtGui import QIcon, QImage
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import GenderTarget, ShotType, SkuState
from nnos.hud.thumbnail_cache import ThumbnailIconCache
from nnos.hud.views.cashflow_liquidation_view import CashflowLiquidationView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.inventory_matrix_repo import InventoryMatrixRepository
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork
from nnos.services.cashflow_service import CashflowPolicy, CashflowService

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-2a-tests"])


@pytest.fixture
def ledger_db(tmp_path: Path):
    db = LedgerDatabase(tmp_path / "thumbnail-test.sqlite3")
    yield db
    db.close()


def _make_image(path: Path) -> Path:
    image = QImage(96, 48, QImage.Format.Format_RGB32)
    image.fill(0x00AA44)
    assert image.save(str(path))
    return path


def _make_sku(db: LedgerDatabase, suffix: str, *, state: SkuState) -> str:
    sku = LedgerUnitOfWork(db).register_sku(
        sku_code=f"NN-PR302A-{suffix}",
        content_uid=f"pr-302a-{suffix}",
        title=f"썸네일 상품 {suffix}",
        brand="테스트브랜드",
        size="M",
        category="자켓",
        gender_target=GenderTarget.UNISEX,
        base_list_price_krw=30_000,
    )
    with db.write_transaction() as conn:
        conn.execute(
            """UPDATE skus SET state = ?, sold_channel = 'band',
                      final_sold_price = 10000 WHERE sku_id = ?;""",
            (state.value, sku.sku_id),
        )
    return sku.sku_id


def _add_thumbnail(db: LedgerDatabase, sku_id: str, image_path: Path) -> None:
    SkuRepository(db).add_media(
        sku_id=sku_id,
        original_path=str(image_path),
        original_sha256=f"sha-{sku_id}",
        shot_type=ShotType.FRONT,
        is_primary=True,
        studio_path=str(image_path),
    )


def _wait_for_inventory_view(view: InventoryMatrixView) -> None:
    task = getattr(view, "_task", None)
    if task is not None and task.isRunning():
        task.wait()


def test_thumbnail_icon_cache_decodes_local_image_and_handles_missing_file(
    qapp: QApplication, tmp_path: Path
) -> None:
    image_path = _make_image(tmp_path / "valid.png")
    cache = ThumbnailIconCache(max_entries=2)

    icon = cache.icon(image_path)
    pixmap = cache.pixmap(image_path)
    missing = cache.icon(tmp_path / "missing.png")

    assert isinstance(icon, QIcon)
    assert not icon.isNull()
    assert not pixmap.isNull()
    assert pixmap.width() <= 52 and pixmap.height() <= 52
    assert not missing.isNull()
    assert not missing.pixmap(QSize(48, 48)).isNull()


def test_inventory_matrix_repositories_return_representative_thumbnail_paths(
    ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    image_path = _make_image(tmp_path / "sku.png")
    sold_id = _make_sku(ledger_db, "SOLD", state=SkuState.SOLD)
    open_id = _make_sku(ledger_db, "OPEN", state=SkuState.LISTED)
    _add_thumbnail(ledger_db, sold_id, image_path)
    _add_thumbnail(ledger_db, open_id, image_path)

    repo = InventoryMatrixRepository(ledger_db)
    reconcile_rows = repo.load_sold_reconcile_rows()
    scan_rows = repo.load_band_scan_rows()

    sold_row = next(row for row in reconcile_rows if row["sku_id"] == sold_id)
    scan_sku = next(row for row in scan_rows.skus if row.sku_id == open_id)
    assert sold_row["thumbnail_path"] == str(image_path)
    assert scan_sku.thumbnail_path == str(image_path)


def test_all_three_hud_tables_render_thumbnail_icons(
    qapp: QApplication, ledger_db: LedgerDatabase, tmp_path: Path
) -> None:
    image_path = _make_image(tmp_path / "view.png")
    sold_id = _make_sku(ledger_db, "VIEW-SOLD", state=SkuState.SOLD)
    open_id = _make_sku(ledger_db, "VIEW-OPEN", state=SkuState.LISTED)
    _add_thumbnail(ledger_db, sold_id, image_path)
    _add_thumbnail(ledger_db, open_id, image_path)

    inventory = InventoryMatrixView(ledger_db)
    cashflow = CashflowLiquidationView(ledger_db)
    try:
        _wait_for_inventory_view(inventory)
        inventory._render_band_sold_rows(
            [
                {
                    "account_id": "default",
                    "status_label": "낙찰 확정",
                    "sold_price_krw": 10_000,
                    "list_price_krw": 12_000,
                    "posted_at": "2026-12-12T12:00:00+09:00",
                    "title": "밴드 상품",
                    "size": "M",
                    "comment_count": 1,
                    "winning_or_last_comment": "낙찰",
                    "post_url": "https://www.band.us/post/test",
                    "matched_sku_id": open_id,
                    "matched_sku_title": "썸네일 상품 VIEW-OPEN",
                    "matched_sku_thumbnail": str(image_path),
                    "match_rationale": "테스트 매칭",
                }
            ]
        )
        inventory._render_sold_reconcile_rows(
            InventoryMatrixRepository(ledger_db).list_sold_reconcile_rows()
        )

        candidate = next(
            item
            for item in CashflowService(ledger_db).list_candidates(
                policy=CashflowPolicy(exclude_new_sourcing=False)
            )
            if item.sku_id == open_id
        )
        assert candidate.thumbnail_path == str(image_path)
        cashflow._candidates = [candidate]
        cashflow._candidate_by_id = {candidate.sku_id: candidate}
        cashflow._selected_ids = {candidate.sku_id}
        cashflow._render_table()
        cashflow._band_candidates = [candidate]
        cashflow._band_selected_ids = {candidate.sku_id}
        cashflow._render_band_table()

        band_item = inventory.band_sold_table.item(0, 7)
        reconcile_row = next(
            index
            for index in range(inventory.sold_reconcile_table.rowCount())
            if inventory.sold_reconcile_table.item(index, 0).data(256) == sold_id
        )
        reconcile_item = inventory.sold_reconcile_table.item(reconcile_row, 1)
        cashflow_item = cashflow.table.item(0, 2)
        rotation_item = cashflow.band_table.item(0, 2)
        for item in (band_item, reconcile_item, cashflow_item, rotation_item):
            assert item is not None
            assert not item.icon().isNull()
            assert not item.icon().pixmap(QSize(48, 48)).isNull()
        assert inventory.band_sold_table.rowHeight(0) >= 56
        assert inventory.sold_reconcile_table.rowHeight(reconcile_row) >= 56
        assert cashflow.table.rowHeight(0) >= 56
        assert cashflow.band_table.rowHeight(0) >= 56
    finally:
        inventory.close()
        cashflow.close()


def test_hud_views_contain_no_raw_sql() -> None:
    sql_pattern = re.compile(
        r"\b(?:SELECT\s+.+?\s+FROM|INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM)\b",
        re.IGNORECASE | re.DOTALL,
    )
    sources = (_ROOT / "src/nnos/hud/views").rglob("*.py")
    matches = [
        str(path.relative_to(_ROOT))
        for path in sources
        if sql_pattern.search(path.read_text(encoding="utf-8"))
    ]
    assert matches == []

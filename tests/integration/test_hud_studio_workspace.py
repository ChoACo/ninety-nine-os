from __future__ import annotations

from PyQt6.QtGui import QPixmap

from nnos.domain.enums import GenderTarget
from nnos.hud.views.studio_workspace import StudioWorkspace
from nnos.hud.widgets.image_canvas import AspectImageCanvas
from nnos.ledger.sku_repo import SkuRepository
from nnos.ledger.unit_of_work import LedgerUnitOfWork


def test_studio_lists_transferred_inventory_and_saves_edits(
    qapp: object, ledger_db: object
) -> None:
    uow = LedgerUnitOfWork(ledger_db)  # type: ignore[arg-type]
    repository = SkuRepository(ledger_db)  # type: ignore[arg-type]
    first_sku_id = ""
    for index in range(43):
        sku = uow.register_sku(
            sku_code=f"NN-TRANSFER-{index:03d}",
            content_uid=f"transfer-content-{index:03d}",
            title=f"Transferred garment {index:03d}",
            base_list_price_krw=20_000,
            gender_target=GenderTarget.UNISEX,
        )
        if index == 0:
            first_sku_id = sku.sku_id

    workspace = StudioWorkspace(
        ledger_db,  # type: ignore[arg-type]
        save_command=lambda sku_id, version, fields: repository.update_sku(
            sku_id, expected_lock_version=version, **fields
        ),
    )
    assert workspace.inventory_list.count() == 43
    target_row = next(
        row
        for row in range(workspace.inventory_list.count())
        if workspace.inventory_list.item(row).data(256) == first_sku_id
    )
    workspace.inventory_list.setCurrentRow(target_row)
    workspace.price_input.setValue(37_000)
    workspace.brand_input.setText("Studio Brand")
    workspace.save_current()

    saved = repository.get_sku(first_sku_id)
    assert saved is not None
    assert saved.base_list_price_krw == 37_000
    assert saved.band_list_price_krw == 37_000
    assert saved.brand == "Studio Brand"
    workspace.close()
    _ = qapp


def test_aspect_canvas_retains_original_size_when_resized(qapp: object) -> None:
    canvas = AspectImageCanvas()
    original = QPixmap(320, 240)
    original.fill()
    canvas.set_pixmap(original)
    original_size = canvas.source_pixmap.size()

    for width, height in ((640, 480), (1280, 720), (240, 900), (320, 240)) * 3:
        canvas.resize(width, height)
        assert canvas.source_pixmap.size() == original_size
        assert canvas.source_pixmap.size() == original.size()
    canvas.close()
    _ = qapp

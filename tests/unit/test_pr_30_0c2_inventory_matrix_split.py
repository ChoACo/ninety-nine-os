from __future__ import annotations

import importlib
import re
from pathlib import Path

from nnos.hud.views.inventory_matrix_band_tab import BandSessionTabMixin
from nnos.hud.views.inventory_matrix_models import (
    InventoryMatrixRow,
    InventorySortProxyModel,
    InventoryTableModel,
)
from nnos.hud.views.inventory_matrix_reconcile_tab import SoldReconcileTabMixin
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView


def test_inventory_matrix_modules_and_legacy_exports_are_importable() -> None:
    modules = (
        "nnos.hud.views.inventory_matrix_models",
        "nnos.hud.views.inventory_matrix_band_tab",
        "nnos.hud.views.inventory_matrix_reconcile_tab",
        "nnos.hud.views.inventory_matrix_view",
    )
    for module_name in modules:
        assert importlib.import_module(module_name) is not None

    legacy_view_module = importlib.import_module(
        "nnos.hud.views.inventory_matrix_view"
    )
    assert legacy_view_module.InventoryMatrixView is InventoryMatrixView
    assert legacy_view_module.InventoryMatrixRow is InventoryMatrixRow
    assert legacy_view_module.InventoryTableModel is InventoryTableModel
    assert legacy_view_module.InventorySortProxyModel is InventorySortProxyModel
    assert issubclass(InventoryMatrixView, BandSessionTabMixin)
    assert issubclass(InventoryMatrixView, SoldReconcileTabMixin)


def test_inventory_matrix_split_has_size_and_no_raw_sql_regressions() -> None:
    views_dir = Path(__file__).resolve().parents[2] / "src/nnos/hud/views"
    view_file = views_dir / "inventory_matrix_view.py"
    assert len(view_file.read_text(encoding="utf-8").splitlines()) <= 1_200

    raw_sql = re.compile(r"read_connection\s*\(|write_transaction\s*\(|\.execute\s*\(")
    split_view_files = (
        "inventory_matrix_models.py",
        "inventory_matrix_band_tab.py",
        "inventory_matrix_reconcile_tab.py",
        "inventory_matrix_view.py",
    )
    for filename in split_view_files:
        source = (views_dir / filename).read_text(encoding="utf-8")
        assert raw_sql.search(source) is None, filename

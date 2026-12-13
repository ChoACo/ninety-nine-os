"""PR-46 tests: auto-clear checked inventory selections after bulk task completion."""

from __future__ import annotations

from pathlib import Path

import pytest
from PyQt6.QtWidgets import QApplication, QMessageBox

from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_finish_task_clears_selection_on_clean_success_and_keeps_failed(
    tmp_path: Path, qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    del qt_app
    db = LedgerDatabase(tmp_path / "nnos_pr46.sqlite3")
    db.migrate()

    view = InventoryMatrixView(db, defer_initial_load=True)
    monkeypatch.setattr(
        QMessageBox, "information", lambda *_a, **_kw: QMessageBox.StandardButton.Ok
    )
    monkeypatch.setattr(QMessageBox, "warning", lambda *_a, **_kw: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(view, "reload", lambda *_a, **_kw: None)
    monkeypatch.setattr(view, "refresh_sku_ids", lambda *_a, **_kw: None)

    # 1) Full success -> all selections cleared automatically
    view.model.set_checked_sku_ids(("sku-1", "sku-2"), checked=True)
    view._task_action = "bulk"
    view._finish_task(
        True,
        {
            "applied_count": 2,
            "failed_count": 0,
            "skipped_count": 0,
            "changed_sku_ids": ["sku-1", "sku-2"],
        },
    )
    assert view.model.checked_sku_ids == ()

    # 2) Partial failure -> succeeded items unchecked, failed item remains checked
    view.model.set_checked_sku_ids(("sku-1", "sku-2"), checked=True)
    view._task_action = "bulk"
    view._finish_task(
        True,
        {
            "applied_count": 1,
            "failed_count": 1,
            "skipped_count": 0,
            "changed_sku_ids": ["sku-1"],
            "failed": [{"sku_id": "sku-2", "error": "timeout"}],
        },
    )
    assert view.model.checked_sku_ids == ("sku-2",)

    # 3) Hard failure -> selection preserved
    view._task_action = "bulk"
    view._finish_task(False, "network error")
    assert view.model.checked_sku_ids == ("sku-2",)

    view.prepare_shutdown()
    view.close()

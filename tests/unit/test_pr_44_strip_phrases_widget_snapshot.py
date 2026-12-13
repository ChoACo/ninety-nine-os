"""PR-44 regression test: dialog widgets must be snapshotted before worker thread launch."""

from __future__ import annotations

import gc
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication, QDialog

from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_strip_phrases_worker_does_not_touch_deleted_qcheckbox(
    tmp_path: Path, qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr44.sqlite3")
    db.migrate()

    calls: list[dict[str, Any]] = []

    def fake_strip(
        sku_ids: Any,
        phrases: list[str],
        *,
        clean_os: bool,
        clean_bunjang: bool,
        clean_band: bool,
        mark_bunjang_dirty: bool,
        progress_callback: Any = None,
    ) -> dict[str, Any]:
        del progress_callback
        calls.append(
            {
                "sku_ids": sku_ids,
                "phrases": phrases,
                "clean_os": clean_os,
                "clean_bunjang": clean_bunjang,
                "clean_band": clean_band,
                "mark_bunjang_dirty": mark_bunjang_dirty,
            }
        )
        return {"changed_count": 1, "failed_count": 0, "skipped_count": 0}

    runtime = SimpleNamespace(strip_phrases_from_skus=fake_strip)
    view = InventoryMatrixView(db, runtime=runtime, defer_initial_load=True)

    captured_ops: list[Any] = []
    monkeypatch.setattr(
        view,
        "_launch",
        lambda _title, op, session_context=None: captured_ops.append(op),
    )

    def accept_and_schedule_delete(dialog: QDialog) -> int:
        dialog.deleteLater()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(QDialog, "exec", accept_and_schedule_delete)

    view._run_strip_phrases(("sku-1", "sku-2"))
    # Force C++ QDialog & child QCheckBox deletion before running the worker closure
    qt_app.processEvents()
    gc.collect()
    qt_app.processEvents()

    assert len(captured_ops) == 1
    result = captured_ops[0](lambda *_a: None)
    assert result["changed_count"] == 1
    assert len(calls) == 1
    assert calls[0]["sku_ids"] == ["sku-1", "sku-2"]
    assert calls[0]["phrases"] == ["당일배송", "급매", "당일발송"]
    assert calls[0]["clean_os"] is True
    assert calls[0]["clean_bunjang"] is True
    assert calls[0]["clean_band"] is True

    view.prepare_shutdown()
    view.close()


def test_price_adjustment_worker_does_not_touch_deleted_spinbox(
    tmp_path: Path, qt_app: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = LedgerDatabase(tmp_path / "nnos_pr44_price.sqlite3")
    db.migrate()

    calls: list[dict[str, Any]] = []

    def fake_adjust(
        sku_ids: list[str],
        *,
        progress_callback: Any = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        del progress_callback
        calls.append({"sku_ids": sku_ids, **kwargs})
        return {"changed_count": len(sku_ids), "failed_count": 0, "skipped_count": 0}

    runtime = SimpleNamespace(adjust_bunjang_prices=fake_adjust)
    view = InventoryMatrixView(db, runtime=runtime, defer_initial_load=True)

    captured_ops: list[Any] = []
    monkeypatch.setattr(
        view,
        "_launch",
        lambda _title, op, session_context=None: captured_ops.append(op),
    )

    def accept_and_schedule_delete(dialog: QDialog) -> int:
        dialog.deleteLater()
        return int(QDialog.DialogCode.Accepted)

    monkeypatch.setattr(QDialog, "exec", accept_and_schedule_delete)

    view._run_price_adjustment(("sku-1",))
    qt_app.processEvents()
    gc.collect()
    qt_app.processEvents()

    assert len(captured_ops) == 1
    result = captured_ops[0](lambda *_a: None)
    assert result["changed_count"] == 1
    assert calls == [{"sku_ids": ["sku-1"], "amount_krw": 0}]

    view.prepare_shutdown()
    view.close()

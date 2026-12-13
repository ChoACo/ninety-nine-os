"""PR-49 tests: clean-slate reanalyze button & Gemini HTTP 403 block fallback."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication

from nnos.domain.enums import SkuState
from nnos.hud.widgets.integrated_product_dialog import IntegratedProductDialog
from nnos.intelligence.openrouter_client import OpenRouterClient, OpenRouterHttpError
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.sku_repo import SkuRepository


@pytest.fixture(scope="module")
def qt_app() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)
    return app


def test_integrated_product_dialog_has_clean_reanalyze_button_routing_force_refresh(
    tmp_path: Path, qt_app: QApplication
) -> None:
    del qt_app
    db = LedgerDatabase(tmp_path / "nnos_pr49.sqlite3")
    db.migrate()
    sku = SkuRepository(db).create_sku(
        sku_code="SKU-49-1",
        content_uid="uid-49-1",
        title="[F1] ab.f.z 배색 롱 원피스",
        brand="ab.f.z",
        base_list_price_krw=23000,
        state=SkuState.LISTED,
    )

    calls: list[tuple[tuple[str, ...], bool]] = []

    def fake_analyze(sku_ids: tuple[str, ...], *, force_refresh: bool = False) -> tuple[str, ...]:
        calls.append((sku_ids, force_refresh))
        return sku_ids

    runtime = SimpleNamespace(analyze_studio_skus=fake_analyze)
    dlg = IntegratedProductDialog(db, sku.sku_id, runtime=runtime)

    assert dlg.reanalyze_button.isEnabled()
    assert dlg.clean_reanalyze_button.isEnabled()
    assert "캐시 무시 재분석" in dlg.clean_reanalyze_button.text()

    normal_runner = dlg._resolve_reanalyze_runner(force_refresh=False)
    clean_runner = dlg._resolve_reanalyze_runner(force_refresh=True)
    assert normal_runner is not None
    assert clean_runner is not None

    normal_runner(sku.sku_id)
    clean_runner(sku.sku_id)
    assert calls == [((sku.sku_id,), False), ((sku.sku_id,), True)]
    dlg.close()


def test_openrouter_http_403_gemini_block_triggers_fallback_but_auth_error_does_not() -> None:
    blocked_err: Any = OpenRouterHttpError(403, "Gemini blocked the request: OTHER")
    auth_err: Any = OpenRouterHttpError(403, "Invalid API key or forbidden account")

    assert OpenRouterClient._is_endpoint_unavailable(blocked_err) is True
    assert OpenRouterClient._is_endpoint_unavailable(auth_err) is False

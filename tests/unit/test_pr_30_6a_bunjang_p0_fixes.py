from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
from PyQt6.QtWidgets import QApplication, QSizePolicy, QWidget

from nnos.channels.bunjang.adapter import BunjangAdapter
from nnos.channels.bunjang.proshop_common import _PreparedBunjangEdit
from nnos.hud.views.bunjang_workspace_view import BunjangWorkspaceView
from nnos.hud.views.dashboard_view import DashboardView
from nnos.hud.views.inventory_matrix_view import InventoryMatrixView
from nnos.ledger.connection import LedgerDatabase


@pytest.fixture
def qapp() -> QApplication:
    return QApplication.instance() or QApplication(["nnos-pr-30-6a-tests"])


def test_normal_view_snapshot_recovers_after_empty_headers() -> None:
    expected_headers = ["상품번호", "상품명", "가격", "상품 설명"]
    verified_snapshot = {
        "headers": expected_headers,
        "rows": [
            {
                "상품번호": "PID-1",
                "상품명": "테스트 상품",
                "가격": "12,000원",
                "상품 설명": "테스트 설명",
            }
        ],
    }

    class FakePage:
        def __init__(self) -> None:
            self.snapshots: list[dict[str, Any]] = [
                {"headers": [], "rows": []},
                {"headers": [], "rows": []},
                verified_snapshot,
            ]
            self.scripts: list[str] = []

        def evaluate(self, script: str) -> dict[str, Any]:
            self.scripts.append(script)
            return self.snapshots.pop(0)

        def wait_for_function(self, _script: str, *, timeout: int) -> None:
            assert timeout == 1_200
            raise TimeoutError("table has not rendered")

        def wait_for_timeout(self, _milliseconds: int) -> None:
            pass

    class TestEditor(BunjangAdapter):
        def _restore_proshop_normal_view(self, _page: object) -> None:
            self.restore_count += 1

    editor = object.__new__(TestEditor)
    editor._verify_timeout_ms = 100
    editor._poll_interval_ms = 1
    editor.restore_count = 0
    prepared = _PreparedBunjangEdit(
        item=None,  # type: ignore[arg-type]
        remote_id="PID-1",
        title="테스트 상품",
        price_krw=12_000,
        description="테스트 설명",
        tags=(),
        image_paths=(),
        update_images=False,
    )
    page = FakePage()

    assert editor._verify_proshop_normal_view(page, [prepared]) == {}
    assert editor.restore_count == 1
    assert "thead th'" in page.scripts[0]
    assert not editor._has_proshop_normal_view_headers(
        {"headers": [*expected_headers, "가격"]}, expected_headers
    )


def test_bunjang_workspace_panel_layout_and_manual_sync_only(
    qapp: QApplication, tmp_path: Path
) -> None:
    db = LedgerDatabase(tmp_path / "pr-30-6a.sqlite3")
    matrix = InventoryMatrixView(db)
    dashboard = DashboardView()
    panel = matrix.take_bunjang_session_tab()
    operations = dashboard.take_bunjang_operations_panel()
    workspace = BunjangWorkspaceView(
        operations,
        panel,
        QWidget(),
        QWidget(),
    )

    assert panel.isHidden() is False
    assert (
        operations.sizePolicy().verticalPolicy()
        == QSizePolicy.Policy.Maximum
    )
    assert dashboard.auto_sync_toggle.isHidden()
    assert dashboard.auto_sync_interval.isHidden()
    assert dashboard.auto_sync_status.isHidden()
    assert dashboard.auto_sync_settings == (False, 0)
    assert workspace.count() == 3

    workspace.close()
    dashboard.close()
    matrix.close()
    db.close()


def test_hud_views_contain_no_raw_sql() -> None:
    views_directory = Path(__file__).parents[2] / "src" / "nnos" / "hud" / "views"
    sql_statement = re.compile(
        r"^\s*(?:SELECT\b|INSERT\s+INTO\b|UPDATE\s+\w+\s+SET\b|DELETE\s+FROM\b)",
        re.IGNORECASE | re.MULTILINE,
    )

    offenders = [
        str(path.relative_to(views_directory))
        for path in views_directory.rglob("*.py")
        if sql_statement.search(path.read_text(encoding="utf-8"))
    ]

    assert offenders == []

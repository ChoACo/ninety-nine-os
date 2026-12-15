"""PR-117 Track C-2 unit tests: ProshopEditMixin & CashflowLiquidationView modularization."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def _class_methods(rel_path: str, class_name: str) -> set[str]:
    tree = ast.parse((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
    cls = next(
        n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == class_name
    )
    return {
        n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def test_proshop_edit_split_preserves_full_api_and_line_budget() -> None:
    core_path = REPO_ROOT / "src/nnos/channels/bunjang/proshop_edit.py"
    helpers_path = REPO_ROOT / "src/nnos/channels/bunjang/proshop_edit_helpers.py"
    verif_path = REPO_ROOT / "src/nnos/channels/bunjang/proshop_edit_verification.py"

    assert len(core_path.read_text(encoding="utf-8").splitlines()) < 1_300
    assert helpers_path.is_file()
    assert verif_path.is_file()

    combined = (
        _class_methods("src/nnos/channels/bunjang/proshop_edit.py", "ProshopEditMixin")
        | _class_methods(
            "src/nnos/channels/bunjang/proshop_edit_helpers.py", "ProshopEditHelpersMixin"
        )
        | _class_methods(
            "src/nnos/channels/bunjang/proshop_edit_verification.py",
            "ProshopEditVerificationMixin",
        )
    )
    expected = {
        "update_price",
        "update_listings_in_proshop_edit_mode",
        "_edit_proshop_row",
        "update_listing_full",
        "_open_proshop_edit_mode",
        "_ensure_proshop_edit_mode",
        "_save_proshop_edit_page",
        "_verify_proshop_page",
        "_verify_proshop_normal_view",
        "_restore_proshop_normal_view",
        "_recover_after_proshop_row_failure",
    }
    assert expected.issubset(combined)


def test_cashflow_liquidation_split_preserves_full_api_and_hud_invariants() -> None:
    core_path = REPO_ROOT / "src/nnos/hud/views/cashflow_liquidation_view.py"
    band_path = REPO_ROOT / "src/nnos/hud/views/cashflow_band_mixin.py"
    table_path = REPO_ROOT / "src/nnos/hud/views/cashflow_table_mixin.py"

    assert len(core_path.read_text(encoding="utf-8").splitlines()) < 1_300
    assert band_path.is_file()
    assert table_path.is_file()

    # Hard invariant: zero sqlite3 imports inside src/nnos/hud/
    for path in (core_path, band_path, table_path):
        src = path.read_text(encoding="utf-8")
        assert "import sqlite3" not in src
        assert "from sqlite3" not in src

    combined = (
        _class_methods(
            "src/nnos/hud/views/cashflow_liquidation_view.py", "CashflowLiquidationView"
        )
        | _class_methods("src/nnos/hud/views/cashflow_band_mixin.py", "CashflowBandMixin")
        | _class_methods("src/nnos/hud/views/cashflow_table_mixin.py", "CashflowTableMixin")
    )
    expected = {
        "reload",
        "current_policy",
        "selected_candidates",
        "selected_band_candidates",
        "take_band_reservation_tab",
        "cancel_running_task",
        "run_band_daily_sync_and_learn",
        "_render_table",
        "_render_band_table",
        "_finish_band",
        "_finish_bunjang",
    }
    assert expected.issubset(combined)

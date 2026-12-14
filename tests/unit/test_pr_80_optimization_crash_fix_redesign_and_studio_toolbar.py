"""PR-80: Optimization crash fix, multi-select/delete redesign, and Studio toolbar slimming."""

from __future__ import annotations

import ast
import importlib
import sys
import types
from pathlib import Path

from nnos.domain.enums import SkuState
from nnos.ledger.connection import LedgerDatabase
from nnos.ledger.optimization_repo import OptimizationProposalRepository
from nnos.ledger.sku_repo import SkuRepository

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_db(tmp_path: Path) -> LedgerDatabase:
    db = LedgerDatabase(tmp_path / "nnos.sqlite3")
    db.migrate()
    return db


def test_optimization_repo_delete_clear_and_status_counts(tmp_path: Path) -> None:
    db = _make_db(tmp_path)
    sku_repo = SkuRepository(db)
    opt_repo = OptimizationProposalRepository(db)

    with db.write_transaction():
        sku1 = sku_repo.create_sku(
            sku_code="NN-OPT-1",
            content_uid="uid-opt-1",
            title="[L] Nike Jacket",
            base_list_price_krw=50_000,
            state=SkuState.LISTED,
        )
        sku2 = sku_repo.create_sku(
            sku_code="NN-OPT-2",
            content_uid="uid-opt-2",
            title="[M] Polo Shirt",
            base_list_price_krw=30_000,
            state=SkuState.LISTED,
        )

    p1 = opt_repo.upsert_pending_proposal(
        sku_id=sku1.sku_id,
        proposal_type="PRICE",
        diagnosis_code="PRICE_RESISTANCE",
        reason_text="가격 저항선",
        current_payload={"title": sku1.title, "base_list_price_krw": 50_000},
        proposed_payload={"title": sku1.title, "base_list_price_krw": 45_000},
    )
    p2 = opt_repo.upsert_pending_proposal(
        sku_id=sku2.sku_id,
        proposal_type="PRICE",
        diagnosis_code="LOW_CONVERSION",
        reason_text="매력도 보강",
        current_payload={"title": sku2.title, "base_list_price_krw": 30_000},
        proposed_payload={"title": sku2.title, "base_list_price_krw": 27_000},
    )
    opt_repo.reject_proposal(p2.proposal_id, "테스트 반려")

    counts = opt_repo.status_counts()
    assert counts["PENDING"] == 1
    assert counts["REJECTED"] == 1
    assert counts["APPROVED"] == 0

    deleted = opt_repo.delete_proposals((p1.proposal_id,))
    assert deleted == 1
    assert opt_repo.get_proposal(p1.proposal_id) is None
    assert opt_repo.status_counts()["PENDING"] == 0

    cleared = opt_repo.clear_proposals("REJECTED")
    assert cleared == 1
    assert opt_repo.list_proposals(None) == []


def test_optimization_center_no_runtime_crash_and_redesign_ast() -> None:
    oc_src = (REPO_ROOT / "src/nnos/hud/views/optimization_center.py").read_text(encoding="utf-8")
    ast.parse(oc_src)
    # P0 crash bug eliminated: OptimizationCenter must never reference non-existent self._runtime
    assert "self._runtime" not in oc_src
    assert "self._session_coordinator" in oc_src
    assert "def set_session_coordinator(" in oc_src
    # Multi-select, filter, sort, search, delete & price nudge controls present
    for token in (
        "self.diagnosis_filter",
        "self.sort_combo",
        "self.search_input",
        "self.select_all_checkbox",
        "self.approve_checked_button",
        "self.apply_checked_now_button",
        "self.reject_checked_button",
        "self.delete_checked_button",
        "self.delete_button",
        "self.clear_status_button",
        "def delete_checked_proposals(",
        "def delete_selected_proposal(",
        "def clear_current_status_proposals(",
        "def _nudge_price(",
    ):
        assert token in oc_src, f"Missing {token} in optimization_center.py"


def test_studio_toolbar_slimming_and_progress_sanitization_ast() -> None:
    pb_src = (REPO_ROOT / "src/nnos/hud/views/studio/panel_builders_mixin.py").read_text(
        encoding="utf-8"
    )
    sw_src = (REPO_ROOT / "src/nnos/hud/views/studio_workspace.py").read_text(encoding="utf-8")
    ds_src = (REPO_ROOT / "src/nnos/hud/widgets/design_system.py").read_text(encoding="utf-8")
    for src in (pb_src, sw_src, ds_src):
        ast.parse(src)

    assert "self.advanced_jobs_button = QToolButton()" in pb_src
    assert "⚙ 세부 작업 ▾" in pb_src
    assert "def _humanize_progress_label(" in sw_src
    assert 'bar.setFormat(f"{safe_current}/{safe_total} ({pct}%)")' in ds_src


def test_pr80_modified_hud_modules_import_cleanly() -> None:
    class _DummyType(type):
        def __getattr__(cls, name: str) -> type:
            return _DummyType(name, (object,), {})

    class _DummyMod(types.ModuleType):
        def __getattr__(self, name: str) -> object:
            if name == "pyqtSlot":
                return lambda *a, **kw: (lambda fn: fn)
            return _DummyType(name, (object,), {"__init__": lambda self, *a, **kw: None})

    saved = {
        pkg: sys.modules.get(pkg)
        for pkg in ("PyQt6", "PyQt6.QtCore", "PyQt6.QtGui", "PyQt6.QtWidgets", "PyQt6.QtNetwork")
    }
    try:
        for pkg in saved:
            if pkg not in sys.modules:
                sys.modules[pkg] = _DummyMod(pkg)

        for mod_name in (
            "nnos.hud.views.optimization_center",
            "nnos.hud.views.studio_workspace",
            "nnos.hud.app",
        ):
            importlib.import_module(mod_name)
    finally:
        for pkg, orig in saved.items():
            if orig is None:
                sys.modules.pop(pkg, None)
            else:
                sys.modules[pkg] = orig

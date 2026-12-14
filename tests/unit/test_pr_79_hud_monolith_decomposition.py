"""PR-79: Verify StudioWorkspace & MissionControlWindow HUD monolith decomposition."""

from __future__ import annotations

import ast
import importlib
import sys
import types
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_studio_and_app_decomposition_line_caps_and_ast() -> None:
    expected_caps = {
        "src/nnos/hud/views/studio/__init__.py": 100,
        "src/nnos/hud/views/studio/widgets.py": 750,
        "src/nnos/hud/views/studio/panel_builders_mixin.py": 700,
        "src/nnos/hud/views/studio/review_mixin.py": 950,
        "src/nnos/hud/views/studio/ai_media_mixin.py": 1150,
        "src/nnos/hud/views/studio_workspace.py": 1350,
        "src/nnos/hud/app_workers.py": 250,
        "src/nnos/hud/app_navigation_mixin.py": 450,
        "src/nnos/hud/app_tasks_mixin.py": 700,
        "src/nnos/hud/app.py": 2000,
    }
    for rel, max_lines in expected_caps.items():
        path = REPO_ROOT / rel
        assert path.exists(), f"Missing {rel}"
        src = path.read_text(encoding="utf-8")
        ast.parse(src)
        count = len(src.splitlines())
        assert count <= max_lines, f"{rel} has {count} lines (cap {max_lines})"


def test_hud_modules_import_cleanly_with_pyqt_stub() -> None:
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

        sw = importlib.import_module("nnos.hud.views.studio_workspace")
        app = importlib.import_module("nnos.hud.app")

        for method_name in (
            "_build_toolbar",
            "_build_review_panel",
            "_run_analysis",
            "_run_analyze_and_cutout",
            "_bind_sku",
            "save_current",
            "refresh",
        ):
            assert hasattr(sw.StudioWorkspace, method_name), (
                f"StudioWorkspace missing {method_name}"
            )

        for method_name in (
            "_build_master_bar",
            "_build_sidebar",
            "_select_view",
            "_handle_exception_action",
            "_start_bunjang_task",
            "_run_market_harvest",
            "_force_stop_active_tasks",
            "closeEvent",
        ):
            assert hasattr(app.MissionControlWindow, method_name), (
                f"MissionControlWindow missing {method_name}"
            )
    finally:
        for pkg, orig in saved.items():
            if orig is None:
                sys.modules.pop(pkg, None)
            else:
                sys.modules[pkg] = orig

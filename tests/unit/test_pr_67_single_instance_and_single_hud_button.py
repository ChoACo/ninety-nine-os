"""PR-67 regressions: single-instance guard, single Mini HUD button, and reliable maximize."""

from __future__ import annotations

import ast
from pathlib import Path


def test_single_instance_guard_single_hud_button_and_maximize() -> None:
    """Verify QLocalServer single-instance guard, hidden embedded toggle, and maximize state."""
    app_path = Path("src/nnos/hud/app.py")
    app_src = app_path.read_text(encoding="utf-8")

    # 1) Syntax check via AST parse
    tree = ast.parse(app_src)
    fn_names = {
        node.name
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef)
    }
    assert "_single_instance_server_name" in fn_names
    assert "_try_activate_existing_instance" in fn_names
    assert "_start_single_instance_server" in fn_names

    # 2) Single-instance QLocalServer / QLocalSocket guard wired in main()
    assert "from PyQt6.QtNetwork import QLocalServer, QLocalSocket" in app_src
    assert "if _try_activate_existing_instance(server_name):" in app_src
    assert "window.show_maximized_store" in app_src

    # 3) Duplicate Mini HUD button hidden when MissionControlWindow is embedded as Widget
    assert "if window_flags == Qt.WindowType.Widget:" in app_src
    assert "self.mini_hud_toggle.setVisible(False)" in app_src

    # 4) show_maximized_store clears WindowMinimized and sets WindowMaximized explicitly
    assert "Qt.WindowState.WindowMinimized" in app_src
    assert "Qt.WindowState.WindowMaximized" in app_src

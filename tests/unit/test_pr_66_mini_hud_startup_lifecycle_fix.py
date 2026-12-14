"""PR-66 regressions: keep event loop alive in Mini HUD startup and defer Damine mount."""

from __future__ import annotations

from pathlib import Path


def test_mini_hud_startup_lifecycle_and_window_flags() -> None:
    """ShellMiniHudOverlay uses Window flag (not Tool) and app keeps event loop alive."""
    hud_src = Path("src/nnos/hud/widgets/mini_hud_overlay.py").read_text(encoding="utf-8")
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")

    # 1) ShellMiniHudOverlay uses Qt.WindowType.Window + setWindowFlags (not Tool / 2-arg super)
    assert "Qt.WindowType.Window\n            | Qt.WindowType.FramelessWindowHint" in hud_src
    assert "super().__init__(parent)  # type: ignore[arg-type]" in hud_src
    assert "self.setWindowFlags(flags)" in hud_src

    # 2) App sets setQuitOnLastWindowClosed(False) when starting in Mini HUD mode
    assert "application.setQuitOnLastWindowClosed(False)" in app_src
    assert "if app is not None and not app.quitOnLastWindowClosed():" in app_src

    # 3) Damine mount is deferred after event loop starts so Mini HUD renders immediately
    assert "QTimer.singleShot(250, self._ensure_damine_initialized_background)" in app_src
    assert "def _ensure_damine_initialized_background(self) -> None:" in app_src

    # 4) Startup crash handler logs and shows critical dialog instead of silent pythonw exit
    assert "hud_startup_error.log" in app_src
    assert "QMessageBox.critical(" in app_src

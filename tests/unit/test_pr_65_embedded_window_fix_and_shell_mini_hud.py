"""PR-65 regressions: fix detached QMainWindow bug, compact min size, and translucent mini HUD."""

from __future__ import annotations

from pathlib import Path


def test_embedded_qmainwindow_sets_widget_flag_after_super_init() -> None:
    """MissionControlWindow must apply Widget flag right after super().__init__."""
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")

    # QMainWindow.__init__(parent, flags) ignores Widget flag and forces Window;
    # setWindowFlags must run right after super().__init__(parent) before any show().
    assert "super().__init__(parent)\n        if window_flags is not None:" in app_src
    assert "self.setWindowFlags(window_flags)" in app_src
    assert "window_flags=Qt.WindowType.Widget" in app_src


def test_compact_window_minimum_sizes_and_mini_hud_startup() -> None:
    """Verify reduced minimum window sizes, ShellMiniHudOverlay, and mini-HUD launch."""
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    hud_src = Path("src/nnos/hud/widgets/mini_hud_overlay.py").read_text(encoding="utf-8")

    # Compact minimum sizes for windowed mode
    assert "self.setMinimumSize(640, 420)" in app_src
    assert "self.setMinimumSize(580, 380)" in app_src

    # High-end translucent ShellMiniHudOverlay with maximized launch and collapse button
    assert "class ShellMiniHudOverlay(QWidget):" in hud_src
    assert "WA_TranslucentBackground" in hud_src
    assert "open_maximized_requested" in hud_src
    assert "self.maximize_button = QPushButton" in hud_src
    assert "def position_top_right(self)" in hud_src

    # App launches into translucent Mini HUD and maximizes on icon click
    assert "self.shell_mini_hud = ShellMiniHudOverlay()" in app_src
    assert "def show_mini_hud(self) -> None:" in app_src
    assert "def show_maximized_store(self, profile_id: str | None = None) -> None:" in app_src
    assert "self.showMaximized()" in app_src
    assert "window.show_mini_hud()" in app_src
    assert "self.collapse_to_hud_button" in app_src

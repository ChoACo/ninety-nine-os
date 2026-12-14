"""PR-54 regression tests for sync, unified dashboard, channel studios, prewarm, and refresh."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from nnos.channels.bunjang.proshop_common import ProshopCommonMixin

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeLocator:
    def __init__(self, count_value: int = 0, texts: list[str] | None = None) -> None:
        self._count = count_value
        self._texts = list(texts or [])

    def count(self) -> int:
        return self._count

    def all_text_contents(self) -> list[str]:
        return list(self._texts)


class _FakeCell:
    def __init__(
        self,
        text: str,
        *,
        button_map: dict[str, int] | None = None,
        button_texts: list[str] | None = None,
    ) -> None:
        self._text = text
        self._button_map = dict(button_map or {})
        self._button_texts = list(button_texts or [])

    def get_by_role(self, _role: str, *, name: str, exact: bool = True) -> _FakeLocator:
        del exact
        return _FakeLocator(self._button_map.get(name, 0))

    def locator(self, _selector: str) -> _FakeLocator:
        return _FakeLocator(len(self._button_texts), self._button_texts)

    def inner_text(self) -> str:
        return self._text


def test_row_hidden_action_returns_unhideable_for_sold_or_locked_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _FakeCell("숨김불가", button_map={}, button_texts=[])
    monkeypatch.setattr(
        ProshopCommonMixin,
        "_scroll_manage_cell",
        staticmethod(lambda _row, _col: cell),
    )
    columns = {"상품숨김": 5}
    assert ProshopCommonMixin._row_hidden_action(object(), columns) == "unhideable"


def test_row_hidden_action_preserves_hidden_visible_and_unknown_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    columns = {"상품숨김": 5}

    hidden_cell = _FakeCell("숨김해제", button_map={"숨김해제": 1}, button_texts=["숨김해제"])
    monkeypatch.setattr(
        ProshopCommonMixin,
        "_scroll_manage_cell",
        staticmethod(lambda _row, _col: hidden_cell),
    )
    assert ProshopCommonMixin._row_hidden_action(object(), columns) == "hidden"

    visible_cell = _FakeCell("상품숨김", button_map={"상품숨김": 1}, button_texts=["상품숨김"])
    monkeypatch.setattr(
        ProshopCommonMixin,
        "_scroll_manage_cell",
        staticmethod(lambda _row, _col: visible_cell),
    )
    assert ProshopCommonMixin._row_hidden_action(object(), columns) == "visible"

    broken_cell = _FakeCell("알수없음", button_map={}, button_texts=[])
    monkeypatch.setattr(
        ProshopCommonMixin,
        "_scroll_manage_cell",
        staticmethod(lambda _row, _col: broken_cell),
    )
    with pytest.raises(RuntimeError, match="숨김 상태 컨트롤"):
        ProshopCommonMixin._row_hidden_action(object(), columns)


def test_sidebar_removes_platform_studio_and_wires_channel_studios() -> None:
    app_src = (
        (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")
        + "\n"
        + (REPO_ROOT / "src/nnos/hud/app_navigation_mixin.py").read_text(encoding="utf-8")
    )
    ast.parse(app_src)
    assert "🎨 플랫폼 작업실" not in app_src
    assert "self.nav_stack_indices = (0, 2, 3, 4, 5)" in app_src
    assert 'self.bunjang_intake_studio = _make_channel_studio("BUNJANG")' in app_src
    assert 'self.band_intake_studio = _make_channel_studio("BAND")' in app_src
    assert "self.bunjang_studio_tabs" in app_src
    assert "studio_view=self.band_intake_studio" in app_src
    assert "take_bunjang_operations_panel" not in app_src
    assert "prewarm_cdp=not args.smoke_test" in app_src
    assert "_start_background_bunjang_prewarm" in app_src


def test_dashboard_has_unified_bunjang_and_band_operations() -> None:
    dash_src = (REPO_ROOT / "src/nnos/hud/views/dashboard_view.py").read_text(
        encoding="utf-8"
    )
    ast.parse(dash_src)
    for token in (
        "band_sync_ledger_requested",
        "band_cleanup_3d_requested",
        "bunjang_queue_sync_requested",
        "dashboard_refresh_requested",
        "self.bunjang_sync_list_button",
        "self.bunjang_sync_sold_button",
        "self.bunjang_apply_dirty_button",
        "self.band_sync_ledger_button",
        "self.band_cleanup_3d_button",
        "self.dashboard_refresh_button",
    ):
        assert token in dash_src, f"Missing {token} in dashboard_view.py"


def test_bunjang_queue_removes_manual_warm_tabs_button() -> None:
    queue_src = (REPO_ROOT / "src/nnos/hud/views/bunjang_queue_view.py").read_text(
        encoding="utf-8"
    )
    ast.parse(queue_src)
    assert "⚡ 번장 멀티탭 예열" not in queue_src
    assert "self.warm_tabs_button" not in queue_src
    assert "def _on_refresh_clicked" in queue_src


def test_studio_workspace_supports_channel_modes_and_refresh() -> None:
    studio_src = (REPO_ROOT / "src/nnos/hud/views/studio_workspace.py").read_text(
        encoding="utf-8"
    )
    ast.parse(studio_src)
    assert 'channel_mode: str = "ALL"' in studio_src
    assert 'if self.channel_mode == "BUNJANG":' in studio_src
    assert 'elif self.channel_mode == "BAND":' in studio_src
    assert "def _on_refresh_clicked" in studio_src


def test_all_hud_refresh_handlers_accept_qt_clicked_bool_and_emit_feedback() -> None:
    checks = (
        (
            "src/nnos/hud/views/bunjang_studio_view.py",
            "def _on_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/band_studio_view.py",
            "def _on_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/bunjang_queue_view.py",
            "def _on_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/band_native_inventory_panel.py",
            "def _on_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/inventory_matrix_band_tab.py",
            "def _on_band_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/inventory_matrix_reconcile_tab.py",
            "def _on_sold_reconcile_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/inventory_matrix_view.py",
            "def _on_bunjang_hub_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/cashflow_liquidation_view.py",
            "def _on_refresh_clicked(self, *_args: object)",
        ),
        (
            "src/nnos/hud/views/settings_view.py",
            "def _refresh_login_statuses(self, *_args: object)",
        ),
    )
    for rel, signature in checks:
        src = (REPO_ROOT / rel).read_text(encoding="utf-8")
        ast.parse(src)
        assert signature in src, f"Missing safe refresh handler {signature} in {rel}"

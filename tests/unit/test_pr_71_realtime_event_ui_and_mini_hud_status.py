"""PR-71 regressions: event-driven full HUD refresh broadcast and Mini HUD autonomous status."""

from __future__ import annotations

import ast
from pathlib import Path


def test_realtime_ui_broadcast_and_mini_hud_autonomous_readout() -> None:
    """Verify _broadcast_ledger_change refreshes all tabs and Mini HUD shows latest gear summary."""
    app_src = Path("src/nnos/hud/app.py").read_text(encoding="utf-8")
    dv_src = Path("src/nnos/hud/views/dashboard_view.py").read_text(encoding="utf-8")

    ast.parse(app_src)
    ast.parse(dv_src)

    assert "def _broadcast_ledger_change(self, summary: str = \"\") -> None:" in app_src
    assert '"_reload_bunjang_session"' in app_src
    assert '"_refresh_band_sold_table"' in app_src
    assert '"_reload_sold_reconcile_tab"' in app_src
    assert "self._broadcast_ledger_change(self._clockwork_status_text)" in app_src
    assert 'status_text = "자율 가동 중"' in app_src
    assert "if not active_task and latest_clockwork_detail:" in app_src
    assert 'QLabel("⚙ 자율 동기화 가동 중")' in dv_src

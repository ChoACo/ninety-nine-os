from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_hud_app_deduplicates_damine_lockout_and_stops_redundant_timers() -> None:
    app_src = (REPO_ROOT / "src/nnos/hud/app.py").read_text(encoding="utf-8")

    # Single source of truth imported from nnos.domain.damine_lockout (no duplicated defs).
    assert "from nnos.domain.damine_lockout import" in app_src
    assert "def damine_band_comment_plan(" not in app_src
    assert "def damine_band_lockout_reason(" not in app_src

    # Main PC skips local Chrome prewarm and redundant local timers when delegated to Server PC.
    assert "def _is_remote_hub_configured(" in app_src
    assert 'if getattr(runtime, "_remote_cdp_delegated", False):' in app_src
    assert '"_prewarm_delay_timer"' in app_src
    assert '"_damine_comment_timer"' in app_src
    assert '"_clockwork_timer"' in app_src
    assert '"_db_backup_delay_timer"' in app_src

    # Coalesced 800ms SSE UI refresh debounce & hidden-window matrix skip.
    assert "_remote_refresh_timers" in app_src
    assert "timer.setInterval(800)" in app_src
    assert "if not self.isVisible():" in app_src

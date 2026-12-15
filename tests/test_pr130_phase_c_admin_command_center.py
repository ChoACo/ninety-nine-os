"""PR-130 tests: Phase C /admin mobile command center (live job bars, Rotation Pro, sheets)."""

from __future__ import annotations

from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = REPO_ROOT / "src" / "nnos" / "hub" / "web"


def test_admin_phase_c_command_center_features() -> None:
    admin_js = (WEB_DIR / "admin" / "app.js").read_text(encoding="utf-8")
    css = (WEB_DIR / "shared" / "layout.css").read_text(encoding="utf-8")
    sw_js = (WEB_DIR / "sw.js").read_text(encoding="utf-8")

    # Live job progress bars wired to Band & Rotation tabs + SSE
    assert "renderJobCardHtml" in admin_js
    assert "updateLiveBandJob" in admin_js
    assert "updateLiveRotJob" in admin_js
    assert 'id="bandJobHost"' in admin_js
    assert 'id="rotJobHost"' in admin_js

    # Damine 21:00 closing status card & Band post detail sheet
    assert "damine-closing-card" in admin_js
    assert "openBandDetailSheet" in admin_js
    assert 'id="bandSearchInput"' in admin_js

    # Rotation Pro: price band filter, select-all, custom start price, live timeline preview
    assert "openRotationDetailSheet" in admin_js
    assert "buildRotationTimelineText" in admin_js
    assert 'id="rotSelectAllBtn"' in admin_js
    assert 'id="rotStartPrice"' in admin_js
    assert 'id="rotTimelinePreview"' in admin_js
    assert "start_price_krw" in admin_js

    # CSS & SW cache bump
    assert ".admin-job-card.is-running" in css
    assert ".rot-preview-strip" in css
    assert ".damine-closing-card" in css
    assert "nnos-shell-v4-f" in sw_js

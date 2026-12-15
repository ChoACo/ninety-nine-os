"""PR-163: Consolidated Buyer View date strip, default-closed modal, photo-first grid."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
CV_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "consolidated_view.js"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def test_pr163_consolidated_view_modal_date_strip_and_no_status_filters() -> None:
    js = CV_JS.read_text(encoding="utf-8")

    # 1. Unnecessary status filter tabs removed
    assert "data-cv-status" not in js

    # 2. Pickup-parity structure: 7-day date strip + KPIs + progress bar
    assert 'id="cvDateStripCard"' in js
    assert 'id="cvCustomDateInput"' in js
    assert 'class="date-strip-track"' in js
    assert 'class="grid-kpi"' in js
    assert 'class="pickup-progress-wrap"' in js

    # 3. Default-closed buyer list + open/close modal + completed/total count
    assert "openBuyer: null" in js
    assert 'data-cv-open-buyer="' in js
    assert 'id="cvModalBackdrop"' in js
    assert 'id="cvModalCloseBtn"' in js
    assert "완료 ${g.done_count} / 총 ${g.item_count}벌" in js

    # 4. Photo-first minimized title + responsive Fold/tablet/phone breakpoints
    assert ".cv-photo-grid" in js
    assert ".cv-mini-title" in js
    assert "@media (min-width: 640px)" in js
    assert "@media (min-width: 960px)" in js
    assert "@media (max-width: 420px)" in js
    assert "env(safe-area-inset-bottom" in js


def test_pr163_sw_cache_bumped() -> None:
    sw = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-zd"' in sw
    assert '"/shared/consolidated_view.js"' in sw

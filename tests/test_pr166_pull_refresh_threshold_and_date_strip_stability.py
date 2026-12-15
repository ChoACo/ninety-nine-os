"""PR-166: Deliberate pull-to-refresh threshold and zero-layout-shift date strip header."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GESTURES_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "gestures.js"
LAYOUT_CSS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "layout.css"
CV_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "consolidated_view.js"
PICKUP_JS = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "app.js"


def test_pr166_pull_to_refresh_requires_deliberate_vertical_pull() -> None:
    js = GESTURES_JS.read_text(encoding="utf-8")
    assert "const DEAD_ZONE = 32;" in js
    assert "const THRESHOLD = 155;" in js
    assert ".date-strip-track" in js
    assert ".cv-modal-backdrop" in js
    assert "Math.abs(dx) * 2.2" in js


def test_pr166_date_strip_head_stays_single_row_zero_shift() -> None:
    css = LAYOUT_CSS.read_text(encoding="utf-8")
    assert "flex-wrap: nowrap;" in css
    assert "min-height: 32px;" in css
    assert "text-overflow: ellipsis;" in css

    cv = CV_JS.read_text(encoding="utf-8")
    assert 'id="cvDateResetBtn"' in cv
    assert "✕ 전체보기" not in cv

    pj = PICKUP_JS.read_text(encoding="utf-8")
    assert 'id="dateResetBtn"' in pj
    assert "✕ 전체보기" not in pj

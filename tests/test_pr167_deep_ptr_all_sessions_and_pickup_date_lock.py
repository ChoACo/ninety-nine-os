"""PR-167: Deep 220px pull-to-refresh across all sessions and fixed-height pickup date strip."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GESTURES_JS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "gestures.js"
LAYOUT_CSS = ROOT / "src" / "nnos" / "hub" / "web" / "shared" / "layout.css"
PICKUP_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "index.html"
PICKUP_JS = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "app.js"
ADMIN_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "index.html"
ADMIN_JS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js"


def test_pr167_deep_pull_to_refresh_and_cache_busted_imports() -> None:
    g = GESTURES_JS.read_text(encoding="utf-8")
    assert "const DEAD_ZONE = 56;" in g
    assert "const THRESHOLD = 220;" in g
    assert "isInsideHorizontalScroller" in g
    assert "Math.abs(dx) * 3.0" in g

    # Both /admin and /pickup import versioned gestures.js and layout.css
    assert "/shared/layout.css?v=167" in PICKUP_HTML.read_text(encoding="utf-8")
    assert "/shared/layout.css?v=167" in ADMIN_HTML.read_text(encoding="utf-8")
    assert "/shared/gestures.js?v=167" in PICKUP_JS.read_text(encoding="utf-8")
    assert "/shared/gestures.js?v=167" in ADMIN_JS.read_text(encoding="utf-8")


def test_pr167_fixed_height_date_strip_head_zero_shift() -> None:
    css = LAYOUT_CSS.read_text(encoding="utf-8")
    assert "height: 34px;" in css
    assert "max-height: 34px;" in css
    assert "overscroll-behavior-y: none;" in css

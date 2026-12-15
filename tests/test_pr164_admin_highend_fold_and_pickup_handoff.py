"""PR-164: High-end Admin Fold 6 Cover/Main layout and direct /pickup handoff."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADMIN_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "index.html"
ADMIN_CSS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "admin.css"
ADMIN_JS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def test_pr164_admin_retires_pickup_and_consolidated_tabs_with_direct_handoff() -> None:
    html = ADMIN_HTML.read_text(encoding="utf-8")
    # Retired tabs & panes
    assert 'data-tab="pickup"' not in html
    assert 'data-tab="consolidated"' not in html
    assert 'id="view-pickup"' not in html
    assert 'id="view-consolidated"' not in html
    # Direct /pickup handoff link present in side-nav and bottom-nav
    assert html.count('data-open-pickup="1"') == 2
    assert 'href="/pickup"' in html

    js = ADMIN_JS.read_text(encoding="utf-8")
    assert "async function renderPickupView" not in js
    assert "async function renderConsolidatedView" not in js
    assert 'querySelectorAll("[data-open-pickup=\'1\']")' in js
    assert "/pickup?token=" in js


def test_pr164_fold6_cover_main_and_horizontal_item_cards() -> None:
    css = ADMIN_CSS.read_text(encoding="utf-8")
    # HUD overlap fix on Fold 6 cover (<= 520px)
    assert "@media (max-width: 520px)" in css
    assert "#hudClock" in css
    # Fold 6 unfolded icon-rail (768px - 1119px) hides vertical section label
    assert "@media (min-width: 768px) and (max-width: 1119px)" in css
    assert ".side-section-label" in css
    # Dedicated horizontal item cards prevent Band/Rotation text overflow
    assert ".admin-item-grid" in css
    assert ".admin-item-card" in css
    assert ".admin-item-title" in css

    js = ADMIN_JS.read_text(encoding="utf-8")
    assert 'class="admin-item-grid"' in js
    assert 'class="admin-item-card' in js

    sw = SW_JS.read_text(encoding="utf-8")
    assert 'SHELL_CACHE = "nnos-shell-v4-ze"' in sw

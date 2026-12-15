"""PR-161: Admin session UI/UX, surface hierarchy, and responsive layout spacing rebuild."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.web import load_web_asset

ROOT = Path(__file__).resolve().parents[1]
ADMIN_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "index.html"
ADMIN_CSS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "admin.css"
ADMIN_JS = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "app.js"
SW_JS = ROOT / "src" / "nnos" / "hub" / "web" / "sw.js"


def test_pr161_admin_css_asset_served_and_linked() -> None:
    asset = load_web_asset("/admin/admin.css")
    assert asset is not None
    raw, ctype = asset
    assert ctype == "text/css; charset=utf-8"
    assert len(raw) > 1000

    html = ADMIN_HTML.read_text(encoding="utf-8")
    assert '<link rel="stylesheet" href="/admin/admin.css" />' in html
    assert '<body class="surface-admin">' in html
    assert 'id="adminTabTitle"' in html
    assert 'class="side-section-label"' in html


def test_pr161_admin_css_and_js_layout_tokens_present() -> None:
    css = ADMIN_CSS.read_text(encoding="utf-8")
    assert "body.surface-admin .grid-kpi" in css
    assert "body.surface-admin #liveOpsBoardCard .live-ops-grid" in css
    assert "body.surface-admin .gear-grid" in css
    assert "body.surface-admin .sub-header-title" in css

    js = ADMIN_JS.read_text(encoding="utf-8")
    assert "ADMIN_TAB_TITLES" in js
    assert 'class="live-ops-grid"' in js
    assert 'class="live-ops-step"' in js
    assert 'class="gear-grid"' in js
    assert 'class="kpi-meta"' in js

    sw = SW_JS.read_text(encoding="utf-8")
    assert '"/admin/admin.css"' in sw
    assert 'SHELL_CACHE = "nnos-shell-v4-zb"' in sw

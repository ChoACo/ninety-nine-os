"""PR-165: Prevent Cloudflare 4h max-age override and bust stale asset caches."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
API_PY = ROOT / "src" / "nnos" / "hub" / "api_server.py"
PICKUP_JS = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "app.js"
PICKUP_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "pickup" / "index.html"
ADMIN_HTML = ROOT / "src" / "nnos" / "hub" / "web" / "admin" / "index.html"


def test_pr165_private_no_cache_and_versioned_imports() -> None:
    api = API_PY.read_text(encoding="utf-8")
    assert '"private, no-cache, max-age=0, must-revalidate"' in api

    p_js = PICKUP_JS.read_text(encoding="utf-8")
    assert 'import("/shared/consolidated_view.js?v=165")' in p_js

    p_html = PICKUP_HTML.read_text(encoding="utf-8")
    assert '/pickup/app.js?v=165' in p_html

    a_html = ADMIN_HTML.read_text(encoding="utf-8")
    assert '/admin/app.js?v=165' in a_html
    assert '/admin/admin.css?v=165' in a_html

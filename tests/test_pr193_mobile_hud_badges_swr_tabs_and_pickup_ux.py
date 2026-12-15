"""PR-193: Mobile HUD nav badges/pulse, SWR across all admin tabs, and pickup priority polish."""

from __future__ import annotations

from pathlib import Path

WEB_ROOT = Path(__file__).resolve().parents[1] / "src" / "nnos" / "hub" / "web"


def test_admin_mobile_nav_badges_swr_and_action_toasts() -> None:
    admin_js = (WEB_ROOT / "admin" / "app.js").read_text(encoding="utf-8")
    admin_html = (WEB_ROOT / "admin" / "index.html").read_text(encoding="utf-8")
    sw_js = (WEB_ROOT / "sw.js").read_text(encoding="utf-8")

    assert "function updateMobileNavIndicators(" in admin_js
    assert 'setBadge("control", exceptionCount)' in admin_js
    assert 'setLiveDot("band", Boolean(bandScanRunning))' in admin_js
    assert 'setLiveDot("rotation", Boolean(rotPublishRunning))' in admin_js
    # All admin views use apiFetchCached
    assert 'client.apiFetchCached(\n    `/api/stores/${sid}/rotation/candidates' in admin_js
    assert 'client.apiFetchCached("/api/hub/diagnostics", reqOpts)' in admin_js
    assert 'client.apiFetchCached("/api/hub/tokens", reqOpts)' in admin_js
    # SSE completion toasts include action button
    assert 'actionLabel: "결과 보기"' in admin_js
    assert 'onAction: () => switchTab("band")' in admin_js
    assert 'onAction: () => switchTab("rotation")' in admin_js
    assert 'src="/admin/app.js?v=193"' in admin_html
    assert 'SHELL_CACHE = "nnos-shell-v4-zj"' in sw_js


def test_pickup_above_the_fold_priority_and_styled_toasts() -> None:
    pickup_js = (WEB_ROOT / "pickup" / "app.js").read_text(encoding="utf-8")
    pickup_html = (WEB_ROOT / "pickup" / "index.html").read_text(encoding="utf-8")

    assert pickup_js.count('idx < 6 ? \'fetchpriority="high"\' : \'loading="lazy"\'') == 3
    assert 'kind: picked_up ? "success" : "info"' in pickup_js
    assert 'kind: "warning"' in pickup_js
    assert 'src="/pickup/app.js?v=193"' in pickup_html

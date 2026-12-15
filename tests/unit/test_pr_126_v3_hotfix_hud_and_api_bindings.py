"""PR-126: Hotfix regression tests for mobile HUD single-line layout & real Hub API bindings."""

from __future__ import annotations

from nnos.hub.web import load_web_asset


def test_mobile_hud_prevents_vertical_wrapping() -> None:
    css = (load_web_asset("/shared/layout.css") or (b"", ""))[0].decode("utf-8")
    assert ".hud-status" in css
    assert ".hud-btn-label" in css
    assert "white-space: nowrap;" in css

    admin_html = (load_web_asset("/admin") or (b"", ""))[0].decode("utf-8")
    pickup_html = (load_web_asset("/pickup") or (b"", ""))[0].decode("utf-8")
    assert 'class="hud-status"' in admin_html
    assert 'class="hud-btn-label"' in admin_html
    assert 'class="hud-status"' in pickup_html
    assert 'class="hud-btn-label"' in pickup_html


def test_v3_apps_bind_real_hub_api_fields_and_object_photos() -> None:
    api_js = (load_web_asset("/shared/api.js") or (b"", ""))[0].decode("utf-8")
    assert "export function photoThumbUrl" in api_js
    assert "export function photoOrigUrls" in api_js
    assert "orig_url" in api_js and "thumb_url" in api_js

    admin_js = (load_web_asset("/admin/app.js") or (b"", ""))[0].decode("utf-8")
    assert "combined_month_revenue_krw" in admin_js
    assert "mc.bunjang" in admin_js and "mc.band" in admin_js
    assert "active_posts" in admin_js and "scheduled_queue" in admin_js and "sold_posts" in admin_js
    assert "current_price_krw" in admin_js and "suggested_band_price_krw" in admin_js
    assert "photoThumbUrl" in admin_js and "photoOrigUrls" in admin_js

    pickup_js = (load_web_asset("/pickup/app.js") or (b"", ""))[0].decode("utf-8")
    assert "photoThumbUrl" in pickup_js and "photoOrigUrls" in pickup_js

    sw_js = (load_web_asset("/sw.js") or (b"", ""))[0].decode("utf-8")
    assert "nnos-shell-v3-2" in sw_js

"""PR-128 (Phase B): Pickup Floor App regression tests."""

from __future__ import annotations

from nnos.hub.web import load_web_asset


def test_phase_b_pickup_html_css_and_sw_markers() -> None:
    html = (load_web_asset("/pickup") or (b"", ""))[0].decode("utf-8")
    assert 'data-view="card"' in html
    assert 'data-view="compact"' in html
    assert 'id="pickupProgressFill"' in html
    assert 'id="offlineQueueBadge"' in html

    css = (load_web_asset("/shared/layout.css") or (b"", ""))[0].decode("utf-8")
    assert ".pickup-card-large" in css
    assert ".pickup-swipe-shell" in css
    assert ".pickup-progress-fill" in css
    assert ".pickup-gallery-strip" in css

    sw = (load_web_asset("/sw.js") or (b"", ""))[0].decode("utf-8")
    assert "nnos-shell-v4" in sw


def test_phase_b_pickup_js_capabilities() -> None:
    js = (load_web_asset("/pickup/app.js") or (b"", ""))[0].decode("utf-8")
    assert "createBottomSheet" in js
    assert "OFFLINE_QUEUE_KEY" in js
    assert "flushOfflineQueue" in js
    assert "batchTogglePickup" in js
    assert "bindPhotoCarousels" in js
    assert "openItemDetailSheet" in js

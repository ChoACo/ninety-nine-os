"""PR-127 (Phase A): Native App Shell & Pickup Token Auth regression tests."""

from __future__ import annotations

from nnos.hub.web import load_web_asset


def test_phase_a_shared_modules_whitelisted_and_precached() -> None:
    for path, marker in (
        ("/shared/sheet.js", b"createBottomSheet"),
        ("/shared/gestures.js", b"attachPullToRefresh"),
    ):
        asset = load_web_asset(path)
        assert asset is not None
        assert "application/javascript" in asset[1]
        assert marker in asset[0]

    sw = (load_web_asset("/sw.js") or (b"", ""))[0].decode("utf-8")
    assert "nnos-shell-v4-a" in sw
    assert "/shared/sheet.js" in sw
    assert "/shared/gestures.js" in sw


def test_pickup_token_auth_url_normalization_and_raw_copy() -> None:
    api_js = (load_web_asset("/shared/api.js") or (b"", ""))[0].decode("utf-8")
    assert "export function normalizeTokenInput" in api_js

    pickup_js = (load_web_asset("/pickup/app.js") or (b"", ""))[0].decode("utf-8")
    assert "attachPullToRefresh" in pickup_js
    assert "renderSkeletonCards" in pickup_js

    admin_js = (load_web_asset("/admin/app.js") or (b"", ""))[0].decode("utf-8")
    assert "copy-raw-tok-btn" in admin_js
    assert "attachPullToRefresh" in admin_js

    css = (load_web_asset("/shared/layout.css") or (b"", ""))[0].decode("utf-8")
    assert ".sheet-panel" in css
    assert ".ptr-indicator" in css
    assert "@keyframes nnosShimmer" in css

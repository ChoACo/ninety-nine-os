"""PR-123 (Step 2): Verify modular v3 /admin & /pickup web shells, tokens, and responsive CSS."""

from __future__ import annotations

from nnos.hub.web import load_web_asset


def test_modular_v3_assets_served_with_strict_whitelist() -> None:
    expected = (
        ("/admin", "text/html"),
        ("/admin/app.js", "application/javascript"),
        ("/pickup", "text/html"),
        ("/pickup/app.js", "application/javascript"),
        ("/shared/tokens.css", "text/css"),
        ("/shared/layout.css", "text/css"),
        ("/shared/theme.js", "application/javascript"),
        ("/shared/api.js", "application/javascript"),
        ("/shared/hud.js", "application/javascript"),
    )
    for route, ct_prefix in expected:
        asset = load_web_asset(route)
        assert asset is not None, f"Missing asset for route {route}"
        raw, content_type = asset
        assert len(raw) > 100
        assert ct_prefix in content_type

    for blocked in ("/shared/../daemon.py", "/admin/../../cli.py", "/pickup/unknown.js"):
        assert load_web_asset(blocked) is None


def test_admin_and_pickup_shells_have_distinct_themes_and_manifests() -> None:
    admin_raw, _ = load_web_asset("/admin") or (b"", "")
    pickup_raw, _ = load_web_asset("/pickup") or (b"", "")
    admin_html = admin_raw.decode("utf-8")
    pickup_html = pickup_raw.decode("utf-8")

    assert 'data-theme="dark"' in admin_html
    assert 'href="/admin/manifest.json"' in admin_html
    assert 'src="/admin/app.js"' in admin_html

    assert 'data-theme="light"' in pickup_html
    assert 'href="/pickup/manifest.json"' in pickup_html
    assert 'src="/pickup/app.js"' in pickup_html


def test_design_tokens_and_four_tier_responsive_breakpoints() -> None:
    tokens_raw, _ = load_web_asset("/shared/tokens.css") or (b"", "")
    layout_raw, _ = load_web_asset("/shared/layout.css") or (b"", "")
    tokens_css = tokens_raw.decode("utf-8")
    layout_css = layout_raw.decode("utf-8")

    for marker in (
        "--theme-paper:",
        'html[data-theme="dark"]',
        ".theme-invariant-dark",
    ):
        assert marker in tokens_css

    for bp in (
        "@media (orientation: landscape) and (max-height: 520px)",
        "@media (min-width: 640px)",
        "@media (min-width: 1024px)",
        "safe-area-inset-bottom",
    ):
        assert bp in layout_css

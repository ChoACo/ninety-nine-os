"""PR-129: Pickup UX overhaul, infinite photo carousel, dopamine progress, and backnav tests."""

from __future__ import annotations

from nnos.hub.web import load_web_asset


def test_pr129_backnav_install_and_overscroll_lock() -> None:
    bn = load_web_asset("/shared/backnav.js")
    assert bn is not None
    assert b"initBackNav" in bn[0] and b"pushOverlay" in bn[0]

    css = (load_web_asset("/shared/layout.css") or (b"", ""))[0].decode("utf-8")
    assert "overscroll-behavior-y: none;" in css
    assert ".floating-channel-pill" in css
    assert ".pickup-carousel-wrap" in css
    assert ".pwa-install-banner" in css
    assert "@keyframes confettiFly" in css

    pwa_js = (load_web_asset("/shared/pwa.js") or (b"", ""))[0].decode("utf-8")
    assert "display-mode: standalone" in pwa_js
    assert "pwaInstallBanner" in pwa_js


def test_pr129_pickup_buyer_carousel_dopamine_and_floating_pill() -> None:
    html = (load_web_asset("/pickup") or (b"", ""))[0].decode("utf-8")
    assert 'id="installAppBtn"' in html
    assert 'class="floating-channel-pill"' in html
    assert 'id="comboBadge"' in html
    assert 'id="progressBurstHost"' in html

    js = (load_web_asset("/pickup/app.js") or (b"", ""))[0].decode("utf-8")
    assert "buyer_nickname" in js
    assert "bindPhotoCarousels" in js
    assert "triggerProgressCelebration" in js
    assert "bumpComboStreak" in js
    assert "initBackNav" in js

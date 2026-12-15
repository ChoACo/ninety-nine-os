"""PR-153 tests: APK download QR, raw-token-only QR, and login QR camera scanner."""

from __future__ import annotations

from pathlib import Path

from nnos.hub.web import load_web_asset

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_pr153_backend_raw_token_qr_and_apk_qr() -> None:
    api_py = (REPO_ROOT / "src/nnos/hub/api_server.py").read_text(encoding="utf-8")
    assert 'if path == "/api/hub/apk-qr":' in api_py
    assert 'apk_url = f"{origin}/download/99-os.apk"' in api_py
    assert 'raw_token = str(info["token"]).strip()' in api_py
    assert "svg_bytes = render_qr_svg(raw_token)" in api_py

    asset = load_web_asset("/shared/qr_scanner.js")
    assert asset is not None
    raw_bytes, ctype = asset
    assert "javascript" in ctype
    assert b"openQrScanner" in raw_bytes


def test_pr153_frontend_scanner_buttons_and_apk_qr_ui() -> None:
    pickup_html = (REPO_ROOT / "src/nnos/hub/web/pickup/index.html").read_text(encoding="utf-8")
    assert 'id="authScanQrBtn"' in pickup_html

    admin_html = (REPO_ROOT / "src/nnos/hub/web/admin/index.html").read_text(encoding="utf-8")
    assert 'id="authScanQrBtn"' in admin_html

    pickup_js = (REPO_ROOT / "src/nnos/hub/web/pickup/app.js").read_text(encoding="utf-8")
    assert "openQrScanner" in pickup_js

    admin_js = (REPO_ROOT / "src/nnos/hub/web/admin/app.js").read_text(encoding="utf-8")
    assert 'id="openApkQrBtn"' in admin_js
    assert "/api/hub/apk-qr" in admin_js
    assert "openQrScanner" in admin_js

    pam = (REPO_ROOT / "mobile/android-app/scripts/patch-android-manifest.mjs").read_text("utf-8")
    assert "android.permission.CAMERA" in pam
